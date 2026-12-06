"""Exercise both upgrade paths on a disposable, Unix-socket-only PostgreSQL."""
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

from alembic import command
from alembic.config import Config
import pytest


@pytest.fixture(scope="module")
def local_pg(tmp_path_factory):
    if os.name != "posix" or not shutil.which("initdb") or os.getuid() == 0:
        pytest.skip("requires local PostgreSQL binaries and a non-root user")
    path = tmp_path_factory.mktemp("history-migration")
    data = str(path / "pg")
    subprocess.run(["initdb", "-D", data, "-U", "tester", "-A", "trust",
                    "--no-locale", "-E", "UTF8"], check=True, capture_output=True)
    subprocess.run(["pg_ctl", "-D", data, "-l", str(path / "pg.log"), "-o",
                    f"-k {path} -p 55439 -c listen_addresses=''", "start"], check=True)
    try:
        yield path
    finally:
        subprocess.run(["pg_ctl", "-D", data, "-m", "fast", "stop"], check=True)


@pytest.mark.parametrize("start", ["0025", "0028_character_color"])
def test_merge_preserves_both_parents(local_pg, start, monkeypatch):
    target = "0029_final_ranking_history"
    database = "results_branch" if start == "0025" else "catalog_branch"
    args = ["-h", str(local_pg), "-p", "55439", "-U", "tester"]
    subprocess.run(["createdb", *args, database], check=True)
    url = f"postgresql+asyncpg://tester@/{database}?host={local_pg}&port=55439"
    monkeypatch.setattr(
        "src.common.config.get_settings", lambda: SimpleNamespace(database_url=url)
    )
    root = Path(__file__).resolve().parents[2]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))

    def query(sql: str) -> list[str]:
        cmd = ["psql", "-XAt", *args, "-d", database, "-c", sql]
        return subprocess.check_output(cmd, text=True).splitlines()

    versions = "SELECT version_num FROM alembic_version ORDER BY version_num"
    columns = ("SELECT column_name FROM information_schema.columns "
               "WHERE table_name='final_ranking' AND column_name LIKE '%percentage' "
               "AND data_type='double precision' AND is_nullable='YES' "
               "AND column_default IS NULL ORDER BY column_name")
    command.upgrade(cfg, start)
    assert query(versions) == [start]
    command.upgrade(cfg, target)
    assert query(versions) == [target]
    assert query(columns) == ["first_vote_percentage", "vote_percentage"]
    command.downgrade(cfg, "0028_character_color")
    assert query(versions) == ["0025", "0028_character_color"]
    assert query(columns) == []
