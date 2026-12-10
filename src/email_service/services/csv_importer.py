"""CSV parsing and validation for recipient imports.

Rules:
- UTF-8 (a BOM is tolerated), comma-delimited.
- A header row is recognised when one of its cells is a known email header (case-insensitive).
  Without a header, the first row containing an ``@`` is treated as data and the email is taken
  from the first column that contains an ``@`` in that row.
- Blank lines are skipped. Invalid addresses are reported, not fatal. Duplicates (after
  normalisation) are dropped and counted.
- The whole import fails only when the file is unreadable, has no email column, has no valid
  address, or has more valid addresses than the configured limit.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field

from email_validator import EmailNotValidError, validate_email

EMAIL_HEADERS = frozenset({"email", "email_address", "emailaddress", "email address", "e-mail"})
NAME_HEADERS = frozenset({"name", "full_name", "fullname", "full name"})
REJECTED_SAMPLE_LIMIT = 100


@dataclass(frozen=True)
class RejectedRow:
    row: int
    value: str
    reason: str


@dataclass(frozen=True)
class ParsedRecipient:
    email: str
    name: str | None = None
    extra: dict[str, str] | None = None


@dataclass
class ParseResult:
    recipients: list[ParsedRecipient] = field(default_factory=list)
    total_rows: int = 0
    invalid_count: int = 0
    duplicate_count: int = 0
    rejected: list[RejectedRow] = field(default_factory=list)

    @property
    def valid_count(self) -> int:
        return len(self.recipients)

    def reject(self, row: int, value: str, reason: str) -> None:
        self.invalid_count += 1
        if len(self.rejected) < REJECTED_SAMPLE_LIMIT:
            self.rejected.append(RejectedRow(row=row, value=value[:320], reason=reason))


class CsvImportError(Exception):
    def __init__(
        self, message: str, *, status_code: int = 422, rejected: list[RejectedRow] | None = None
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.rejected = rejected or []


def normalize_email(value: str) -> str:
    """Validate syntax (no DNS lookup) and return the lower-cased normalised address.

    Raises ``EmailNotValidError`` for invalid input.
    """
    return validate_email(value, check_deliverability=False).normalized.lower()


@dataclass(frozen=True)
class _Layout:
    email_idx: int
    name_idx: int | None
    extra_cols: dict[int, str]
    has_header: bool


def _detect_layout(first_row: list[str]) -> _Layout:
    lowered = [c.strip().lower() for c in first_row]
    for idx, cell in enumerate(lowered):
        if cell in EMAIL_HEADERS:
            name_idx = next((i for i, c in enumerate(lowered) if c in NAME_HEADERS), None)
            extra = {
                i: first_row[i].strip()
                for i, c in enumerate(lowered)
                if i not in (idx, name_idx) and c
            }
            return _Layout(email_idx=idx, name_idx=name_idx, extra_cols=extra, has_header=True)
    for idx, cell in enumerate(first_row):
        if "@" in cell:
            return _Layout(email_idx=idx, name_idx=None, extra_cols={}, has_header=False)
    raise CsvImportError(
        "Could not find an email column. Add a header named 'email' or put addresses in the "
        "first column."
    )


def _cell(row: list[str], idx: int | None) -> str:
    if idx is None or idx >= len(row):
        return ""
    return row[idx].strip()


def parse_recipients_csv(data: bytes, *, max_recipients: int) -> ParseResult:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise CsvImportError("The file must be UTF-8 encoded text.") from exc

    reader = csv.reader(io.StringIO(text, newline=""))
    result = ParseResult()
    seen: set[str] = set()
    layout: _Layout | None = None

    try:
        for row in reader:
            if not any(cell.strip() for cell in row):
                continue
            if layout is None:
                layout = _detect_layout(row)
                if layout.has_header:
                    continue

            result.total_rows += 1
            line = reader.line_num
            raw = _cell(row, layout.email_idx)
            if not raw:
                result.reject(line, raw, "missing email address")
                continue
            try:
                email = normalize_email(raw)
            except EmailNotValidError as exc:
                result.reject(line, raw, str(exc))
                continue
            if email in seen:
                result.duplicate_count += 1
                continue
            seen.add(email)

            if len(result.recipients) >= max_recipients:
                raise CsvImportError(
                    f"The file has more than {max_recipients} valid addresses.", status_code=413
                )
            extra = {
                header: value for i, header in layout.extra_cols.items() if (value := _cell(row, i))
            }
            result.recipients.append(
                ParsedRecipient(
                    email=email,
                    name=_cell(row, layout.name_idx) or None,
                    extra=extra or None,
                )
            )
    except csv.Error as exc:
        raise CsvImportError(f"Malformed CSV near line {reader.line_num}: {exc}") from exc

    if layout is None:
        raise CsvImportError("The file is empty.")
    if not result.recipients:
        raise CsvImportError("No valid email addresses found.", rejected=result.rejected)
    return result
