from __future__ import annotations

import asyncio

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select, update

from email_service.config import Settings
from email_service.container import Container
from email_service.db import repositories as repo
from email_service.db.models import Campaign, Delivery, RecipientList
from email_service.main import create_app
from email_service.providers.base import PermanentProviderError
from tests.fakes import FakeClock, MockSender
from tests.helpers import API, campaign_text, create_campaign, drain, get_campaign, import_list

EMAILS = ["a@example.com", "b@example.com", "c@example.com"]


async def test_campaign_sends_to_every_recipient_once(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    list_id = await import_list(client, EMAILS)
    created = await create_campaign(client, list_id, body="Hi all", subject="News")
    assert created["status"] == "QUEUED"
    assert created["total"] == 3
    assert created["counts"]["pending"] == 3
    assert created["percent_complete"] == 0.0

    assert await drain(container) == 3

    assert sorted(sender.sent_to) == EMAILS
    assert {(e.subject, campaign_text(e.body), e.sender) for e in sender.sent} == {
        ("News", "Hi all", "no-reply@example.com")
    }
    done = await get_campaign(client, created["id"])
    assert done["status"] == "COMPLETED"
    assert done["counts"]["delivered"] == 3
    assert done["processed"] == 3
    assert done["percent_complete"] == 100.0
    assert done["started_at"] is not None
    assert done["completed_at"] is not None


async def test_create_returns_202_with_location(client: httpx.AsyncClient) -> None:
    list_id = await import_list(client, EMAILS)
    resp = await client.post(f"{API}/campaigns", json={"list_id": list_id, "body": "x"})
    assert resp.status_code == 202
    cid = resp.json()["id"]
    assert resp.headers["location"] == f"{API}/campaigns/{cid}"
    assert resp.json()["links"]["events"] == f"{API}/campaigns/{cid}/events"


async def test_default_subject_applied(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    list_id = await import_list(client, ["a@example.com"])
    created = await create_campaign(client, list_id, subject="   ")
    assert created["subject"] == "Notification"
    await drain(container)
    assert sender.sent[0].subject == "Notification"


async def test_idempotency_key_returns_same_campaign(
    client: httpx.AsyncClient, container: Container
) -> None:
    list_id = await import_list(client, EMAILS)
    headers = {"Idempotency-Key": "abc-123"}
    first = await client.post(
        f"{API}/campaigns", json={"list_id": list_id, "body": "x"}, headers=headers
    )
    second = await client.post(
        f"{API}/campaigns", json={"list_id": list_id, "body": "x"}, headers=headers
    )
    assert (first.status_code, second.status_code) == (202, 200)
    assert first.json()["id"] == second.json()["id"]
    async with container.db.session() as s:
        assert await s.scalar(select(func.count()).select_from(Delivery)) == 3


async def test_unknown_list_is_404(client: httpx.AsyncClient) -> None:
    resp = await client.post(f"{API}/campaigns", json={"list_id": "nope", "body": "x"})
    assert resp.status_code == 404


async def test_unknown_campaign_is_404(client: httpx.AsyncClient) -> None:
    assert (await client.get(f"{API}/campaigns/nope")).status_code == 404


@pytest.mark.parametrize(
    "payload",
    [
        {"body": ""},
        {"body": "   \n "},
        {"body": "x", "subject": "Hi\r\nBcc: evil@example.com"},
        {"body": "x", "subject": "s" * 256},
        {"body": "x", "callback_url": "not a url"},
    ],
)
async def test_invalid_payload_is_422(client: httpx.AsyncClient, payload: dict[str, str]) -> None:
    list_id = await import_list(client, EMAILS)
    resp = await client.post(f"{API}/campaigns", json={"list_id": list_id, **payload})
    assert resp.status_code == 422


async def test_body_longer_than_limit_is_422(
    client: httpx.AsyncClient, container: Container
) -> None:
    container.settings.max_body_chars = 10
    list_id = await import_list(client, EMAILS)
    resp = await client.post(f"{API}/campaigns", json={"list_id": list_id, "body": "x" * 11})
    assert resp.status_code == 422
    assert "at most 10" in resp.text


async def test_permanent_failure_marks_campaign_completed_with_failures(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    sender.script("b@example.com", PermanentProviderError("550 no such user", suppress=True))
    list_id = await import_list(client, EMAILS)
    created = await create_campaign(client, list_id)
    await drain(container)

    done = await get_campaign(client, created["id"])
    assert done["status"] == "COMPLETED_WITH_FAILURES"
    assert done["counts"]["delivered"] == 2
    assert done["counts"]["failed"] == 1
    assert done["percent_complete"] == 100.0


async def test_unexpected_sender_exception_is_retried_not_fatal(
    client: httpx.AsyncClient, container: Container, sender: MockSender, clock: FakeClock
) -> None:
    container.settings.retry_jitter_ratio = 0
    sender.script("a@example.com", RuntimeError("boom"))
    list_id = await import_list(client, EMAILS)
    created = await create_campaign(client, list_id)
    await drain(container)
    mid = await get_campaign(client, created["id"])
    assert (mid["counts"]["delivered"], mid["counts"]["retrying"]) == (2, 1)

    clock.advance(container.settings.retry_base_delay_seconds)
    await drain(container)
    done = await get_campaign(client, created["id"])
    assert done["status"] == "COMPLETED"
    assert sender.attempts["a@example.com"] == 2


async def test_batches_respect_batch_size(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    container.settings.worker_batch_size = 2
    list_id = await import_list(client, [f"u{i}@example.com" for i in range(5)])
    created = await create_campaign(client, list_id)

    assert await container.dispatcher.run_once() == 2
    mid = await get_campaign(client, created["id"])
    assert mid["status"] == "PROCESSING"
    assert (mid["counts"]["delivered"], mid["counts"]["pending"]) == (2, 3)
    assert mid["percent_complete"] == 40.0

    await drain(container)
    assert len(sender.sent) == 5


# --- One-shot import + send -----------------------------------------------------------------


async def test_one_shot_import_and_send(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    resp = await client.post(
        f"{API}/campaigns:send",
        files={"file": ("l.csv", b"email\na@example.com\nbad\nb@example.com\n", "text/csv")},
        data={"body": "Hello", "subject": "Hi"},
    )
    assert resp.status_code == 202, resp.text
    assert resp.json()["total"] == 2
    await drain(container)
    assert sorted(sender.sent_to) == ["a@example.com", "b@example.com"]


async def test_one_shot_idempotency_does_not_reimport(
    client: httpx.AsyncClient, container: Container
) -> None:
    async def post() -> httpx.Response:
        return await client.post(
            f"{API}/campaigns:send",
            files={"file": ("l.csv", b"a@example.com\n", "text/csv")},
            data={"body": "Hello"},
            headers={"Idempotency-Key": "k1"},
        )

    first, second = await post(), await post()
    assert (first.status_code, second.status_code) == (202, 200)
    assert first.json()["id"] == second.json()["id"]
    async with container.db.session() as s:
        assert await s.scalar(select(func.count()).select_from(RecipientList)) == 1


async def test_one_shot_validates_before_import(
    client: httpx.AsyncClient, container: Container
) -> None:
    resp = await client.post(
        f"{API}/campaigns:send",
        files={"file": ("l.csv", b"a@example.com\n", "text/csv")},
        data={"body": "   "},
    )
    assert resp.status_code == 422


async def test_one_shot_bad_csv_returns_import_error(client: httpx.AsyncClient) -> None:
    resp = await client.post(
        f"{API}/campaigns:send",
        files={"file": ("l.csv", b"email\nnope\n", "text/csv")},
        data={"body": "Hello"},
    )
    assert resp.status_code == 422
    assert resp.json()["rejected_rows"][0]["value"] == "nope"


# --- Background worker via lifespan ----------------------------------------------------------


async def test_background_worker_completes_campaign(settings: Settings, clock: FakeClock) -> None:
    settings.worker_enabled = True
    settings.worker_poll_interval_seconds = 0.01
    sender = MockSender()
    app: FastAPI = create_app(settings, clock=clock, sender=sender)
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        assert app.state.container.worker.running
        list_id = await import_list(client, EMAILS)
        created = await create_campaign(client, list_id)
        for _ in range(200):
            if (await get_campaign(client, created["id"]))["status"] == "COMPLETED":
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("campaign did not complete")
    assert not app.state.container.worker.running
    assert sender.closed
    assert sorted(sender.sent_to) == EMAILS


# --- Request edge cases for POST /api/v1/campaigns ---------------------------------------------


@pytest.mark.parametrize(
    ("payload", "why"),
    [
        ({}, "empty object"),
        ({"body": "x"}, "missing list_id"),
        ({"list_id": "__LIST__"}, "missing body"),
        ({"list_id": 123, "body": "x"}, "list_id must be a string"),
        ({"list_id": "__LIST__", "body": None}, "null body"),
        ({"list_id": "__LIST__", "body": "x", "callback_url": "ftp://h.example.com/x"}, "scheme"),
        ({"list_id": "__LIST__", "body": "x", "callback_url": "/relative/hook"}, "relative url"),
        ({"list_id": "__LIST__", "body": "x", "subject": "a\nb"}, "newline in subject"),
        ({"list_id": "__LIST__", "body": "x", "subject": "a\rb"}, "carriage return"),
    ],
)
async def test_create_rejects_invalid_requests(
    client: httpx.AsyncClient, payload: dict[str, object], why: str
) -> None:
    list_id = await import_list(client, EMAILS)
    body = {k: (list_id if v == "__LIST__" else v) for k, v in payload.items()}
    resp = await client.post(f"{API}/campaigns", json=body)
    assert resp.status_code == 422, why


async def test_create_rejects_malformed_json(client: httpx.AsyncClient) -> None:
    resp = await client.post(
        f"{API}/campaigns", content=b'{"list_id": ', headers={"Content-Type": "application/json"}
    )
    assert resp.status_code == 422


async def test_create_rejects_form_encoded_body(client: httpx.AsyncClient) -> None:
    list_id = await import_list(client, EMAILS)
    resp = await client.post(f"{API}/campaigns", data={"list_id": list_id, "body": "x"})
    assert resp.status_code == 422


async def test_create_rejects_overlong_idempotency_key(client: httpx.AsyncClient) -> None:
    list_id = await import_list(client, EMAILS)
    resp = await client.post(
        f"{API}/campaigns",
        json={"list_id": list_id, "body": "x"},
        headers={"Idempotency-Key": "k" * 256},
    )
    assert resp.status_code == 422


async def test_body_and_subject_length_boundaries(
    client: httpx.AsyncClient, container: Container
) -> None:
    container.settings.max_body_chars = 20
    list_id = await import_list(client, EMAILS)

    async def post(**fields: str) -> int:
        resp = await client.post(f"{API}/campaigns", json={"list_id": list_id, **fields})
        return resp.status_code

    assert await post(body="x" * 20) == 202
    assert await post(body="x" * 21) == 422
    assert await post(body="x", subject="s" * 255) == 202
    assert await post(body="x", subject="s" * 256) == 422


async def test_unicode_content_is_delivered_intact(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    body = "Hello 👋\nこんにちは — ¡Hola! Ünïcødé\n\nLine 4"
    subject = "Grüße 🎉 お知らせ"
    await create_campaign(
        client, await import_list(client, ["a@example.com"]), body=body, subject=subject
    )
    await drain(container)
    assert (sender.sent[0].subject, campaign_text(sender.sent[0].body)) == (subject, body)


async def test_subject_is_trimmed(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    created = await create_campaign(
        client, await import_list(client, ["a@example.com"]), subject="  Weekly news  "
    )
    assert created["subject"] == "Weekly news"


async def test_unknown_fields_are_ignored(client: httpx.AsyncClient) -> None:
    list_id = await import_list(client, EMAILS)
    resp = await client.post(
        f"{API}/campaigns", json={"list_id": list_id, "body": "x", "priority": "high"}
    )
    assert resp.status_code == 202


# --- Idempotency-Key reuse ---------------------------------------------------------------------


async def campaign_count(container: Container) -> int:
    async with container.db.session() as s:
        return int(await s.scalar(select(func.count()).select_from(Campaign)) or 0)


@pytest.mark.parametrize(
    "change",
    [
        {"body": "a different message"},
        {"subject": "A different subject"},
        {"callback_url": "https://hooks.example.com/other"},
        {"list_id": "__OTHER_LIST__"},
    ],
    ids=["body", "subject", "callback_url", "list_id"],
)
async def test_key_reused_with_different_payload_is_409(
    client: httpx.AsyncClient,
    container: Container,
    sender: MockSender,
    change: dict[str, str],
) -> None:
    list_id = await import_list(client, ["a@example.com"])
    other_list = await import_list(client, ["b@example.com"])
    original = {
        "list_id": list_id,
        "body": "one",
        "subject": "Hi",
        "callback_url": "https://hooks.example.com/x",
    }
    headers = {"Idempotency-Key": "same-key"}
    first = await client.post(f"{API}/campaigns", json=original, headers=headers)
    assert first.status_code == 202

    changed = original | {
        k: (other_list if v == "__OTHER_LIST__" else v) for k, v in change.items()
    }
    resp = await client.post(f"{API}/campaigns", json=changed, headers=headers)
    assert resp.status_code == 409
    assert resp.json()["campaign_id"] == first.json()["id"]
    assert "different request" in resp.json()["detail"]
    assert await campaign_count(container) == 1

    # The conflict changes nothing: the original request still replays, and only it is sent.
    replay = await client.post(f"{API}/campaigns", json=original, headers=headers)
    assert (replay.status_code, replay.json()["id"]) == (200, first.json()["id"])
    await drain(container)
    assert [(e.to, campaign_text(e.body)) for e in sender.sent] == [("a@example.com", "one")]


@pytest.mark.parametrize(
    ("first_extra", "second_extra"),
    [
        ({"subject": "Hi"}, {"subject": "  Hi  "}),  # trimmed to the same subject
        ({}, {"subject": "Notification"}),  # omitted subject == explicit default subject
        ({}, {"subject": "   "}),  # blank subject falls back to the default
        ({}, {"priority": "high"}),  # unknown fields are ignored, so not part of the request
    ],
    ids=["trimmed-subject", "explicit-default", "blank-subject", "unknown-field"],
)
async def test_equivalent_payload_replays(
    client: httpx.AsyncClient,
    container: Container,
    first_extra: dict[str, str],
    second_extra: dict[str, str],
) -> None:
    list_id = await import_list(client, ["a@example.com"])
    headers = {"Idempotency-Key": "k"}
    base = {"list_id": list_id, "body": "same"}
    first = await client.post(f"{API}/campaigns", json=base | first_extra, headers=headers)
    second = await client.post(f"{API}/campaigns", json=base | second_extra, headers=headers)
    assert (first.status_code, second.status_code) == (202, 200)
    assert second.json()["id"] == first.json()["id"]
    assert await campaign_count(container) == 1


async def test_key_reused_across_endpoints_is_409(client: httpx.AsyncClient) -> None:
    list_id = await import_list(client, ["a@example.com"])
    headers = {"Idempotency-Key": "shared"}
    first = await client.post(
        f"{API}/campaigns", json={"list_id": list_id, "body": "Hello"}, headers=headers
    )
    assert first.status_code == 202
    resp = await client.post(
        f"{API}/campaigns:send",
        files={"file": ("l.csv", b"a@example.com\n", "text/csv")},
        data={"body": "Hello"},
        headers=headers,
    )
    assert resp.status_code == 409
    assert resp.json()["campaign_id"] == first.json()["id"]


async def test_one_shot_key_reused_with_different_file_is_409(
    client: httpx.AsyncClient, container: Container
) -> None:
    async def send(csv: bytes, body: str = "Hello") -> httpx.Response:
        return await client.post(
            f"{API}/campaigns:send",
            files={"file": ("l.csv", csv, "text/csv")},
            data={"body": body},
            headers={"Idempotency-Key": "upload-1"},
        )

    first = await send(b"a@example.com\n")
    assert first.status_code == 202
    assert (await send(b"a@example.com\n")).status_code == 200
    for resp in (await send(b"b@example.com\n"), await send(b"a@example.com\n", body="Other")):
        assert resp.status_code == 409
        assert resp.json()["campaign_id"] == first.json()["id"]
    async with container.db.session() as s:
        # Conflicting uploads were not imported.
        assert await s.scalar(select(func.count()).select_from(RecipientList)) == 1


async def test_legacy_campaign_without_fingerprint_still_replays(
    client: httpx.AsyncClient, container: Container
) -> None:
    """Campaigns created before fingerprints existed keep the old replay behaviour."""
    list_id = await import_list(client, ["a@example.com"])
    headers = {"Idempotency-Key": "legacy"}
    first = await client.post(
        f"{API}/campaigns", json={"list_id": list_id, "body": "one"}, headers=headers
    )
    async with container.db.session() as s:
        await s.execute(update(Campaign).values(request_fingerprint=None))
        await s.commit()
    resp = await client.post(
        f"{API}/campaigns", json={"list_id": list_id, "body": "two"}, headers=headers
    )
    assert (resp.status_code, resp.json()["id"]) == (200, first.json()["id"])


async def test_requests_without_a_key_are_never_deduplicated(
    client: httpx.AsyncClient, container: Container
) -> None:
    list_id = await import_list(client, ["a@example.com"])
    for _ in range(2):
        resp = await client.post(f"{API}/campaigns", json={"list_id": list_id, "body": "x"})
        assert resp.status_code == 202
    assert await campaign_count(container) == 2


async def test_same_list_can_be_used_by_several_campaigns(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    container.settings.suppression_window_seconds = 0
    list_id = await import_list(client, ["a@example.com"])
    ids = {(await create_campaign(client, list_id, body=f"msg {i}"))["id"] for i in range(3)}
    assert len(ids) == 3
    await drain(container)
    assert sorted(campaign_text(e.body) for e in sender.sent) == ["msg 0", "msg 1", "msg 2"]


@pytest.mark.parametrize(("body", "expected"), [("same", 200), ("different", 409)])
async def test_idempotency_race_resolved_by_unique_constraint(
    client: httpx.AsyncClient,
    container: Container,
    monkeypatch: pytest.MonkeyPatch,
    body: str,
    expected: int,
) -> None:
    """Two requests with one key race past the lookup; the unique index decides the winner."""
    list_id = await import_list(client, ["a@example.com"])
    headers = {"Idempotency-Key": "race"}
    winner = await client.post(
        f"{API}/campaigns", json={"list_id": list_id, "body": "same"}, headers=headers
    )
    assert winner.status_code == 202

    real_lookup = repo.get_campaign_by_idempotency_key
    calls = 0

    async def racing_lookup(session, key):  # type: ignore[no-untyped-def]
        nonlocal calls
        calls += 1
        # First lookup (before insert) misses, as if the winner had not committed yet.
        return None if calls == 1 else await real_lookup(session, key)

    monkeypatch.setattr(repo, "get_campaign_by_idempotency_key", racing_lookup)
    loser = await client.post(
        f"{API}/campaigns", json={"list_id": list_id, "body": body}, headers=headers
    )
    assert calls == 2  # the insert hit the unique index, then the winner was looked up
    assert loser.status_code == expected
    if expected == 200:
        assert loser.json()["id"] == winner.json()["id"]
    else:
        assert loser.json()["campaign_id"] == winner.json()["id"]
    assert await campaign_count(container) == 1
