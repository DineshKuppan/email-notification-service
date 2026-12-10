from __future__ import annotations

import hashlib
from typing import Annotated, Any

from fastapi import (
    APIRouter,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Response,
    UploadFile,
    status,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from email_service.api.deps import ClockDep, NotifierDep, SessionDep, SettingsDep, events_token
from email_service.api.schemas import (
    CampaignContent,
    CampaignCreate,
    CampaignOut,
    DeliveryOut,
    DeliveryPage,
    IdempotencyConflictOut,
    ImportErrorOut,
)
from email_service.api.uploads import import_csv, import_error_response, read_upload_limited
from email_service.clock import Clock
from email_service.config import Settings
from email_service.db import repositories as repo
from email_service.db.models import CampaignStatus, DeliveryStatus
from email_service.services import campaigns as svc
from email_service.services.csv_importer import CsvImportError

router = APIRouter(prefix="/campaigns", tags=["campaigns"])

IdempotencyKey = Annotated[
    str | None,
    Header(
        alias="Idempotency-Key",
        max_length=255,
        description=(
            "Repeat a create safely: the same key with the same request returns the original "
            "campaign (200). Reusing the key with a different request is rejected (409)."
        ),
    ),
]


def _check_body_length(content: CampaignContent, settings: Settings) -> None:
    if len(content.body) > settings.max_body_chars:
        raise RequestValidationError(
            [
                {
                    "type": "string_too_long",
                    "loc": ("body", "body"),
                    "msg": f"body must be at most {settings.max_body_chars} characters",
                    "input": None,
                }
            ]
        )


def _request(
    content: CampaignContent,
    list_id: str,
    settings: Settings,
    key: str | None,
    fingerprint: str | None,
) -> svc.CampaignRequest:
    return svc.CampaignRequest(
        list_id=list_id,
        subject=content.subject or settings.default_subject,
        body=content.body,
        callback_url=str(content.callback_url) if content.callback_url else None,
        idempotency_key=key or None,
        fingerprint=fingerprint,
    )


def _content_fields(content: CampaignContent, settings: Settings) -> dict[str, object]:
    """The validated, normalised message fields that identify a request."""
    return {
        "subject": content.subject or settings.default_subject,
        "body": content.body,
        "callback_url": str(content.callback_url) if content.callback_url else None,
    }


def _conflict(exc: svc.IdempotencyKeyConflict) -> JSONResponse:
    body = IdempotencyConflictOut(
        detail=(
            "This Idempotency-Key was already used with a different request. "
            "Use a new key for a new campaign."
        ),
        campaign_id=exc.campaign_id,
    )
    return JSONResponse(status_code=status.HTTP_409_CONFLICT, content=body.model_dump())


_CONFLICT_RESPONSE: dict[int | str, dict[str, Any]] = {
    409: {
        "model": IdempotencyConflictOut,
        "description": "Idempotency-Key already used with a different request",
    }
}


def _out(progress: svc.CampaignProgress, settings: Settings, clock: Clock) -> CampaignOut:
    token = events_token(settings, clock, progress.campaign.id) if settings.auth_enabled else None
    return CampaignOut.from_progress(progress, api_prefix=settings.api_prefix, events_token=token)


async def _accepted(
    session: SessionDep,
    settings: Settings,
    clock: Clock,
    campaign_id: str,
    created: bool,
    response: Response,
) -> CampaignOut:
    progress = await svc.get_progress(session, campaign_id)
    out = _out(progress, settings, clock)
    response.status_code = status.HTTP_202_ACCEPTED if created else status.HTTP_200_OK
    response.headers["Location"] = out.links["self"]
    return out


@router.post(
    "",
    response_model=CampaignOut,
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        200: {"description": "Idempotent replay: the campaign already exists"},
        **_CONFLICT_RESPONSE,
    },
)
async def create_campaign(
    payload: CampaignCreate,
    response: Response,
    session: SessionDep,
    settings: SettingsDep,
    clock: ClockDep,
    idempotency_key: IdempotencyKey = None,
) -> CampaignOut | JSONResponse:
    """Queue a plain-text message for every recipient of an imported list."""
    _check_body_length(payload, settings)
    fingerprint = svc.request_fingerprint(
        "POST /campaigns", list_id=payload.list_id, **_content_fields(payload, settings)
    )
    try:
        campaign, created = await svc.create_campaign(
            session,
            _request(payload, payload.list_id, settings, idempotency_key, fingerprint),
            now=clock.now(),
        )
    except svc.ListNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Recipient list not found.") from exc
    except svc.IdempotencyKeyConflict as exc:
        return _conflict(exc)
    return await _accepted(session, settings, clock, campaign.id, created, response)


@router.post(
    ":send",
    response_model=CampaignOut,
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        200: {"description": "Idempotent replay: the campaign already exists"},
        413: {"model": ImportErrorOut},
        422: {"model": ImportErrorOut},
        **_CONFLICT_RESPONSE,
    },
)
async def import_and_send(
    response: Response,
    session: SessionDep,
    settings: SettingsDep,
    clock: ClockDep,
    file: Annotated[UploadFile, File(description="CSV with an 'email' column")],
    body: Annotated[str, Form()],
    subject: Annotated[str | None, Form()] = None,
    callback_url: Annotated[str | None, Form()] = None,
    list_name: Annotated[str | None, Form(max_length=255)] = None,
    idempotency_key: IdempotencyKey = None,
) -> CampaignOut | JSONResponse:
    """One call for the web app: import the CSV and queue the message to every address."""
    try:
        content = CampaignContent(body=body, subject=subject, callback_url=callback_url or None)
    except ValidationError as exc:
        raise RequestValidationError(exc.errors(include_url=False)) from exc
    _check_body_length(content, settings)

    data = await read_upload_limited(file, settings.max_csv_bytes)
    fingerprint = svc.request_fingerprint(
        "POST /campaigns:send",
        file_sha256=hashlib.sha256(data).hexdigest(),
        list_name=(list_name or "").strip() or None,
        **_content_fields(content, settings),
    )
    try:
        if idempotency_key:
            # Check before importing, so a replay never creates an orphan list.
            existing = await svc.find_replay(session, idempotency_key, fingerprint=fingerprint)
            if existing is not None:
                return await _accepted(session, settings, clock, existing.id, False, response)
        try:
            rlist, _ = await import_csv(
                session=session,
                settings=settings,
                clock=clock,
                data=data,
                filename=file.filename,
                name=list_name,
            )
        except CsvImportError as exc:
            return import_error_response(exc)
        campaign, created = await svc.create_campaign(
            session,
            _request(content, rlist.id, settings, idempotency_key, fingerprint),
            now=clock.now(),
        )
    except svc.IdempotencyKeyConflict as exc:
        await session.rollback()
        return _conflict(exc)
    return await _accepted(session, settings, clock, campaign.id, created, response)


@router.get("/{campaign_id}", response_model=CampaignOut)
async def get_campaign(
    campaign_id: str, session: SessionDep, settings: SettingsDep, clock: ClockDep
) -> CampaignOut:
    """Progress of a campaign: status, per-status counts and percent complete.

    With authentication on, ``links.events`` carries a fresh short-lived stream token, so a
    browser can open the progress stream with ``new EventSource(links.events)``.
    """
    try:
        progress = await svc.get_progress(session, campaign_id)
    except svc.CampaignNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Campaign not found.") from exc
    return _out(progress, settings, clock)


@router.get("/{campaign_id}/deliveries", response_model=DeliveryPage)
async def list_deliveries(
    campaign_id: str,
    session: SessionDep,
    status_filter: Annotated[DeliveryStatus | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    cursor: Annotated[int | None, Query(description="next_cursor from the previous page")] = None,
) -> DeliveryPage:
    """Per-recipient detail: status, attempts and the last error. Filter with ``?status=FAILED``."""
    if await repo.get_campaign(session, campaign_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Campaign not found.")
    rows = await repo.list_deliveries(
        session, campaign_id, status=status_filter, limit=limit + 1, after_id=cursor
    )
    page = rows[:limit]
    return DeliveryPage(
        items=[DeliveryOut.model_validate(d) for d in page],
        next_cursor=page[-1].id if len(rows) > limit else None,
    )


@router.post(
    "/{campaign_id}/cancel",
    response_model=CampaignOut,
    responses={409: {"description": "The campaign has already finished"}},
)
async def cancel_campaign(
    campaign_id: str,
    session: SessionDep,
    settings: SettingsDep,
    clock: ClockDep,
    notifier: NotifierDep,
) -> CampaignOut:
    """Stop a campaign. Messages already being sent finish; everything still queued is cancelled."""
    try:
        await svc.cancel_campaign(session, campaign_id, now=clock.now())
    except svc.CampaignNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Campaign not found.") from exc
    except svc.CampaignAlreadyFinished as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "Campaign has already finished.") from exc
    await notifier.schedule(campaign_id, CampaignStatus.CANCELLED)
    progress = await svc.get_progress(session, campaign_id)
    return _out(progress, settings, clock)
