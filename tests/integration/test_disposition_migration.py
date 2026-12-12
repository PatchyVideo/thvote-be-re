"""Migration and overlapping compute/disposition transactions on private PostgreSQL."""

import asyncio
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import fakeredis.aioredis
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.apps.admin.disposition import SHARED_ADMIN, set_exclusion
from src.apps.admin.monitor.service import MonitorService
from src.apps.result.compute_dao import ComputeDAO
from src.apps.result.compute_service import ComputeService
from src.common.config import get_settings
from tests.integration.test_final_ranking_merge_migration import local_pg  # noqa: F401


def test_migration_and_concurrent_snapshot(local_pg, monkeypatch):
    args = ["-h", str(local_pg), "-p", "55439", "-U", "tester"]
    subprocess.run(["createdb", *args, "disposition"], check=True)
    url = f"postgresql+asyncpg://tester@/disposition?host={local_pg}&port=55439"
    settings = get_settings().model_copy(update={"vote_year": 12})
    monkeypatch.setattr("src.common.config.get_settings", lambda: SimpleNamespace(database_url=url))
    root = Path(__file__).resolve().parents[2]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))

    def sql(stmt: str) -> str:
        return subprocess.check_output(
            ["psql", "-XAt", "-v", "ON_ERROR_STOP=1", *args, "-d", "disposition", "-c", stmt],
            text=True,
        ).strip()

    parent, target = "0032_cross_stage_identity", "0033_election_disposition_audit"
    command.upgrade(cfg, parent)
    sql("INSERT INTO voter_review (user_id,status,note) VALUES ('v','checked','keep')")
    command.upgrade(cfg, target)
    assert sql("SELECT vote_year,status,note FROM voter_review") == "12|checked|keep"
    command.downgrade(cfg, parent)
    assert sql("SELECT user_id,status,note FROM voter_review") == "v|checked|keep"
    command.upgrade(cfg, target)
    sql("INSERT INTO voter_review (vote_year,user_id) VALUES (11,'v')")
    with pytest.raises(DBAPIError, match="multiple election reviews"):
        command.downgrade(cfg, parent)
    assert sql("SELECT count(*) FROM voter_review") == "2"
    sql("""INSERT INTO "user"(id) VALUES ('v');
        INSERT INTO voteable_character(id,name) VALUES (1,'Person');
        INSERT INTO voteable_music(id,name) VALUES (1,'Song');
        INSERT INTO candidate_character(id,vote_year,voteable_id) VALUES (1,12,1);
        INSERT INTO candidate_music(id,vote_year,voteable_id) VALUES (1,12,1);
        INSERT INTO raw_character(vote_year,vote_id,payload) VALUES (12,'v','[{"id":"1"}]')""")
    asyncio.run(_compute_during_exclusion(url, settings))
    with pytest.raises(subprocess.CalledProcessError):
        sql("DELETE FROM admin_audit_log")
    assert sql("SELECT count(*) FROM admin_audit_log") == "1"


async def _compute_during_exclusion(url, settings):
    engine = create_async_engine(url)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        async with maker() as reader, maker() as writer:
            dao = ComputeDAO(reader)
            load = dao.load_char_votes

            async def interleaved_load(year, *, cutoff_at):
                await set_exclusion(writer, SHARED_ADMIN, year, "v", True, None, None)
                return await load(year, cutoff_at=cutoff_at)

            dao.load_char_votes = interleaved_load
            await ComputeService(dao, redis, settings).compute_all(12)
            status = await MonitorService(reader, redis, settings).snapshot_status(12)
            assert (status.status, status.current_revision, status.published_revision) == (
                "stale", 1, 0,
            )
            assert json.loads(await redis.get("result:12:global_stats"))["num_char"] == 1
            await ComputeService(ComputeDAO(reader), redis, settings).compute_all(12)
            assert json.loads(await redis.get("result:12:global_stats"))["num_char"] == 0
            assert (await MonitorService(reader, redis, settings).snapshot_status(12)).status == "synced"
    finally:
        await redis.aclose()
        await engine.dispose()
