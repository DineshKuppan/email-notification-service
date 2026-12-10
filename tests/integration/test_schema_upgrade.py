"""The stop-gap upgrade in Database.create_all (until Alembic lands in Phase 6)."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import inspect, text

from email_service.db.session import Database


async def columns(db: Database, table: str) -> set[str]:
    async with db.engine.connect() as conn:
        cols = await conn.run_sync(lambda c: inspect(c).get_columns(table))
    return {c["name"] for c in cols}


async def test_missing_nullable_column_is_added(tmp_path: Path) -> None:
    db = Database(f"sqlite+aiosqlite:///{tmp_path / 'old.db'}")
    await db.create_all()
    async with db.engine.begin() as conn:  # simulate a database from before the column existed
        await conn.execute(text("ALTER TABLE campaigns DROP COLUMN request_fingerprint"))
    assert "request_fingerprint" not in await columns(db, "campaigns")

    await db.create_all()
    assert "request_fingerprint" in await columns(db, "campaigns")
    await db.create_all()  # idempotent
    await db.dispose()


async def test_missing_not_null_column_fails_loudly(tmp_path: Path) -> None:
    db = Database(f"sqlite+aiosqlite:///{tmp_path / 'old.db'}")
    await db.create_all()
    async with db.engine.begin() as conn:
        await conn.execute(text("ALTER TABLE campaigns DROP COLUMN total"))
    with pytest.raises(RuntimeError, match=r"campaigns\.total is missing and NOT NULL"):
        await db.create_all()
    await db.dispose()
