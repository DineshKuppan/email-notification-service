from __future__ import annotations

from email.message import EmailMessage
from email.policy import SMTP
from email.utils import make_msgid

import aiosmtplib

from email_service.config import Settings
from email_service.providers.base import (
    OutgoingEmail,
    PermanentProviderError,
    SendResult,
    TransientProviderError,
)

# RFC 5322 allows header lines up to 998 characters. With the default 78, Python folds a long
# unbreakable value such as the List-Unsubscribe URL into RFC 2047 encoded-words, which mail
# providers do not recognise as a link, so one-click unsubscribe would silently stop working.
WIRE_POLICY = SMTP.clone(max_line_length=998)


def _describe(exc: aiosmtplib.SMTPResponseException) -> str:
    return f"SMTP {exc.code}: {exc.message}"


class SmtpSender:
    """Sends through an SMTP relay, one connection per message (simple and robust).

    Error mapping:
    - recipient refused with 5xx -> permanent, suppress the address
    - other 5xx on the message (e.g. content rejected) -> permanent, do not suppress
    - auth failure / sender refused -> transient (a config/provider-wide problem: let the
      circuit breaker stop sending instead of failing every recipient)
    - 4xx, timeouts, connection errors -> transient
    """

    name = "smtp"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._msgid_domain = settings.email_from.rsplit("@", 1)[-1]

    def _build(self, email: OutgoingEmail) -> EmailMessage:
        msg = EmailMessage(policy=WIRE_POLICY)
        msg["From"] = email.sender
        msg["To"] = email.to
        msg["Subject"] = email.subject
        msg["Message-ID"] = make_msgid(domain=self._msgid_domain)
        for name, value in email.headers:
            msg[name] = value
        msg.set_content(email.body)
        return msg

    async def send(self, email: OutgoingEmail) -> SendResult:
        s = self._settings
        msg = self._build(email)
        # Serialise here: aiosmtplib would re-flatten an EmailMessage with its own 78-char policy.
        wire = msg.as_bytes(policy=WIRE_POLICY)
        try:
            await aiosmtplib.send(
                wire,
                sender=email.sender,
                recipients=[email.to],
                hostname=s.smtp_host,
                port=s.smtp_port,
                username=s.smtp_username,
                password=s.smtp_password.get_secret_value() if s.smtp_password else None,
                use_tls=s.smtp_use_tls,
                timeout=s.provider_timeout_seconds,
            )
        except aiosmtplib.SMTPRecipientsRefused as exc:
            codes = [r.code for r in exc.recipients]
            detail = "; ".join(_describe(r) for r in exc.recipients)
            if codes and all(c >= 500 for c in codes):
                raise PermanentProviderError(detail, suppress=True) from exc
            raise TransientProviderError(detail) from exc
        except aiosmtplib.SMTPRecipientRefused as exc:
            if exc.code >= 500:
                raise PermanentProviderError(_describe(exc), suppress=True) from exc
            raise TransientProviderError(_describe(exc)) from exc
        except (aiosmtplib.SMTPAuthenticationError, aiosmtplib.SMTPSenderRefused) as exc:
            raise TransientProviderError(_describe(exc)) from exc
        except aiosmtplib.SMTPResponseException as exc:
            if exc.code >= 500:
                raise PermanentProviderError(_describe(exc)) from exc
            raise TransientProviderError(_describe(exc)) from exc
        except (aiosmtplib.SMTPException, OSError, TimeoutError) as exc:
            raise TransientProviderError(f"{type(exc).__name__}: {exc}") from exc
        return SendResult(provider_message_id=msg["Message-ID"])

    async def close(self) -> None:
        return None
