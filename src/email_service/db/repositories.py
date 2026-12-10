"""All queries live here. Keep dialect-specific SQL in this module only."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, insert, literal, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from email_service.db.models import (
    ACTIVE_DELIVERY_STATUSES,
    AttemptOutcome,
    Campaign,
    CampaignStatus,
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    Recipient,
    RecipientList,
)
from email_service.services.csv_importer import ParseResult

INSERT_BATCH_SIZE = 1000


def _dialect(session: AsyncSession) -> str:
    return session.get_bind().dialect.name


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


# --- Campaigns ----------------------------------------------------------------------------------


async def get_campaign(session: AsyncSession, campaign_id: str) -> Campaign | None:
    return await session.get(Campaign, campaign_id)


async def get_campaign_by_idempotency_key(session: AsyncSession, key: str) -> Campaign | None:
    return await session.scalar(select(Campaign).where(Campaign.idempotency_key == key))


async def get_campaigns(session: AsyncSession, ids: Collection[str]) -> dict[str, Campaign]:
    rows = await session.scalars(select(Campaign).where(Campaign.id.in_(ids)))
    return {c.id: c for c in rows}


async def fan_out_deliveries(session: AsyncSession, campaign: Campaign, *, now: datetime) -> int:
    """Create one PENDING delivery per recipient of the campaign's list, in a single statement."""
    cols = Delivery.__table__.c
    src = select(
        literal(campaign.id, cols.campaign_id.type),
        Recipient.id,
        Recipient.email,
        literal(DeliveryStatus.PENDING, cols.status.type),
        literal(0, cols.attempts.type),
        literal(now, cols.next_attempt_at.type),
        literal(now, cols.created_at.type),
        literal(now, cols.updated_at.type),
    ).where(Recipient.list_id == campaign.list_id)
    stmt = insert(Delivery).from_select(
        [
            "campaign_id",
            "recipient_id",
            "email",
            "status",
            "attempts",
            "next_attempt_at",
            "created_at",
            "updated_at",
        ],
        src,
    )
    result = await session.execute(stmt)
    return int(result.rowcount)  # type: ignore[attr-defined]


async def mark_campaigns_processing(
    session: AsyncSession, campaign_ids: Collection[str], *, now: datetime
) -> None:
    await session.execute(
        update(Campaign)
        .where(Campaign.id.in_(campaign_ids), Campaign.status == CampaignStatus.QUEUED)
        .values(status=CampaignStatus.PROCESSING, started_at=now)
    )


async def delivery_counts(session: AsyncSession, campaign_id: str) -> dict[DeliveryStatus, int]:
    rows = await session.execute(
        select(Delivery.status, func.count())
        .where(Delivery.campaign_id == campaign_id)
        .group_by(Delivery.status)
    )
    counts = dict.fromkeys(DeliveryStatus, 0)
    for status, n in rows:
        counts[status] = n
    return counts


async def finalize_campaign_if_done(
    session: AsyncSession, campaign_id: str, *, now: datetime
) -> CampaignStatus | None:
    """Move the campaign to its terminal status once no delivery is active.

    Returns the new status if *this call* made the transition, so exactly one caller acts on
    completion even with several workers.
    """
    counts = await delivery_counts(session, campaign_id)
    if any(counts[s] for s in ACTIVE_DELIVERY_STATUSES):
        return None
    new_status = (
        CampaignStatus.COMPLETED_WITH_FAILURES
        if counts[DeliveryStatus.FAILED]
        else CampaignStatus.COMPLETED
    )
    result = await session.execute(
        update(Campaign)
        .where(
            Campaign.id == campaign_id,
            Campaign.status.in_([CampaignStatus.QUEUED, CampaignStatus.PROCESSING]),
        )
        .values(status=new_status, completed_at=now)
    )
    return new_status if result.rowcount == 1 else None  # type: ignore[attr-defined]


# --- Delivery queue -----------------------------------------------------------------------------


@dataclass(frozen=True)
class ClaimedDelivery:
    id: int
    campaign_id: str
    email: str
    attempts: int


async def claim_due_deliveries(
    session: AsyncSession,
    *,
    now: datetime,
    limit: int,
    lease_until: datetime,
    worker_id: str,
) -> list[ClaimedDelivery]:
    """Atomically move up to ``limit`` due deliveries to SENDING under a lease.

    SQLite serialises writers, so UPDATE ... WHERE id IN (SELECT ... LIMIT n) RETURNING is
    atomic. On Postgres the inner SELECT takes row locks with SKIP LOCKED so concurrent workers
    never claim the same row.
    """
    due = (
        select(Delivery.id)
        .where(
            Delivery.status.in_([DeliveryStatus.PENDING, DeliveryStatus.RETRYING]),
            Delivery.next_attempt_at <= now,
        )
        .order_by(Delivery.next_attempt_at, Delivery.id)
        .limit(limit)
    )
    if _dialect(session) == "postgresql":
        due = due.with_for_update(skip_locked=True)
    stmt = (
        update(Delivery)
        .where(Delivery.id.in_(due.scalar_subquery()))
        .values(
            status=DeliveryStatus.SENDING,
            lease_expires_at=lease_until,
            locked_by=worker_id,
            updated_at=now,
        )
        .returning(Delivery.id, Delivery.campaign_id, Delivery.email, Delivery.attempts)
        .execution_options(synchronize_session=False)
    )
    rows = (await session.execute(stmt)).all()
    return sorted(
        (ClaimedDelivery(id=r[0], campaign_id=r[1], email=r[2], attempts=r[3]) for r in rows),
        key=lambda d: d.id,
    )


async def record_attempt(
    session: AsyncSession,
    *,
    delivery_id: int,
    worker_id: str,
    attempt_no: int,
    outcome: AttemptOutcome,
    new_status: DeliveryStatus,
    now: datetime,
    duration_ms: int,
    error: str | None = None,
    provider_message_id: str | None = None,
    next_attempt_at: datetime | None = None,
) -> bool:
    """Write the result of one send attempt and release the lease.

    Only applies if the row is still SENDING under this worker's lease (guards against the lease
    having expired and the row being reclaimed). Returns whether the delivery row was updated.
    """
    values: dict[str, object] = {
        "status": new_status,
        "attempts": attempt_no,
        "lease_expires_at": None,
        "locked_by": None,
        "last_error": error,
        "updated_at": now,
    }
    if outcome is AttemptOutcome.DELIVERED:
        values["sent_at"] = now
        values["provider_message_id"] = provider_message_id
    if next_attempt_at is not None:
        values["next_attempt_at"] = next_attempt_at
    result = await session.execute(
        update(Delivery)
        .where(
            Delivery.id == delivery_id,
            Delivery.status == DeliveryStatus.SENDING,
            Delivery.locked_by == worker_id,
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    session.add(
        DeliveryAttempt(
            delivery_id=delivery_id,
            attempt_no=attempt_no,
            outcome=outcome,
            error=error,
            duration_ms=duration_ms,
            created_at=now,
        )
    )
    return bool(result.rowcount)  # type: ignore[attr-defined]
