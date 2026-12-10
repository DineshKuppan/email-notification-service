from __future__ import annotations

import pytest
from pydantic import ValidationError

from email_service.config import Settings, get_settings


def test_defaults_without_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("DATABASE_URL", "SUPPRESSION_WINDOW_SECONDS", "RETRY_MAX_ATTEMPTS"):
        monkeypatch.delenv(var, raising=False)
    s = Settings(_env_file=None)
    assert s.database_url.startswith("sqlite+aiosqlite://")
    assert s.email_provider == "console"
    assert s.retry_max_attempts == 5
    assert s.suppression_window_seconds == 86_400
    assert s.suppression_enabled is True
    assert s.is_sqlite is True


def test_env_vars_override_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RETRY_MAX_ATTEMPTS", "7")
    monkeypatch.setenv("RETRY_BASE_DELAY_SECONDS", "0.5")
    monkeypatch.setenv("SUPPRESSION_WINDOW_SECONDS", "0")
    monkeypatch.setenv("EMAIL_PROVIDER", "smtp")
    monkeypatch.setenv("SMTP_PASSWORD", "s3cret")
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@db/ens")
    s = Settings(_env_file=None)
    assert s.retry_max_attempts == 7
    assert s.retry_base_delay_seconds == 0.5
    assert s.suppression_enabled is False
    assert s.email_provider == "smtp"
    assert s.smtp_password is not None
    assert s.smtp_password.get_secret_value() == "s3cret"
    assert "s3cret" not in repr(s)
    assert s.is_sqlite is False


def test_env_file_is_read(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WORKER_CONCURRENCY", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("WORKER_CONCURRENCY=3\n")
    assert Settings(_env_file=env_file).worker_concurrency == 3


@pytest.mark.parametrize(
    ("var", "value"),
    [
        ("EMAIL_PROVIDER", "carrier-pigeon"),
        ("RETRY_MAX_ATTEMPTS", "0"),
        ("RETRY_JITTER_RATIO", "1.5"),
        ("SUPPRESSION_WINDOW_SECONDS", "-1"),
        ("SMTP_PORT", "70000"),
        ("EMAIL_FROM", "not-an-email"),
    ],
)
def test_invalid_values_rejected(monkeypatch: pytest.MonkeyPatch, var: str, value: str) -> None:
    monkeypatch.setenv(var, value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_max_delay_must_not_be_below_base(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RETRY_BASE_DELAY_SECONDS", "10")
    monkeypatch.setenv("RETRY_MAX_DELAY_SECONDS", "5")
    with pytest.raises(ValidationError, match="RETRY_MAX_DELAY_SECONDS"):
        Settings(_env_file=None)


def test_get_settings_is_cached() -> None:
    assert get_settings() is get_settings()


def test_blank_optional_secrets_are_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SMTP_USERNAME", "")
    monkeypatch.setenv("SMTP_PASSWORD", " ")
    monkeypatch.setenv("WEBHOOK_SECRET", "")
    s = Settings(_env_file=None)
    assert (s.smtp_username, s.smtp_password, s.webhook_secret) == (None, None, None)


def test_env_example_loads() -> None:
    from pathlib import Path

    example = Path(__file__).resolve().parents[2] / ".env.example"
    s = Settings(_env_file=example)
    assert s.smtp_password is None
    assert s.webhook_secret is None
