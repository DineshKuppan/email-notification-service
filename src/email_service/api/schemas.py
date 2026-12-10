from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict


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
