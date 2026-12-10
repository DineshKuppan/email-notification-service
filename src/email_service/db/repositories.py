"""All queries live here. Keep dialect-specific SQL in this module only."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from email_service.db.models import Recipient, RecipientList
from email_service.services.csv_importer import ParseResult

INSERT_BATCH_SIZE = 1000


# --- Recipient lists --------------------------------------------------------------------------


async def create_recipient_list(
    session: AsyncSession,
    *,
    name: str,
    source_filename: str | None,
    parsed: ParseResult,
    now: datetime,
) -> RecipientList:
    rlist = RecipientList(
        name=name,
        source_filename=source_filename,
        total_rows=parsed.total_rows,
        valid_count=parsed.valid_count,
        invalid_count=parsed.invalid_count,
        duplicate_count=parsed.duplicate_count,
        created_at=now,
    )
    session.add(rlist)
    await session.flush()

    rows = [
        {"list_id": rlist.id, "email": r.email, "name": r.name, "extra": r.extra}
        for r in parsed.recipients
    ]
    for start in range(0, len(rows), INSERT_BATCH_SIZE):
        await session.execute(insert(Recipient), rows[start : start + INSERT_BATCH_SIZE])
    return rlist


async def get_recipient_list(session: AsyncSession, list_id: str) -> RecipientList | None:
    return await session.get(RecipientList, list_id)


async def list_recipients(
    session: AsyncSession, list_id: str, *, limit: int, after_id: int | None
) -> Sequence[Recipient]:
    stmt = select(Recipient).where(Recipient.list_id == list_id)
    if after_id is not None:
        stmt = stmt.where(Recipient.id > after_id)
    stmt = stmt.order_by(Recipient.id).limit(limit)
    return (await session.scalars(stmt)).all()
