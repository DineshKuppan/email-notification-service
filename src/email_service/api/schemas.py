from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator

from email_service.db.models import CampaignStatus, DeliveryStatus
from email_service.services.campaigns import CampaignProgress


class ErrorResponse(BaseModel):
    detail: str


class RejectedRowOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    row: int
    value: str
    reason: str


class RecipientListOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    source_filename: str | None
    total_rows: int
    valid_count: int
    invalid_count: int
    duplicate_count: int
    created_at: datetime


class RecipientListImportOut(RecipientListOut):
    rejected_rows: list[RejectedRowOut]
    """A sample (at most 100) of the rows that were not imported, with the reason."""


class ImportErrorOut(BaseModel):
    detail: str
    rejected_rows: list[RejectedRowOut] = []


class RecipientOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    email: str
    name: str | None
    extra: dict[str, str] | None


class RecipientPage(BaseModel):
    items: list[RecipientOut]
    next_cursor: int | None


# --- Campaigns ----------------------------------------------------------------------------------


def _clean_subject(value: str | None) -> str | None:
    if value is None:
        return None
    if "\r" in value or "\n" in value:
        raise ValueError("subject must be a single line")
    return value.strip() or None


def _clean_body(value: str) -> str:
    if not value.strip():
        raise ValueError("body must not be blank")
    return value


class CampaignContent(BaseModel):
    """Message fields shared by the JSON and the one-shot multipart endpoints."""

    body: str = Field(min_length=1, description="Plain-text message body")
    subject: str | None = Field(
        default=None, max_length=255, description="Defaults to DEFAULT_SUBJECT"
    )
    callback_url: HttpUrl | None = Field(
        default=None, description="POSTed once with the final campaign status when it finishes"
    )

    _subject = field_validator("subject")(_clean_subject)
    _body = field_validator("body")(_clean_body)


class CampaignCreate(CampaignContent):
    list_id: str


class DeliveryCounts(BaseModel):
    pending: int
    sending: int
    retrying: int
    delivered: int
    failed: int
    suppressed: int
    cancelled: int


class CampaignOut(BaseModel):
    id: str
    list_id: str
    status: CampaignStatus
    subject: str
    total: int
    processed: int
    percent_complete: float
    counts: DeliveryCounts
    callback_url: str | None
    webhook_status: str | None
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    links: dict[str, str]

    @classmethod
    def from_progress(
        cls, progress: CampaignProgress, *, api_prefix: str, events_token: str | None = None
    ) -> CampaignOut:
        """``events_token`` (when auth is on) makes ``links.events`` usable by an EventSource."""
        c = progress.campaign
        base = f"{api_prefix}/campaigns/{c.id}"
        events = f"{base}/events" + (f"?token={events_token}" if events_token else "")
        return cls(
            id=c.id,
            list_id=c.list_id,
            status=c.status,
            subject=c.subject,
            total=c.total,
            processed=progress.processed,
            percent_complete=progress.percent_complete,
            counts=DeliveryCounts(**{s.value.lower(): n for s, n in progress.counts.items()}),
            callback_url=c.callback_url,
            webhook_status=c.webhook_status,
            created_at=c.created_at,
            started_at=c.started_at,
            completed_at=c.completed_at,
            links={
                "self": base,
                "events": events,
                "deliveries": f"{base}/deliveries",
                "list": f"{api_prefix}/lists/{c.list_id}",
            },
        )


class DeliveryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    email: str
    status: DeliveryStatus
    attempts: int
    last_error: str | None
    next_attempt_at: datetime | None
    sent_at: datetime | None
    updated_at: datetime


class DeliveryPage(BaseModel):
    items: list[DeliveryOut]
    next_cursor: int | None


class IdempotencyConflictOut(BaseModel):
    detail: str
    campaign_id: str
    """The campaign the key already belongs to."""
