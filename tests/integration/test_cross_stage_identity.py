"""Cross-stage registration evidence on an isolated database."""

import pytest
from sqlalchemy import select

from scripts.backfill_cross_stage_identity import backfill
from src.common import crypto
from src.db_model.user import User
from tests.integration.test_final_ranking_merge_migration import local_pg  # noqa: F401


@pytest.mark.asyncio
async def test_backfill_preserves_sources_and_skips_unknowns(session):
    ip = "2001:db8:12:34::5"
    encrypted = crypto.encrypt(ip, crypto.aad_for("user", "register_ip", "enc"))
    session.add_all([
        User(id="enc", register_ip_enc=encrypted, register_ip_prefix="2001:d00::/24"),
        User(id="plain", register_ip_address="::ffff:192.0.2.42"),
        User(id="missing", register_ip_prefix="192.0.2.0/24"),
        User(id="invalid", register_ip_address="<unknown>"),
    ])
    await session.commit()
    counts = await backfill(session)
    assert counts == {"scanned": 4, "unavailable": 2, "changed": 2}
    assert not session.dirty
    assert not any(await session.scalars(select(User.register_ip_idx)))
    assert await backfill(session, apply=True) == counts
    assert (await backfill(session, apply=True))["changed"] == 0
    users = {u.id: u for u in await session.scalars(select(User))}
    assert users["enc"].register_ip_enc == encrypted
    assert users["enc"].register_ip_idx == crypto.ip_blind_index(ip)
    assert users["enc"].register_ip_prefix == "2001:db8:12:34::/64"
    assert users["plain"].register_ip_prefix == "192.0.2.0/24"
    assert users["plain"].register_ip_idx == crypto.ip_blind_index("192.0.2.42")
    assert users["missing"].register_ip_idx is None
    assert users["invalid"].register_ip_prefix is None


def test_registration_index_migration_roundtrip(local_pg, monkeypatch):
    import subprocess
    from pathlib import Path
    from types import SimpleNamespace

    from alembic import command
    from alembic.config import Config

    args = ["-h", str(local_pg), "-p", "55439", "-U", "tester"]
    subprocess.run(["createdb", *args, "identity_test"], check=True)
    url = f"postgresql+asyncpg://tester@/identity_test?host={local_pg}&port=55439"
    monkeypatch.setattr("src.common.config.get_settings", lambda: SimpleNamespace(database_url=url))
    root = Path(__file__).resolve().parents[2]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))

    def sql(stmt: str) -> str:
        return subprocess.check_output(
            ["psql", "-XAt", *args, "-d", "identity_test", "-c", stmt], text=True,
        ).strip()

    parent, target = "0031_security_event", "0032_cross_stage_identity"
    command.upgrade(cfg, parent)
    sql("""INSERT INTO "user" (id, removed) VALUES ('legacy', false)""")
    index = "SELECT count(*) FROM pg_indexes WHERE indexname='ix_user_register_ip_idx'"
    command.upgrade(cfg, target)
    assert sql(index) == "1"
    assert sql('SELECT register_ip_idx IS NULL FROM "user"') == "t"
    command.downgrade(cfg, parent)
    assert sql(index) == "0"
    assert sql('SELECT id FROM "user"') == "legacy"
    command.upgrade(cfg, target)
    assert sql(index) == "1"
