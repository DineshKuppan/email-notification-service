"""Server-Sent Events progress stream for the browser client.

    const es = new EventSource(`/api/v1/campaigns/${id}/events`);
    es.addEventListener("progress", (e) => render(JSON.parse(e.data)));
    es.addEventListener("completed", (e) => { render(JSON.parse(e.data)); es.close(); });

Progress is read from the database on every tick (not from an in-memory bus), so the stream is
correct whichever process runs the worker, and after restarts. A ``progress`` event is emitted
only when something changed; a comment line keeps idle connections alive through proxies. The
stream ends with a single ``completed`` event once the campaign is final.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse

from email_service.api.deps import ContainerDep, require_events_access
from email_service.api.schemas import CampaignOut
from email_service.container import Container
from email_service.db.models import TERMINAL_CAMPAIGN_STATUSES
from email_service.services import campaigns as svc

router = APIRouter(prefix="/campaigns", tags=["campaigns"])

KEEPALIVE_SECONDS = 15.0
CLIENT_RETRY_MS = 3000


def _event(name: str, data: str, event_id: int) -> str:
    return f"event: {name}\nid: {event_id}\ndata: {data}\n\n"


async def _snapshot(container: Container, campaign_id: str) -> CampaignOut:
    async with container.db.session() as session:
        progress = await svc.get_progress(session, campaign_id)
    return CampaignOut.from_progress(progress, api_prefix=container.settings.api_prefix)


async def _stream(
    request: Request, container: Container, campaign_id: str, first: CampaignOut
) -> AsyncIterator[str]:
    interval = container.settings.sse_interval_seconds
    yield f"retry: {CLIENT_RETRY_MS}\n\n"
    event_id = 0
    last_data: str | None = None
    idle = 0.0
    snapshot = first
    while True:
        data = snapshot.model_dump_json()
        if data != last_data:
            event_id += 1
            yield _event("progress", data, event_id)
            last_data, idle = data, 0.0
        elif idle >= KEEPALIVE_SECONDS:
            yield ": keep-alive\n\n"
            idle = 0.0

        if snapshot.status in TERMINAL_CAMPAIGN_STATUSES:
            yield _event("completed", data, event_id + 1)
            return
        if await request.is_disconnected():
            return
        await asyncio.sleep(interval)
        idle += interval
        snapshot = await _snapshot(container, campaign_id)


@router.get(
    "/{campaign_id}/events",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}}}, 401: {"description": "Not allowed"}},
    dependencies=[Depends(require_events_access)],
)
async def campaign_events(
    campaign_id: str, request: Request, container: ContainerDep
) -> StreamingResponse:
    """Live progress (``progress`` events), then one ``completed`` event, then the stream closes.

    Authenticate with the usual ``Authorization: Bearer`` header, or (for ``EventSource``,
    which cannot send headers) with the ``token`` in the campaign's ``links.events``.
    """
    try:
        first = await _snapshot(container, campaign_id)
    except svc.CampaignNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Campaign not found.") from exc
    return StreamingResponse(
        _stream(request, container, campaign_id, first),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
