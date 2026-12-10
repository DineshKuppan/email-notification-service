"""Shared helpers for CSV upload endpoints."""

from __future__ import annotations

from fastapi import HTTPException, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from email_service.api.schemas import ImportErrorOut, RejectedRowOut
from email_service.clock import Clock
from email_service.config import Settings
from email_service.db import repositories as repo
from email_service.db.models import RecipientList
from email_service.services.csv_importer import CsvImportError, ParseResult, parse_recipients_csv

_CHUNK = 64 * 1024


async def read_upload_limited(file: UploadFile, limit: int) -> bytes:
    chunks: list[bytes] = []
    size = 0
    while chunk := await file.read(_CHUNK):
        size += len(chunk)
        if size > limit:
            raise HTTPException(
                status.HTTP_413_CONTENT_TOO_LARGE, f"The CSV file is larger than {limit} bytes."
            )
        chunks.append(chunk)
    return b"".join(chunks)


def import_error_response(exc: CsvImportError) -> JSONResponse:
    body = ImportErrorOut(
        detail=exc.message,
        rejected_rows=[RejectedRowOut.model_validate(r) for r in exc.rejected],
    )
    return JSONResponse(status_code=exc.status_code, content=body.model_dump())


async def import_csv(
    *,
    session: AsyncSession,
    settings: Settings,
    clock: Clock,
    file: UploadFile,
    name: str | None,
) -> tuple[RecipientList, ParseResult]:
    """Read, parse and store an uploaded CSV. Raises ``CsvImportError`` / ``HTTPException``.

    Adds the list and its recipients to ``session`` but does not commit.
    """
    data = await read_upload_limited(file, settings.max_csv_bytes)
    # Parsing/validating up to MAX_RECIPIENTS_PER_LIST rows is CPU-bound: keep it off the loop.
    parsed = await run_in_threadpool(
        parse_recipients_csv, data, max_recipients=settings.max_recipients_per_list
    )
    rlist = await repo.create_recipient_list(
        session,
        name=(name or "").strip() or file.filename or "Untitled list",
        source_filename=file.filename,
        parsed=parsed,
        now=clock.now(),
    )
    return rlist, parsed
