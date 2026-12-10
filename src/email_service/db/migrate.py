"""Apply Alembic migrations programmatically (app startup, CLI, tests).

Databases created before migrations existed (by ``metadata.create_all``) have the tables but
no ``alembic_version`` row. They are brought up to the baseline schema (missing nullable columns
added) and stamped at the baseline revision, then upgraded normally.
"""

from __future__ import annotations

import logging
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, inspect, text

from email_service.db.models import Base
from email_service.db.session import Database

logger = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
BASELINE_REVISION = "0001"


def alembic_config(connection: Connection | None = None) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    if connection is not None:
        cfg.attributes["connection"] = connection
    return cfg


def head_revision() -> str | None:
    return ScriptDirectory.from_config(alembic_config()).get_current_head()


def current_revision(connection: Connection) -> str | None:
    return MigrationContext.configure(connection).get_current_revision()


def _is_legacy(connection: Connection) -> bool:
    tables = set(inspect(connection).get_table_names())
    return "alembic_version" not in tables and "campaigns" in tables


def _add_missing_nullable_columns(conn: Connection) -> None:
    """Bring a pre-migrations database to the baseline schema before stamping it."""
    inspector = inspect(conn)
    existing_tables = set(inspector.get_table_names())
    for table in Base.metadata.sorted_tables:
        if table.name not in existing_tables:
            continue
        present = {c["name"] for c in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in present:
                continue
            if not column.nullable:
                raise RuntimeError(
                    f"Column {table.name}.{column.name} is missing and NOT NULL; this database "
                    "predates migrations and cannot be upgraded automatically. Delete it to "
                    "start fresh."
                )
            ddl = column.type.compile(dialect=conn.dialect)
            conn.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {ddl}'))
            logger.warning("added missing column %s.%s", table.name, column.name)


def _upgrade(connection: Connection, revision: str) -> None:
    cfg = alembic_config(connection)
    if _is_legacy(connection):
        logger.warning("database predates migrations: stamping baseline %s", BASELINE_REVISION)
        _add_missing_nullable_columns(connection)
        command.stamp(cfg, BASELINE_REVISION)
    before = current_revision(connection)
    command.upgrade(cfg, revision)
    after = current_revision(connection)
    if before != after:
        logger.info("database migrated %s -> %s", before or "empty", after)


async def migrate(db: Database, revision: str = "head") -> None:
    async with db.engine.begin() as conn:
        await conn.run_sync(_upgrade, revision)
