"""Public unsubscribe pages: the target of every email's List-Unsubscribe link.

No API key: the signed token in the URL is the credential. Pages are plain HTML (a recipient
opens them in a browser), set no cookies, and forbid framing and referrers (the URL holds
the token).
"""

from __future__ import annotations

from html import escape

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from email_service.api.deps import ClockDep, SessionDep, SettingsDep
from email_service.security import TokenError
from email_service.services import unsubscribe as svc

router = APIRouter(prefix="/unsubscribe", tags=["unsubscribe"])

_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"
    ),
}


def _page(title: str, body: str, status_code: int = 200) -> HTMLResponse:
    html = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)}</title>
<style>
  body {{ font: 16px/1.5 system-ui, sans-serif; max-width: 32rem; margin: 4rem auto;
         padding: 0 1rem; color: #1f2328; }}
  button {{ font: inherit; padding: .5rem 1.25rem; border: 0; border-radius: .375rem;
           background: #1f2328; color: #fff; cursor: pointer; }}
</style></head>
<body><h1>{escape(title)}</h1>{body}</body></html>"""
    return HTMLResponse(html, status_code=status_code, headers=_HEADERS)


def _invalid() -> HTMLResponse:
    return _page(
        "Link not valid",
        "<p>This unsubscribe link is invalid or incomplete. Please use the link from the "
        "email exactly as it was sent.</p>",
        status_code=400,
    )


@router.get("/{token}", response_class=HTMLResponse)
async def confirm_page(token: str, settings: SettingsDep, clock: ClockDep) -> HTMLResponse:
    """Confirmation page. Opening the link never unsubscribes on its own (scanners use GET)."""
    try:
        request = svc.parse_token(settings, token, now=clock.now())
    except TokenError:
        return _invalid()
    who = escape(svc.mask_email(request.email))
    return _page(
        "Unsubscribe",
        f"<p>Stop sending emails to <strong>{who}</strong>?</p>"
        '<form method="post"><button type="submit">Unsubscribe</button></form>',
    )


@router.post("/{token}", response_class=HTMLResponse)
async def unsubscribe(
    token: str, session: SessionDep, settings: SettingsDep, clock: ClockDep
) -> HTMLResponse:
    """Unsubscribe. Also the RFC 8058 one-click endpoint (body ``List-Unsubscribe=One-Click``).

    Idempotent: repeating it is harmless and returns the same page.
    """
    try:
        request = svc.parse_token(settings, token, now=clock.now())
    except TokenError:
        return _invalid()
    await svc.unsubscribe(session, request, now=clock.now())
    who = escape(svc.mask_email(request.email))
    return _page(
        "You are unsubscribed",
        f"<p><strong>{who}</strong> will not receive further emails from us.</p>",
    )
