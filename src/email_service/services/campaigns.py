from __future__ import annotations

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


@dataclass(frozen=True)
class CampaignRequest:
    list_id: str
    subject: str
    body: str
    callback_url: str | None
    idempotency_key: str | None


async def find_by_idempotency_key(session: AsyncSession, key: str) -> Campaign | None:
    return await repo.get_campaign_by_idempotency_key(session, key)


async def create_campaign(
    session: AsyncSession, request: CampaignRequest, *, now: datetime
) -> tuple[Campaign, bool]:
    """Create a campaign and its delivery rows, and commit.

    Returns ``(campaign, created)``. With an ``idempotency_key`` that was already used, returns
    the existing campaign and ``created=False`` without creating anything.
    """
    if request.idempotency_key:
        existing = await repo.get_campaign_by_idempotency_key(session, request.idempotency_key)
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
        return existing, False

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
