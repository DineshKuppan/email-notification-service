from __future__ import annotations

import pytest
from pydantic import ValidationError

from email_service.config import Settings
from email_service.providers import build_sender
from email_service.providers.base import (
    OutgoingEmail,
    PermanentProviderError,
    TransientProviderError,
)
from email_service.providers.simulated import SimulatedCrash, SimulatedSender
from tests.fakes import FakeClock


def email(to: str) -> OutgoingEmail:
    return OutgoingEmail(to=to, sender="no-reply@example.com", subject="S", body="B")


@pytest.fixture
def sim() -> SimulatedSender:
    return SimulatedSender(clock=FakeClock())


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("ada@example.com", (None, 0)),
        ("ada+news@example.com", (None, 0)),
        ("ada+bounce@example.com", ("bounce", 0)),
        ("ADA+BOUNCE@example.com", ("bounce", 0)),
        ("ada+news+reject@example.com", ("reject", 0)),
        ("ada+flaky@example.com", ("flaky", 1)),
        ("ada+flaky3@example.com", ("flaky", 3)),
        ("ada+down@example.com", ("down", 0)),
        ("ada+crash@example.com", ("crash", 0)),
        ("ada+slow@example.com", ("slow", 0)),
        ("ada+bouncer@example.com", (None, 0)),  # whole tag only
        ("bounce@example.com", (None, 0)),  # must be a plus-tag
        ("ada@bounce.example.com", (None, 0)),  # domain is ignored
    ],
)
def test_scenario_parsing(address: str, expected: tuple[str | None, int]) -> None:
    assert SimulatedSender.scenario(address) == expected


async def test_plain_address_is_delivered(sim: SimulatedSender) -> None:
    result = await sim.send(email("ada@example.com"))
    assert result.provider_message_id and result.provider_message_id.startswith("simulated-")


async def test_bounce_is_permanent_and_suppresses(sim: SimulatedSender) -> None:
    with pytest.raises(PermanentProviderError, match="550") as exc_info:
        await sim.send(email("ada+bounce@example.com"))
    assert exc_info.value.suppress is True


async def test_reject_is_permanent_without_suppression(sim: SimulatedSender) -> None:
    with pytest.raises(PermanentProviderError, match="554") as exc_info:
        await sim.send(email("ada+reject@example.com"))
    assert exc_info.value.suppress is False


async def test_flaky_fails_n_times_then_succeeds(sim: SimulatedSender) -> None:
    for _ in range(2):
        with pytest.raises(TransientProviderError):
            await sim.send(email("ada+flaky2@example.com"))
    await sim.send(email("ada+flaky2@example.com"))
    assert sim.attempts["ada+flaky2@example.com"] == 3


async def test_flaky_counts_per_address(sim: SimulatedSender) -> None:
    with pytest.raises(TransientProviderError):
        await sim.send(email("a+flaky@example.com"))
    with pytest.raises(TransientProviderError):
        await sim.send(email("b+flaky@example.com"))
    await sim.send(email("a+flaky@example.com"))


async def test_down_always_fails_transiently(sim: SimulatedSender) -> None:
    for _ in range(10):
        with pytest.raises(TransientProviderError, match="421"):
            await sim.send(email("ada+down@example.com"))


async def test_crash_raises_unexpected_error(sim: SimulatedSender) -> None:
    with pytest.raises(SimulatedCrash):
        await sim.send(email("ada+crash@example.com"))


async def test_slow_waits_on_the_clock() -> None:
    clock = FakeClock()
    sim = SimulatedSender(clock=clock, slow_seconds=2.5)
    await sim.send(email("ada+slow@example.com"))
    assert clock.sleeps == [2.5]


def test_factory_builds_simulated_sender() -> None:
    sender = build_sender(Settings(_env_file=None, email_provider="simulated"), FakeClock())
    assert isinstance(sender, SimulatedSender)


def test_simulated_provider_refused_in_prod() -> None:
    with pytest.raises(ValidationError, match="not allowed when APP_ENV=prod"):
        Settings(_env_file=None, email_provider="simulated", app_env="prod")
