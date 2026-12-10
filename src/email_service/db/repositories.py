"""All queries live here. Keep dialect-specific SQL in this module only."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import case, func, insert, literal, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from email_service.db.models import (
    ACTIVE_DELIVERY_STATUSES,
    TERMINAL_CAMPAIGN_STATUSES,
    AttemptOutcome,
    Campaign,
    CampaignStatus,
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    Recipient,
    RecipientList,
    Suppression,
    SuppressionReason,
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


async def claim_completion_notification(
    session: AsyncSession, campaign_id: str, *, now: datetime
) -> bool:
    """Take the (single) right to send this campaign's completion webhook."""
    result = await session.execute(
        update(Campaign)
        .where(
            Campaign.id == campaign_id,
            Campaign.callback_url.is_not(None),
            Campaign.completion_notified_at.is_(None),
            Campaign.status.in_(TERMINAL_CAMPAIGN_STATUSES),
        )
        .values(completion_notified_at=now, webhook_status="PENDING")
    )
    return bool(result.rowcount)  # type: ignore[attr-defined]


async def set_webhook_result(
    session: AsyncSession, campaign_id: str, *, status: str, error: str | None
) -> None:
    await session.execute(
        update(Campaign)
        .where(Campaign.id == campaign_id)
        .values(webhook_status=status, webhook_last_error=error)
    )


async def cancel_campaign(session: AsyncSession, campaign_id: str, *, now: datetime) -> bool:
    """Cancel a running campaign: queued/retrying deliveries become CANCELLED.

    Deliveries already SENDING finish normally. Returns False if the campaign is already final.
    """
    result = await session.execute(
        update(Campaign)
        .where(
            Campaign.id == campaign_id,
            Campaign.status.in_([CampaignStatus.QUEUED, CampaignStatus.PROCESSING]),
        )
        .values(status=CampaignStatus.CANCELLED, completed_at=now)
    )
    if not result.rowcount:  # type: ignore[attr-defined]
        return False
    await session.execute(
        update(Delivery)
        .where(
            Delivery.campaign_id == campaign_id,
            Delivery.status.in_([DeliveryStatus.PENDING, DeliveryStatus.RETRYING]),
        )
        .values(status=DeliveryStatus.CANCELLED, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    return True


async def list_deliveries(
    session: AsyncSession,
    campaign_id: str,
    *,
    status: DeliveryStatus | None,
    limit: int,
    after_id: int | None,
) -> Sequence[Delivery]:
    stmt = select(Delivery).where(Delivery.campaign_id == campaign_id)
    if status is not None:
        stmt = stmt.where(Delivery.status == status)
    if after_id is not None:
        stmt = stmt.where(Delivery.id > after_id)
    return (await session.scalars(stmt.order_by(Delivery.id).limit(limit))).all()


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
    claimable = [DeliveryStatus.PENDING, DeliveryStatus.RETRYING]
    stmt = (
        update(Delivery)
        # The status is checked again on the outer UPDATE on purpose. If a concurrent claimer
        # got to a row first, Postgres re-evaluates this WHERE on the row's latest version
        # and skips it, so even without SKIP LOCKED a row can never be claimed twice.
        .where(Delivery.id.in_(due.scalar_subquery()), Delivery.status.in_(claimable))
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


async def mark_suppressed(
    session: AsyncSession,
    delivery_ids: Collection[int],
    *,
    worker_id: str,
    reason: str,
    now: datetime,
) -> None:
    if not delivery_ids:
        return
    await session.execute(
        update(Delivery)
        .where(
            Delivery.id.in_(delivery_ids),
            Delivery.status == DeliveryStatus.SENDING,
            Delivery.locked_by == worker_id,
        )
        .values(
            status=DeliveryStatus.SUPPRESSED,
            lease_expires_at=None,
            locked_by=None,
            last_error=reason,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )


async def release_deliveries(
    session: AsyncSession,
    *,
    worker_id: str,
    now: datetime,
    delivery_ids: Collection[int] | None = None,
) -> int:
    """Hand claimed rows back to the queue *without* consuming an attempt.

    Used when the worker defers work it has claimed (duplicate address in a batch, open circuit
    breaker, shutdown). With ``delivery_ids=None`` releases everything this worker holds.
    """
    stmt = update(Delivery).where(
        Delivery.status == DeliveryStatus.SENDING, Delivery.locked_by == worker_id
    )
    if delivery_ids is not None:
        if not delivery_ids:
            return 0
        stmt = stmt.where(Delivery.id.in_(delivery_ids))
    result = await session.execute(
        stmt.values(
            status=case(
                (Delivery.attempts > 0, DeliveryStatus.RETRYING),
                else_=DeliveryStatus.PENDING,
            ),
            lease_expires_at=None,
            locked_by=None,
            next_attempt_at=now,
            updated_at=now,
        ).execution_options(synchronize_session=False)
    )
    return int(result.rowcount)  # type: ignore[attr-defined]


async def reclaim_expired_leases(
    session: AsyncSession, *, now: datetime, max_attempts: int
) -> set[str]:
    """Recover rows whose worker died (or hung) mid-send.

    We cannot know whether the message went out, so the lost attempt counts: the row goes back
    to RETRYING, or to FAILED if that was its last attempt. Counting it bounds the damage a
    "poison" message that crashes the worker can do. Returns the affected campaign ids (a row
    that became FAILED may have been the campaign's last active one).
    """
    exhausted = Delivery.attempts + 1 >= max_attempts
    result = await session.execute(
        update(Delivery)
        .where(Delivery.status == DeliveryStatus.SENDING, Delivery.lease_expires_at < now)
        .values(
            status=case((exhausted, DeliveryStatus.FAILED), else_=DeliveryStatus.RETRYING),
            attempts=Delivery.attempts + 1,
            lease_expires_at=None,
            locked_by=None,
            next_attempt_at=now,
            last_error="lease expired: the worker stopped or timed out mid-send",
            updated_at=now,
        )
        .returning(Delivery.campaign_id)
        .execution_options(synchronize_session=False)
    )
    return set(result.scalars())


# --- Suppression --------------------------------------------------------------------------------


async def add_suppression(
    session: AsyncSession,
    email: str,
    *,
    reason: SuppressionReason,
    detail: str | None,
    now: datetime,
) -> None:
    """Insert into the suppression list; a no-op if the address is already there."""
    values = {"email": email, "reason": reason, "detail": detail, "created_at": now}
    dialect = _dialect(session)
    if dialect == "sqlite":
        await session.execute(sqlite_insert(Suppression).values(**values).on_conflict_do_nothing())
    elif dialect == "postgresql":
        await session.execute(pg_insert(Suppression).values(**values).on_conflict_do_nothing())
    elif await session.get(Suppression, email) is None:
        session.add(Suppression(**values))


async def suppressed_emails(session: AsyncSession, emails: Collection[str]) -> set[str]:
    if not emails:
        return set()
    rows = await session.scalars(select(Suppression.email).where(Suppression.email.in_(emails)))
    return set(rows)


async def recently_delivered_emails(
    session: AsyncSession, emails: Collection[str], *, since: datetime
) -> set[str]:
    """Addresses (out of ``emails``) that were sent a message at or after ``since``."""
    if not emails:
        return set()
    rows = await session.scalars(
        select(Delivery.email)
        .where(
            Delivery.email.in_(emails),
            Delivery.status == DeliveryStatus.DELIVERED,
            Delivery.sent_at >= since,
        )
        .distinct()
    )
    return set(rows)
