from __future__ import annotations

import pytest

from email_service.services.csv_importer import (
    REJECTED_SAMPLE_LIMIT,
    CsvImportError,
    parse_recipients_csv,
)


def parse(text: str | bytes, max_recipients: int = 1000):
    data = text.encode() if isinstance(text, str) else text
    return parse_recipients_csv(data, max_recipients=max_recipients)


def test_header_with_name_and_extra_columns() -> None:
    result = parse("Name,Email,City\nAda,ADA@Example.com,London\nAlan,alan@example.com,\n")
    assert [r.email for r in result.recipients] == ["ada@example.com", "alan@example.com"]
    assert result.recipients[0].name == "Ada"
    assert result.recipients[0].extra == {"City": "London"}
    assert result.recipients[1].extra is None
    assert (result.total_rows, result.valid_count, result.invalid_count) == (2, 2, 0)


@pytest.mark.parametrize("header", ["email", "EMAIL", "Email Address", "e-mail", "email_address"])
def test_header_names_are_recognised(header: str) -> None:
    assert parse(f"{header}\na@example.com\n").valid_count == 1


def test_no_header_uses_first_column_with_at_sign() -> None:
    result = parse("a@example.com\nb@example.com\n")
    assert [r.email for r in result.recipients] == ["a@example.com", "b@example.com"]
    assert result.total_rows == 2


def test_no_header_email_in_second_column() -> None:
    result = parse("Ada,ada@example.com\nAlan,alan@example.com\n")
    assert result.valid_count == 2


def test_utf8_bom_and_crlf_tolerated() -> None:
    result = parse(b"\xef\xbb\xbfemail\r\na@example.com\r\n")
    assert [r.email for r in result.recipients] == ["a@example.com"]


def test_invalid_rows_are_reported_with_line_numbers() -> None:
    result = parse("email,name\na@example.com,A\nnot-an-email,B\n\n,C\nb@@example.com,D\n")
    assert result.valid_count == 1
    assert result.invalid_count == 3
    assert [r.row for r in result.rejected] == [3, 5, 6]
    assert result.rejected[1].reason == "missing email address"
    # blank line (4) is skipped, not counted
    assert result.total_rows == 4


def test_duplicates_after_normalisation_are_dropped() -> None:
    result = parse("email\na@example.com\nA@EXAMPLE.COM\n a@example.com \n")
    assert result.valid_count == 1
    assert result.duplicate_count == 2


def test_rejected_sample_is_capped() -> None:
    rows = "\n".join(f"bad{i}" for i in range(REJECTED_SAMPLE_LIMIT + 50))
    result = parse("email\nok@example.com\n" + rows)
    assert result.invalid_count == REJECTED_SAMPLE_LIMIT + 50
    assert len(result.rejected) == REJECTED_SAMPLE_LIMIT


def test_no_email_column() -> None:
    with pytest.raises(CsvImportError, match="email column"):
        parse("name,city\nAda,London\n")


@pytest.mark.parametrize("text", ["", "\n\n", " , \n"])
def test_empty_file(text: str) -> None:
    with pytest.raises(CsvImportError, match="empty"):
        parse(text)


def test_no_valid_addresses_carries_rejected_rows() -> None:
    with pytest.raises(CsvImportError, match="No valid") as exc_info:
        parse("email\nnope\n")
    assert exc_info.value.status_code == 422
    assert exc_info.value.rejected[0].value == "nope"


def test_non_utf8_rejected() -> None:
    with pytest.raises(CsvImportError, match="UTF-8"):
        parse("email\njörg@example.com\n".encode("latin-1"))


def test_too_many_recipients() -> None:
    text = "email\n" + "\n".join(f"u{i}@example.com" for i in range(4))
    assert parse(text, max_recipients=4).valid_count == 4
    with pytest.raises(CsvImportError) as exc_info:
        parse(text, max_recipients=3)
    assert exc_info.value.status_code == 413
