"""Signed, URL-safe tokens (HMAC-SHA256 over a small JSON payload).

Used for:
- SSE stream tokens (purpose ``events``, short-lived): ``EventSource`` cannot send an
  ``Authorization`` header, so the stream URL carries a token scoped to one campaign.
- Unsubscribe links (purpose ``unsubscribe``, no expiry): they sit in recipients' inboxes.

The purpose is part of the signed payload, so a token minted for one use is rejected by the
other. Tokens are signed with SECRET_KEY; rotating it invalidates every outstanding token
(including unsubscribe links already sent), so keep it stable.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from datetime import datetime
from typing import Any


class TokenError(Exception):
    """The token is malformed, forged, expired, or for another purpose."""


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _signature(key: bytes, body: str) -> str:
    return _b64encode(hmac.new(key, body.encode("ascii"), hashlib.sha256).digest())


def sign_token(
    key: bytes, purpose: str, data: dict[str, Any], *, expires_at: datetime | None = None
) -> str:
    payload = {"p": purpose, "d": data, "x": int(expires_at.timestamp()) if expires_at else None}
    body = _b64encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
    return f"{body}.{_signature(key, body)}"


def verify_token(key: bytes, purpose: str, token: str, *, now: datetime) -> dict[str, Any]:
    """Return the token's data, or raise TokenError."""
    body, sep, signature = token.partition(".")
    if not sep or not body or not signature:
        raise TokenError("malformed token")
    if not hmac.compare_digest(signature, _signature(key, body)):
        raise TokenError("bad signature")
    try:
        payload = json.loads(_b64decode(body))
    except (binascii.Error, ValueError) as exc:
        raise TokenError("malformed token") from exc
    if not isinstance(payload, dict) or payload.get("p") != purpose:
        raise TokenError("token is for another purpose")
    expires = payload.get("x")
    if expires is not None and now.timestamp() >= expires:
        raise TokenError("token expired")
    data = payload.get("d")
    if not isinstance(data, dict):
        raise TokenError("malformed token")
    return data
