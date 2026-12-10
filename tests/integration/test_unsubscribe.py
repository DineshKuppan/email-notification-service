"""One-click unsubscribe: headers on every message, the public pages, and the effect."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

import aiosmtplib
import httpx
import pytest
from pydantic import AnyHttpUrl, SecretStr
from sqlalchemy import select

from email_service.config import Settings
from email_service.container import Container
from email_service.db.models import Delivery, Suppression, SuppressionReason
from email_service.providers.base import OutgoingEmail, PermanentProviderError
from email_service.providers.smtp import SmtpSender
from email_service.security import sign_token
from email_service.services.unsubscribe import mask_email, unsubscribe_headers, unsubscribe_url
from tests.fakes import MockSender
from tests.helpers import API, FOOTER_MARKER, create_campaign, drain, get_campaign, import_list

ONE_CLICK = {"List-Unsubscribe": "One-Click"}


def headers_of(email: OutgoingEmail) -> dict[str, str]:
    return dict(email.headers)


def link_of(email: OutgoingEmail) -> str:
    return headers_of(email)["List-Unsubscribe"].strip("<>")


def path_of(url: str) -> str:
    return urlparse(url).path


async def send_one(client: httpx.AsyncClient, container: Container, emails: list[str]) -> str:
    cid: str = (await create_campaign(client, await import_list(client, emails)))["id"]
    await drain(container)
    return cid


async def suppression(container: Container, email: str) -> Suppression | None:
    async with container.db.session() as s:
        return await s.get(Suppression, email)


# --- What every message carries -----------------------------------------------------------------


async def test_every_message_has_one_click_headers_and_footer(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    await send_one(client, container, ["a@example.com", "b@example.com"])
    assert len(sender.sent) == 2
    links = set()
    for email in sender.sent:
        h = headers_of(email)
        assert h["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
        url = link_of(email)
        assert url.startswith("http://localhost:8000/unsubscribe/")
        assert h["List-Unsubscribe"] == f"<{url}>"
        assert FOOTER_MARKER in email.body and email.body.rstrip().endswith(url)
        links.add(url)
    assert len(links) == 2  # one personal link per recipient


async def test_footer_can_be_turned_off_but_headers_stay(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    container.settings.unsubscribe_footer = False
    await send_one(client, container, ["a@example.com"])
    email = sender.sent[0]
    assert FOOTER_MARKER not in email.body
    assert "List-Unsubscribe" in headers_of(email)


def test_public_base_url_with_path_prefix() -> None:
    s = Settings(_env_file=None, public_base_url=AnyHttpUrl("https://mail.example.com/ens/"))
    url = unsubscribe_url(s, email="a@example.com", campaign_id="c1")
    assert url.startswith("https://mail.example.com/ens/unsubscribe/")


async def test_smtp_wire_format_keeps_the_link_intact(monkeypatch: pytest.MonkeyPatch) -> None:
    """The bytes handed to the SMTP server: a literal <URL>, unfolded and not RFC 2047-encoded.

    Regression test: with the default 78-char policy the URL became `=?utf-8?q?=3Chttp...`
    and mail providers would not have offered one-click unsubscribe.
    """
    captured: dict[str, Any] = {}

    async def fake_send(message: bytes, **kwargs: Any) -> None:
        captured["wire"] = message
        captured["kwargs"] = kwargs

    monkeypatch.setattr(aiosmtplib, "send", fake_send)
    settings = Settings(_env_file=None, email_provider="smtp")
    url = unsubscribe_url(settings, email="alice+news@example.com", campaign_id="c" * 36)
    assert len(url) > 150  # long enough that a 78-char policy would fold it
    email = OutgoingEmail(
        to="alice+news@example.com",
        sender="no-reply@example.com",
        subject="S",
        body="Hello",
        headers=unsubscribe_headers(url),
    )
    await SmtpSender(settings).send(email)

    wire: bytes = captured["wire"]
    assert isinstance(wire, bytes)
    assert f"\r\nList-Unsubscribe: <{url}>\r\n".encode() in wire
    assert b"\r\nList-Unsubscribe-Post: List-Unsubscribe=One-Click\r\n" in wire
    assert b"=?utf-8?" not in wire
    assert all(len(line) <= 998 for line in wire.split(b"\r\n"))
    assert captured["kwargs"]["recipients"] == ["alice+news@example.com"]


# --- The public pages ----------------------------------------------------------------------------


async def test_get_shows_confirmation_and_does_not_unsubscribe(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    await send_one(client, container, ["alice@example.com"])
    resp = await client.get(path_of(link_of(sender.sent[0])))
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")
    assert "a***@example.com" in resp.text and "alice@" not in resp.text
    assert '<form method="post">' in resp.text
    assert resp.headers["referrer-policy"] == "no-referrer"
    assert resp.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in resp.headers["content-security-policy"]
    assert await suppression(container, "alice@example.com") is None  # GET changed nothing


async def test_one_click_post_unsubscribes(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    cid = await send_one(client, container, ["alice@example.com"])
    path = path_of(link_of(sender.sent[0]))

    resp = await client.post(path, data=ONE_CLICK)  # what a mail provider's button sends
    assert resp.status_code == 200
    assert "unsubscribed" in resp.text.lower()
    sup = await suppression(container, "alice@example.com")
    assert sup is not None
    assert sup.reason is SuppressionReason.UNSUBSCRIBED
    assert sup.detail == f"unsubscribed via link (campaign {cid})"

    # Repeating it (double click, provider retry) is harmless.
    assert (await client.post(path, data=ONE_CLICK)).status_code == 200
    assert (await client.post(path)).status_code == 200  # the confirmation page's form


async def test_unsubscribe_is_public_even_with_api_keys(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    await send_one(client, container, ["a@example.com"])
    container.settings.api_keys = [SecretStr("required-key")]
    path = path_of(link_of(sender.sent[0]))
    assert (await client.get(f"{API}/campaigns/x")).status_code == 401  # API now locked
    assert (await client.get(path)).status_code == 200
    assert (await client.post(path, data=ONE_CLICK)).status_code == 200


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_invalid_links_change_nothing(
    client: httpx.AsyncClient, container: Container, sender: MockSender, method: str
) -> None:
    await send_one(client, container, ["a@example.com"])
    good = path_of(link_of(sender.sent[0]))
    events_token = sign_token(container.settings.signing_key, "events", {"e": "a@example.com"})
    for path in (
        "/unsubscribe/garbage",
        good[:-3] + "xyz",  # tampered signature
        f"/unsubscribe/{events_token}",  # signed, but for another purpose
    ):
        resp = await client.request(method, path)
        assert resp.status_code == 400
        assert "not valid" in resp.text
    assert await suppression(container, "a@example.com") is None


async def test_changing_secret_key_invalidates_old_links(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    await send_one(client, container, ["a@example.com"])
    container.settings.secret_key = SecretStr("r" * 32)
    assert (await client.post(path_of(link_of(sender.sent[0])))).status_code == 400


# --- The effect ---------------------------------------------------------------------------------


async def test_unsubscribed_address_is_skipped_by_later_campaigns(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    container.settings.suppression_window_seconds = 0  # isolate from the resend window
    list_id = await import_list(client, ["alice@example.com", "bob@example.com"])
    await create_campaign(client, list_id)
    await drain(container)
    alice_link = next(link_of(e) for e in sender.sent if e.to == "alice@example.com")
    await client.post(path_of(alice_link), data=ONE_CLICK)

    sender.sent.clear()
    second = (await create_campaign(client, list_id))["id"]
    await drain(container)
    assert [e.to for e in sender.sent] == ["bob@example.com"]
    progress = await get_campaign(client, second)
    assert (progress["counts"]["delivered"], progress["counts"]["suppressed"]) == (1, 1)


async def test_unsubscribe_applies_to_deliveries_already_queued(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    container.settings.suppression_window_seconds = 0
    list_id = await import_list(client, ["alice@example.com"])
    await create_campaign(client, list_id)
    await drain(container)
    queued = (await create_campaign(client, list_id))["id"]  # queued, not yet sent

    await client.post(path_of(link_of(sender.sent[0])), data=ONE_CLICK)
    await drain(container)

    async with container.db.session() as s:
        d = await s.scalar(select(Delivery).where(Delivery.campaign_id == queued))
    assert d is not None and d.status.value == "SUPPRESSED"
    assert len(sender.sent) == 1


async def test_existing_suppression_reason_is_kept(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    """A bounced address that later 'unsubscribes' stays recorded as a permanent failure."""
    sender.script("a@example.com", PermanentProviderError("550 unknown", suppress=True))
    await send_one(client, container, ["a@example.com"])
    bounced_link = unsubscribe_url(container.settings, email="a@example.com", campaign_id="any")
    assert (await client.post(path_of(bounced_link), data=ONE_CLICK)).status_code == 200
    sup = await suppression(container, "a@example.com")
    assert sup is not None and sup.reason is SuppressionReason.PERMANENT_FAILURE


@pytest.mark.parametrize(
    ("email", "masked"),
    [("alice@example.com", "a***@example.com"), ("a+news@example.org", "a***@example.org")],
)
def test_mask_email(email: str, masked: str) -> None:
    assert mask_email(email) == masked
