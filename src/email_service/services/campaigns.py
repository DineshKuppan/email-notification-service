from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from email_service.db import repositories as repo
from email_service.db.models import Campaign, CampaignStatus, DeliveryStatus


class CampaignNotFound(Exception):
    pass


class ListNotFound(Exception):
    pass


class IdempotencyKeyConflict(Exception):
    """The idempotency key was already used for a request with a different payload."""

    def __init__(self, key: str, campaign_id: str) -> None:
        super().__init__(key)
        self.key = key
        self.campaign_id = campaign_id


def request_fingerprint(operation: str, **fields: object) -> str:
    """Stable SHA-256 over an operation name and its *validated, normalised* fields.

    Including the operation means a key used on one endpoint cannot be replayed on another.
    """
    canonical = json.dumps(
        {"operation": operation, **fields}, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass(frozen=True)
class CampaignRequest:
    list_id: str
    subject: str
    body: str
    callback_url: str | None
    idempotency_key: str | None
    fingerprint: str | None = None


def check_replay(existing: Campaign, *, key: str, fingerprint: str | None) -> Campaign:
    """Allow an idempotent replay only if it is the same request as the original."""
    if (
        existing.request_fingerprint is not None
        and fingerprint is not None
        and existing.request_fingerprint != fingerprint
    ):
        raise IdempotencyKeyConflict(key, existing.id)
    return existing


async def find_replay(
    session: AsyncSession, key: str, *, fingerprint: str | None
) -> Campaign | None:
    """The campaign this key already created (if any). Raises IdempotencyKeyConflict on mismatch."""
    existing = await repo.get_campaign_by_idempotency_key(session, key)
    if existing is None:
        return None
    return check_replay(existing, key=key, fingerprint=fingerprint)


async def create_campaign(
    session: AsyncSession, request: CampaignRequest, *, now: datetime
) -> tuple[Campaign, bool]:
    """Create a campaign and its delivery rows, and commit.

    Returns ``(campaign, created)``. With an ``idempotency_key`` that was already used for the
    same request, returns the existing campaign and ``created=False`` without creating anything.
    Raises ``IdempotencyKeyConflict`` if the key was used for a different request.
    """
    if request.idempotency_key:
        existing = await find_replay(
            session, request.idempotency_key, fingerprint=request.fingerprint
        )
        if existing is not None:
            return existing, False

    rlist = await repo.get_recipient_list(session, request.list_id)
    if rlist is None:
        raise ListNotFound(request.list_id)

    campaign = Campaign(
        list_id=rlist.id,
        subject=request.subject,
        body=request.body,
        status=CampaignStatus.QUEUED,
        callback_url=request.callback_url,
        idempotency_key=request.idempotency_key,
        request_fingerprint=request.fingerprint if request.idempotency_key else None,
        total=0,
        created_at=now,
    )
    session.add(campaign)
    try:
        await session.flush()
    except IntegrityError:
        # Lost a race with a concurrent request using the same idempotency key.
        await session.rollback()
        assert request.idempotency_key is not None
        existing = await repo.get_campaign_by_idempotency_key(session, request.idempotency_key)
        if existing is None:
            raise
        key = request.idempotency_key
        return check_replay(existing, key=key, fingerprint=request.fingerprint), False

    campaign.total = await repo.fan_out_deliveries(session, campaign, now=now)
    await session.commit()
    return campaign, True


@dataclass(frozen=True)
class CampaignProgress:
    campaign: Campaign
    counts: dict[DeliveryStatus, int]

    @property
    def processed(self) -> int:
        return sum(
            self.counts[s]
            for s in (
                DeliveryStatus.DELIVERED,
                DeliveryStatus.FAILED,
                DeliveryStatus.SUPPRESSED,
                DeliveryStatus.CANCELLED,
            )
        )

    @property
    def percent_complete(self) -> float:
        total = self.campaign.total
        return 100.0 if total == 0 else round(100.0 * self.processed / total, 2)


async def get_progress(session: AsyncSession, campaign_id: str) -> CampaignProgress:
    campaign = await repo.get_campaign(session, campaign_id)
    if campaign is None:
        raise CampaignNotFound(campaign_id)
    return CampaignProgress(
        campaign=campaign, counts=await repo.delivery_counts(session, campaign_id)
    )


class CampaignAlreadyFinished(Exception):
    pass


async def cancel_campaign(session: AsyncSession, campaign_id: str, *, now: datetime) -> None:
    if await repo.get_campaign(session, campaign_id) is None:
        raise CampaignNotFound(campaign_id)
    if not await repo.cancel_campaign(session, campaign_id, now=now):
        raise CampaignAlreadyFinished(campaign_id)
    await session.commit()
