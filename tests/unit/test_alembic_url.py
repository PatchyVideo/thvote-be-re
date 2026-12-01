from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import make_url


def test_migrations_preserve_encoded_password(monkeypatch):
    url = "postgresql://test:fixture%21%40%25@example.invalid/test"
    monkeypatch.setattr(
        "src.common.config.get_settings", lambda: SimpleNamespace(database_url=url)
    )
    config = Config()
    config.set_main_option(
        "script_location", str(Path(__file__).resolve().parents[2] / "alembic")
    )
    command.upgrade(config, "base:base", sql=True)

    class EngineRequested(Exception):
        pass

    def capture_engine(configuration, *, url, **kwargs):
        parsed = make_url(url)
        assert parsed.drivername == "postgresql+asyncpg"
        assert parsed.password == "fixture!@%"
        raise EngineRequested

    monkeypatch.setattr(
        "sqlalchemy.ext.asyncio.async_engine_from_config", capture_engine
    )
    with pytest.raises(EngineRequested):
        command.current(config)
