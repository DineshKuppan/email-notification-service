from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import JSONResponse

from email_service.api.deps import ClockDep, SessionDep, SettingsDep
from email_service.api.schemas import (
    ImportErrorOut,
    RecipientListImportOut,
    RecipientListOut,
    RecipientOut,
    RecipientPage,
    RejectedRowOut,
)
from email_service.api.uploads import import_csv, import_error_response, read_upload_limited
from email_service.db import repositories as repo
from email_service.services.csv_importer import CsvImportError

router = APIRouter(prefix="/lists", tags=["recipient lists"])


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=RecipientListImportOut,
    responses={413: {"model": ImportErrorOut}, 422: {"model": ImportErrorOut}},
)
async def import_recipient_list(
    session: SessionDep,
    settings: SettingsDep,
    clock: ClockDep,
    file: Annotated[UploadFile, File(description="CSV with an 'email' column")],
    name: Annotated[str | None, Form(max_length=255)] = None,
) -> RecipientListImportOut | JSONResponse:
    """Import a CSV of recipients. Invalid rows are reported but do not fail the import."""
    data = await read_upload_limited(file, settings.max_csv_bytes)
    try:
        rlist, parsed = await import_csv(
            session=session,
            settings=settings,
            clock=clock,
            data=data,
            filename=file.filename,
            name=name,
        )
    except CsvImportError as exc:
        return import_error_response(exc)
    await session.commit()
    return RecipientListImportOut(
        **RecipientListOut.model_validate(rlist).model_dump(),
        rejected_rows=[RejectedRowOut.model_validate(r) for r in parsed.rejected],
    )


@router.get("/{list_id}", response_model=RecipientListOut)
async def get_recipient_list(list_id: str, session: SessionDep) -> RecipientListOut:
    rlist = await repo.get_recipient_list(session, list_id)
    if rlist is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Recipient list not found.")
    return RecipientListOut.model_validate(rlist)


@router.get("/{list_id}/recipients", response_model=RecipientPage)
async def list_recipients(
    list_id: str,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    cursor: Annotated[int | None, Query(description="next_cursor from the previous page")] = None,
) -> RecipientPage:
    if await repo.get_recipient_list(session, list_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Recipient list not found.")
    rows = await repo.list_recipients(session, list_id, limit=limit + 1, after_id=cursor)
    page = rows[:limit]
    return RecipientPage(
        items=[RecipientOut.model_validate(r) for r in page],
        next_cursor=page[-1].id if len(rows) > limit else None,
    )
