import logging
from types import SimpleNamespace

import pytest

from src.common import database
from src.common.config import DatabaseSettings


@pytest.mark.asyncio
async def test_reload_does_not_log_the_database_url(monkeypatch, caplog):
    password = "fixture-db-password"
    url = f"postgresql+asyncpg://app:{password}@example.invalid/test"
    settings = SimpleNamespace(database=DatabaseSettings(database_url=url))
    monkeypatch.setattr(database, "get_settings", lambda: settings)
    monkeypatch.setattr(database, "reload_settings", lambda: settings)
    monkeypatch.setattr(database, "_current_engine", None)
    monkeypatch.setattr(database, "_current_session_maker", None)
    caplog.set_level(logging.INFO, logger=database.__name__)
    engine = await database.reload_engine()
    await engine.dispose()
    assert "Database engine reloaded" in caplog.text
    assert password not in caplog.text
