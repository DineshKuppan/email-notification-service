"""Alembic environment.

Two entry points:
- Programmatic (app startup, ``python -m email_service.migrate``, tests): ``db/migrate.py``
  passes an open connection in ``config.attributes["connection"]``.
- The ``alembic`` CLI: no connection is passed, so one is opened from DATABASE_URL.
"""

from __future__ import annotations

import asyncio
import logging.config
from typing import Any, Literal

from alembic import context
from sqlalchemy import Connection
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from email_service.db.models import Base, UTCDateTime

config = context.config
target_metadata = Base.metadata

# Only configure logging from alembic.ini when run from the CLI; never clobber the app's logging.
if config.config_file_name is not None and "connection" not in config.attributes:
    logging.config.fileConfig(config.config_file_name, disable_existing_loggers=False)


def render_item(type_: str, obj: Any, autogen_context: Any) -> str | Literal[False]:
    # UTCDateTime is a TypeDecorator over DateTime; migrations only need the column type.
    if type_ == "type" and isinstance(obj, UTCDateTime):
        return "sa.DateTime()"
    return False


def _configure(**kwargs: Any) -> None:
    context.configure(
        target_metadata=target_metadata,
        compare_type=True,
        render_item=render_item,
        **kwargs,
    )


def do_run_migrations(connection: Connection) -> None:
    # SQLite cannot ALTER most things in place; batch mode rebuilds the table instead.
    _configure(connection=connection, render_as_batch=connection.dialect.name == "sqlite")
    with context.begin_transaction():
        context.run_migrations()


def _database_url() -> str:
    from email_service.config import get_settings

    return config.get_main_option("sqlalchemy.url") or get_settings().database_url


def run_migrations_offline() -> None:
    _configure(url=_database_url(), literal_binds=True, dialect_opts={"paramstyle": "named"})
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connection = config.attributes.get("connection")
    if connection is not None:
        do_run_migrations(connection)
        return

    async def run() -> None:
        engine = create_async_engine(_database_url(), poolclass=NullPool)
        async with engine.connect() as conn:
            await conn.run_sync(do_run_migrations)
            await conn.commit()
        await engine.dispose()

    asyncio.run(run())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
