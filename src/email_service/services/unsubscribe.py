"""One-click unsubscribe (RFC 8058), as required of bulk senders by Gmail and Yahoo since 2024.

Every message carries:
    List-Unsubscribe: <https://PUBLIC_BASE_URL/unsubscribe/{token}>
    List-Unsubscribe-Post: List-Unsubscribe=One-Click
and (by default) a footer line with the same link.

The token is signed (no expiry: links live in inboxes for years) and names the address and
the campaign it came from. POSTing to the link unsubscribes immediately (what a mail
provider's "Unsubscribe" button does). A GET only shows a confirmation page, because mail
scanners and link previewers fetch URLs with GET and must never unsubscribe anyone.
Unsubscribed addresses join the suppression list, so every later or still-queued delivery
to them is skipped.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from email_service.config import Settings
from email_service.db import repositories as repo
from email_service.db.models import SuppressionReason
from email_service.security import TokenError, sign_token, verify_token

UNSUBSCRIBE_PURPOSE = "unsubscribe"


@dataclass(frozen=True)
class UnsubscribeRequest:
    email: str
    campaign_id: str | None


def unsubscribe_url(settings: Settings, *, email: str, campaign_id: str) -> str:
    token = sign_token(settings.signing_key, UNSUBSCRIBE_PURPOSE, {"e": email, "c": campaign_id})
    return f"{str(settings.public_base_url).rstrip('/')}/unsubscribe/{token}"


def unsubscribe_headers(url: str) -> tuple[tuple[str, str], ...]:
    return (
        ("List-Unsubscribe", f"<{url}>"),
        ("List-Unsubscribe-Post", "List-Unsubscribe=One-Click"),
    )


def with_footer(body: str, url: str) -> str:
    return f"{body.rstrip()}\n\n--\nTo stop receiving these emails, unsubscribe here: {url}\n"


def parse_token(settings: Settings, token: str, *, now: datetime) -> UnsubscribeRequest:
    """Raises TokenError for anything that is not a genuine unsubscribe token."""
    data = verify_token(settings.signing_key, UNSUBSCRIBE_PURPOSE, token, now=now)
    email = data.get("e")
    if not isinstance(email, str) or "@" not in email:
        raise TokenError("malformed token")
    campaign = data.get("c")
    return UnsubscribeRequest(
        email=email, campaign_id=campaign if isinstance(campaign, str) else None
    )


async def unsubscribe(session: AsyncSession, request: UnsubscribeRequest, *, now: datetime) -> None:
    """Add the address to the suppression list. Idempotent; keeps an existing entry as is."""
    detail = "unsubscribed via link" + (
        f" (campaign {request.campaign_id})" if request.campaign_id else ""
    )
    await repo.add_suppression(
        session, request.email, reason=SuppressionReason.UNSUBSCRIBED, detail=detail, now=now
    )
    await session.commit()


def mask_email(email: str) -> str:
    """``alice@example.com`` -> ``a***@example.com`` (shown on the public confirmation page)."""
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}"
