from __future__ import annotations

import json
import logging
import sys
from collections.abc import Iterator

import httpx
import pytest

from email_service.config import Settings
from email_service.container import Container
from email_service.logging_config import JsonFormatter, configure_logging
from email_service.providers.base import PermanentProviderError
from tests.fakes import MockSender
from tests.helpers import create_campaign, drain, import_list


def record(msg: str, *args: object, **extra: object) -> logging.LogRecord:
    rec = logging.LogRecord("email_service.test", logging.WARNING, __file__, 1, msg, args, None)
    for key, value in extra.items():
        setattr(rec, key, value)
    return rec


def test_json_formatter_basic_fields() -> None:
    out = json.loads(JsonFormatter().format(record("sent %d of %d", 3, 5)))
    assert out["message"] == "sent 3 of 5"
    assert out["level"] == "WARNING"
    assert out["logger"] == "email_service.test"
    assert out["ts"].endswith("+00:00")
    assert "args" not in out and "msg" not in out  # standard attributes are not leaked


def test_json_formatter_includes_extra_fields() -> None:
    out = json.loads(JsonFormatter().format(record("x", campaign_id="c1", delivery_id=7)))
    assert (out["campaign_id"], out["delivery_id"]) == ("c1", 7)


def test_json_formatter_includes_exception() -> None:
    try:
        raise ValueError("boom")
    except ValueError:
        rec = record("failed")
        rec.exc_info = sys.exc_info()
    out = json.loads(JsonFormatter().format(rec))
    assert "ValueError: boom" in out["exc_info"]


def test_json_formatter_handles_unicode_and_odd_values() -> None:
    out = json.loads(JsonFormatter().format(record("Grüße 🎉", when=object())))
    assert out["message"] == "Grüße 🎉"
    assert "object object" in out["when"]


@pytest.fixture
def restore_logging() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    alembic_level = logging.getLogger("alembic").level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)
    logging.getLogger("alembic").setLevel(alembic_level)


@pytest.mark.usefixtures("restore_logging")
def test_configure_json_mode_routes_uvicorn_through_root() -> None:
    uv = logging.getLogger("uvicorn.access")
    uv.addHandler(logging.NullHandler())
    uv.propagate = False
    configure_logging(Settings(_env_file=None, log_format="json"))
    assert isinstance(logging.getLogger().handlers[0].formatter, JsonFormatter)
    assert uv.handlers == [] and uv.propagate is True
    assert logging.getLogger("alembic").level == logging.WARNING


async def test_delivery_failure_log_carries_ids(
    client: httpx.AsyncClient,
    container: Container,
    sender: MockSender,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sender.script("a@example.com", PermanentProviderError("550 no such user", suppress=True))
    cid = (await create_campaign(client, await import_list(client, ["a@example.com"])))["id"]
    with caplog.at_level(logging.INFO, logger="email_service.worker.dispatcher"):
        await drain(container)
    failure = next(r for r in caplog.records if "failed permanently" in r.getMessage())
    out = json.loads(JsonFormatter().format(failure))
    assert out["campaign_id"] == cid
    assert isinstance(out["delivery_id"], int)
    assert out["worker_id"] == container.dispatcher.worker_id
    assert (out["attempt"], out["outcome"]) == (1, "permanent_error")
    finished = next(r for r in caplog.records if "finished" in r.getMessage())
    assert json.loads(JsonFormatter().format(finished))["campaign_status"] == (
        "COMPLETED_WITH_FAILURES"
    )
