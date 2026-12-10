from __future__ import annotations

import logging
from typing import Literal

from fastapi import APIRouter, Response, status
from pydantic import BaseModel

from email_service.api.deps import ContainerDep
from email_service.worker.circuit_breaker import CircuitState

logger = logging.getLogger(__name__)

router = APIRouter(tags=["health"])


class HealthResponse(BaseModel):
    status: str


class ReadinessChecks(BaseModel):
    database: Literal["ok", "unavailable"]
    worker: Literal["running", "stopped", "disabled"]
    email_provider: CircuitState
    provider_consecutive_failures: int


class ReadinessResponse(BaseModel):
    status: Literal["ok", "degraded", "unavailable"]
    checks: ReadinessChecks


@router.get("/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    """Liveness: the process is up and serving requests."""
    return HealthResponse(status="ok")


@router.get(
    "/ready",
    response_model=ReadinessResponse,
    responses={503: {"model": ReadinessResponse, "description": "Database unavailable"}},
)
async def ready(container: ContainerDep, response: Response) -> ReadinessResponse:
    """Readiness, with degradation detail.

    - ``unavailable`` (503): the database cannot be reached; the API cannot work.
    - ``degraded`` (200): the API works (imports, campaign creation, progress) but sending is
      paused: the provider circuit is open or the worker is not running. Work waits in the queue.
    """
    try:
        await container.db.ping()
        database: Literal["ok", "unavailable"] = "ok"
    except Exception:
        logger.exception("readiness: database ping failed")
        database = "unavailable"

    if not container.settings.worker_enabled:
        worker: Literal["running", "stopped", "disabled"] = "disabled"
    else:
        worker = "running" if container.worker.running else "stopped"

    breaker = container.dispatcher.breaker
    checks = ReadinessChecks(
        database=database,
        worker=worker,
        email_provider=breaker.state,
        provider_consecutive_failures=breaker.consecutive_failures,
    )
    if database != "ok":
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        overall: Literal["ok", "degraded", "unavailable"] = "unavailable"
    elif worker == "stopped" or breaker.state is not CircuitState.CLOSED:
        overall = "degraded"
    else:
        overall = "ok"
    return ReadinessResponse(status=overall, checks=checks)
