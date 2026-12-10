from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from email_service.config import DEV_SECRET_KEY, Settings
from email_service.security import TokenError, sign_token, verify_token

KEY = b"k" * 32
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def test_round_trip() -> None:
    token = sign_token(KEY, "events", {"c": "abc"}, expires_at=NOW + timedelta(minutes=5))
    assert verify_token(KEY, "events", token, now=NOW) == {"c": "abc"}


def test_token_without_expiry_never_expires() -> None:
    token = sign_token(KEY, "unsubscribe", {"e": "a@example.com"})
    assert verify_token(KEY, "unsubscribe", token, now=NOW + timedelta(days=3650))


def test_token_is_url_safe() -> None:
    token = sign_token(KEY, "unsubscribe", {"e": "ünïcødé+tag@example.com", "c": "x" * 50})
    assert set(token) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.")


@pytest.mark.parametrize(
    ("make", "match"),
    [
        (lambda t: t[:-2] + ("AA" if t[-2:] != "AA" else "BB"), "bad signature"),
        (lambda t: "x" + t, "bad signature"),
        (lambda t: t.replace(".", ""), "malformed"),
        (lambda t: "", "malformed"),
        (lambda t: ".", "malformed"),
    ],
    ids=["tampered-signature", "tampered-body", "no-separator", "empty", "only-dot"],
)
def test_tampered_tokens_are_rejected(make, match: str) -> None:  # type: ignore[no-untyped-def]
    token = sign_token(KEY, "events", {"c": "abc"})
    with pytest.raises(TokenError, match=match):
        verify_token(KEY, "events", make(token), now=NOW)


def test_other_key_is_rejected() -> None:
    token = sign_token(KEY, "events", {"c": "abc"})
    with pytest.raises(TokenError, match="bad signature"):
        verify_token(b"z" * 32, "events", token, now=NOW)


def test_purpose_is_enforced() -> None:
    token = sign_token(KEY, "unsubscribe", {"c": "abc"})
    with pytest.raises(TokenError, match="another purpose"):
        verify_token(KEY, "events", token, now=NOW)


def test_expiry_is_enforced() -> None:
    token = sign_token(KEY, "events", {"c": "abc"}, expires_at=NOW + timedelta(seconds=60))
    verify_token(KEY, "events", token, now=NOW + timedelta(seconds=59))
    with pytest.raises(TokenError, match="expired"):
        verify_token(KEY, "events", token, now=NOW + timedelta(seconds=60))


# --- Security settings ------------------------------------------------------------------------


def prod(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "app_env": "prod",
        "api_keys": "live-key",
        "secret_key": "s" * 32,
    }
    return Settings(_env_file=None, **(base | overrides))  # type: ignore[arg-type]


def test_prod_settings_ok() -> None:
    s = prod(cors_allowed_origins="https://app.example.com")
    assert s.auth_enabled
    assert s.signing_key == b"s" * 32


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"api_keys": ""}, "API_KEYS must be set"),
        ({"secret_key": None}, "SECRET_KEY must be set"),
        ({"cors_allowed_origins": "*"}, r"CORS_ALLOWED_ORIGINS=\* is not allowed"),
        ({"secret_key": "short"}, "at least 32 characters"),
        ({"cors_allowed_origins": "app.example.com"}, "must start with http"),
    ],
)
def test_prod_security_requirements(overrides: dict[str, object], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        prod(**overrides)


def test_dev_defaults_are_open_with_dev_signing_key() -> None:
    s = Settings(_env_file=None)
    assert not s.auth_enabled
    assert s.cors_allowed_origins == []
    assert s.signing_key == DEV_SECRET_KEY.encode()


def test_lists_parse_from_comma_separated_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_KEYS", " k1 ,k2,, ")
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "https://a.example.com/, http://localhost:5173")
    s = Settings(_env_file=None)
    assert [k.get_secret_value() for k in s.api_keys] == ["k1", "k2"]
    assert s.cors_allowed_origins == ["https://a.example.com", "http://localhost:5173"]
    assert "k1" not in repr(s)


def test_blank_secret_key_is_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_KEY", " ")  # e.g. `SECRET_KEY=` left blank in .env
    assert Settings(_env_file=None).secret_key is None
