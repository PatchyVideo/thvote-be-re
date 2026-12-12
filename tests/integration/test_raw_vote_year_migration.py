"""Verify rollover DDL and concurrent first publication in an isolated local PG."""
import asyncio
from pathlib import Path
import subprocess
from types import SimpleNamespace

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from src.apps.result.compute_dao import ComputeDAO, RankingAlreadyFinalized
from src.db_model.candidate import FinalRanking
from tests.integration import test_final_ranking_merge_migration as migration_tests

local_pg = migration_tests.local_pg


def test_raw_year_upgrade_downgrade_and_first_publication(local_pg, monkeypatch):
    args = ["-h", str(local_pg), "-p", "55439", "-U", "tester"]
    subprocess.run(["createdb", *args, "season"], check=True)
    url = f"postgresql+asyncpg://tester@/season?host={local_pg}&port=55439"
    monkeypatch.setattr(
        "src.common.config.get_settings", lambda: SimpleNamespace(database_url=url),
    )
    root = Path(__file__).resolve().parents[2]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))

    def sql(stmt):
        return subprocess.check_output(
            ["psql", "-XAt", *args, "-d", "season", "-c", stmt], text=True,
        ).splitlines()

    parent = "0029_final_ranking_history"
    target = "0030_raw_submit_vote_year"
    tables = ("raw_character", "raw_music", "raw_cp", "raw_paper")
    command.upgrade(cfg, parent)
    sql("insert into raw_character(vote_id,payload) values ('legacy','[]')")
    command.upgrade(cfg, target)
    assert sql("select version_num from alembic_version") == [target]
    assert sql("select vote_year is null from raw_character") == ["t"]
    for table in tables:
        col = f"table_name='{table}' and column_name='vote_year'"
        assert sql("select is_nullable, column_default is null "
                   f"from information_schema.columns where {col}") == ["YES|t"]
        index, = sql("select indexdef from pg_indexes "
                     f"where indexname='idx_{table}_year_vote_created'")
        assert "(vote_year, vote_id, created_at DESC)" in index
        assert "UNIQUE" not in index
    for table in tables:
        field = "papers_json" if table == "raw_paper" else "payload"
        sql(f"insert into {table}(vote_id, {field}, vote_year) "
            "values ('scoped', '[]', 12)")
        with pytest.raises(DBAPIError, match=f"year-scoped ballots in {table}"):
            command.downgrade(cfg, parent)
        assert sql("select version_num from alembic_version") == [target]
        assert sql(f"select vote_year from {table} where vote_id='scoped'") == ["12"]
        sql(f"delete from {table} where vote_id='scoped'")
    command.downgrade(cfg, parent)
    for table in tables:
        assert sql("select 1 from pg_indexes "
                   f"where indexname='idx_{table}_vote_created'") == ["1"]
        assert not sql("select 1 from information_schema.columns "
                       f"where table_name='{table}' and column_name='vote_year'")
    assert sql("select vote_id from raw_character") == ["legacy"]
    command.upgrade(cfg, "head")

    async def race():
        engine = create_async_engine(url)

        async def publish(name: str) -> str | None:
            async with AsyncSession(engine) as session:
                try:
                    await ComputeDAO(session).save_final_rankings(
                        13, {"character": ([], 0, [(1, name)]),
                             "music": ([], 0, [(1, "song")])}, expected_revision=0,
                    )
                    return name
                except RankingAlreadyFinalized:
                    return None
        try:
            outcomes = await asyncio.gather(publish("a"), publish("b"))
            winner, = [name for name in outcomes if name is not None]
            async with AsyncSession(engine) as session:
                names = await session.scalars(select(FinalRanking.name))
                assert set(names) == {winner, "song"}
        finally:
            await engine.dispose()
    asyncio.run(race())
