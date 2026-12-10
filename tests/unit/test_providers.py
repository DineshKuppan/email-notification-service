from __future__ import annotations

from email import message_from_bytes
from email.policy import default
from typing import Any

import aiosmtplib
import pytest

from email_service.config import Settings
from email_service.providers import build_sender
from email_service.providers.base import (
    OutgoingEmail,
    PermanentProviderError,
    TransientProviderError,
)
from email_service.providers.console import ConsoleSender
from email_service.providers.smtp import SmtpSender

EMAIL = OutgoingEmail(to="a@example.com", sender="no-reply@example.com", subject="S", body="B")


def smtp_settings(**overrides: Any) -> Settings:
    return Settings(
        _env_file=None,
        email_provider="smtp",
        smtp_host="mail.test",
        smtp_port=2525,
        smtp_username="user",
        smtp_password="pw",
        **overrides,
    )


def test_build_sender_selects_provider() -> None:
    assert isinstance(build_sender(Settings(_env_file=None)), ConsoleSender)
    assert isinstance(build_sender(smtp_settings()), SmtpSender)


async def test_console_sender_returns_message_id() -> None:
    result = await ConsoleSender().send(EMAIL)
    assert result.provider_message_id and result.provider_message_id.startswith("console-")


async def test_smtp_builds_plain_text_message(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    async def fake_send(message: bytes, **kwargs: Any) -> None:
        captured["message"] = message_from_bytes(message, policy=default)
        captured["kwargs"] = kwargs

    monkeypatch.setattr(aiosmtplib, "send", fake_send)
    result = await SmtpSender(smtp_settings(smtp_use_tls=True)).send(EMAIL)

    msg = captured["message"]
    assert (msg["To"], msg["From"], msg["Subject"]) == (
        "a@example.com",
        "no-reply@example.com",
        "S",
    )
    assert msg.get_content_type() == "text/plain"
    assert msg.get_content().strip() == "B"
    assert result.provider_message_id == msg["Message-ID"]
    kwargs = captured["kwargs"]
    assert (kwargs["hostname"], kwargs["port"], kwargs["use_tls"]) == ("mail.test", 2525, True)
    assert (kwargs["username"], kwargs["password"]) == ("user", "pw")
    assert (kwargs["sender"], kwargs["recipients"]) == ("no-reply@example.com", ["a@example.com"])


@pytest.mark.parametrize(
    ("exc", "expected", "suppress"),
    [
        (
            aiosmtplib.SMTPRecipientsRefused(
                [aiosmtplib.SMTPRecipientRefused(550, "no such user", "a@example.com")]
            ),
            PermanentProviderError,
            True,
        ),
        (
            aiosmtplib.SMTPRecipientsRefused(
                [aiosmtplib.SMTPRecipientRefused(450, "mailbox busy", "a@example.com")]
            ),
            TransientProviderError,
            None,
        ),
        (
            aiosmtplib.SMTPRecipientRefused(551, "user not local", "a@example.com"),
            PermanentProviderError,
            True,
        ),
        (aiosmtplib.SMTPDataError(554, "message rejected"), PermanentProviderError, False),
        (aiosmtplib.SMTPDataError(451, "try later"), TransientProviderError, None),
        (aiosmtplib.SMTPAuthenticationError(535, "bad creds"), TransientProviderError, None),
        (
            aiosmtplib.SMTPSenderRefused(550, "sender denied", "no-reply@example.com"),
            TransientProviderError,
            None,
        ),
        (aiosmtplib.SMTPConnectError("refused"), TransientProviderError, None),
        (aiosmtplib.SMTPTimeoutError("timed out"), TransientProviderError, None),
        (aiosmtplib.SMTPServerDisconnected("gone"), TransientProviderError, None),
        (ConnectionResetError("reset"), TransientProviderError, None),
    ],
)
async def test_smtp_error_classification(
    monkeypatch: pytest.MonkeyPatch,
    exc: Exception,
    expected: type[Exception],
    suppress: bool | None,
) -> None:
    async def fake_send(*_: Any, **__: Any) -> None:
        raise exc

    monkeypatch.setattr(aiosmtplib, "send", fake_send)
    with pytest.raises(expected) as exc_info:
        await SmtpSender(smtp_settings()).send(EMAIL)
    if suppress is not None:
        assert isinstance(exc_info.value, PermanentProviderError)
        assert exc_info.value.suppress is suppress
