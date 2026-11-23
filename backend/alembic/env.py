from __future__ import annotations

import asyncio
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.ext.asyncio import create_async_engine

import app.models  # noqa: F401 - register all models in Base.metadata
from alembic import context
from app.core.config import get_settings
from app.db.base import Base
from app.db.session import prepare_asyncpg_engine_args

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _resolved_database_args() -> tuple[str, dict[str, object]]:
    return prepare_asyncpg_engine_args(get_settings().database_url.get_secret_value())


def run_migrations_offline() -> None:
    cleaned_url, _connect_args = _resolved_database_args()
    context.configure(
        url=cleaned_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: object) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    cleaned_url, connect_args = _resolved_database_args()
    connectable = create_async_engine(
        cleaned_url,
        poolclass=pool.NullPool,
        connect_args=connect_args,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
