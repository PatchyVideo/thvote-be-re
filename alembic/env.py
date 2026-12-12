"""Alembic migration environment.

Reads DATABASE_URL from src.common.config (which itself loads .env / Nacos
overrides) and uses src.db_model.Base.metadata as the autogenerate target.
"""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy.ext.asyncio import async_engine_from_config
from sqlalchemy.engine import Connection

from src.common.config import get_settings
from src.common.database import normalize_async_database_url
from src.db_model import Base  # noqa: F401  (registers all models with Base.metadata)

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# A URL can contain percent-encoded credentials. Pass it directly to SQLAlchemy
# so ConfigParser never interpolates it or includes it in a parsing error.
database_url = normalize_async_database_url(get_settings().database_url)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Generate migration SQL without a live database connection."""
    context.configure(
        url=database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    """Run migrations against a live async database connection."""
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        url=database_url,
        future=True,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
