"""Alembic migrations: applying them, matching the models, and adopting pre-migration DBs."""

from __future__ import annotations

import asyncio
import os
import sys
from typing import Any

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, inspect, text

from email_service.db.migrate import (
    BASELINE_REVISION,
    alembic_config,
    current_revision,
    head_revision,
    migrate,
)
from email_service.db.models import Base
from email_service.db.session import Database


@pytest.fixture
async def db(database_url: str) -> Any:
    database = Database(database_url)
    yield database
    await database.dispose()


async def run(db: Database, fn: Any) -> Any:
    async with db.engine.begin() as conn:
        return await conn.run_sync(fn)


def _diff(conn: Connection) -> list[Any]:
    ctx = MigrationContext.configure(conn, opts={"compare_type": True})
    return list(compare_metadata(ctx, Base.metadata))


async def test_migrate_empty_database_to_head(db: Database) -> None:
    await migrate(db)
    assert await run(db, current_revision) == head_revision()
    tables = await run(db, lambda c: set(inspect(c).get_table_names()))
    assert {t.name for t in Base.metadata.sorted_tables} <= tables


async def test_migrations_match_the_models(db: Database) -> None:
    """Fails when a model changes without a migration: run `alembic revision --autogenerate`."""
    await migrate(db)
    assert await run(db, _diff) == []


async def test_migrate_is_idempotent(db: Database) -> None:
    await migrate(db)
    await migrate(db)
    assert await run(db, current_revision) == head_revision()


async def test_downgrade_to_base_and_back(db: Database) -> None:
    await migrate(db)
    await run(db, lambda c: command.downgrade(alembic_config(c), "base"))
    tables = await run(db, lambda c: set(inspect(c).get_table_names()))
    assert tables <= {"alembic_version"}
    await migrate(db)
    assert await run(db, _diff) == []


async def test_pre_migration_database_is_adopted(db: Database) -> None:
    """A DB created by the old create_all (no alembic_version, missing a newer nullable column)."""
    await run(db, Base.metadata.create_all)
    await run(
        db, lambda c: c.execute(text("ALTER TABLE campaigns DROP COLUMN request_fingerprint"))
    )

    await migrate(db)

    assert await run(db, current_revision) == head_revision()
    assert await run(db, _diff) == []


async def test_pre_migration_database_missing_required_column_fails(db: Database) -> None:
    await run(db, Base.metadata.create_all)
    await run(db, lambda c: c.execute(text("ALTER TABLE campaigns DROP COLUMN total")))
    with pytest.raises(RuntimeError, match=r"campaigns\.total is missing and NOT NULL"):
        await migrate(db)


def test_baseline_is_the_first_revision() -> None:
    script = ScriptDirectory.from_config(alembic_config())
    assert script.get_base() == BASELINE_REVISION


async def test_migrate_cli(database_url: str) -> None:
    """`python -m email_service.migrate` brings an empty database to head and exits 0."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "email_service.migrate",
        env={**os.environ, "DATABASE_URL": database_url, "APP_ENV": "test"},
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, err = await asyncio.wait_for(proc.communicate(), timeout=60)
    assert proc.returncode == 0, err.decode()
    assert "migrations applied" in err.decode()

    db = Database(database_url)
    try:
        assert await run(db, current_revision) == head_revision()
    finally:
        await db.dispose()
