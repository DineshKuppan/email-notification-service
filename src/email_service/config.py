"""Application settings.

Every tunable comes from environment variables (or a local ``.env`` file) through this module.
Nothing else in the codebase should read ``os.environ`` directly; take a ``Settings`` instance
via ``get_settings()`` / FastAPI ``Depends`` instead so tests can override it.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Annotated, Literal

from pydantic import AnyHttpUrl, EmailStr, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# Only for local development and tests, never for production (validation refuses it there).
DEV_SECRET_KEY = "dev-insecure-secret-key-do-not-use-in-prod"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- App -----------------------------------------------------------------
    app_env: Literal["dev", "test", "prod"] = "dev"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    # text: human-readable lines. json: one JSON object per line, for log shippers.
    log_format: Literal["text", "json"] = "text"
    api_prefix: str = "/api/v1"
    # Absolute base URL the service is reachable at; used to build unsubscribe links in emails.
    public_base_url: AnyHttpUrl = AnyHttpUrl("http://localhost:8000")

    # --- Security ------------------------------------------------------------
    # Comma-separated. Clients send `Authorization: Bearer <key>`. Several keys allow rotation.
    # Empty = no authentication (allowed outside APP_ENV=prod only).
    api_keys: Annotated[list[SecretStr], NoDecode] = Field(default_factory=list)
    # Comma-separated browser origins allowed to call the API (CORS), e.g. https://app.example.com
    cors_allowed_origins: Annotated[list[str], NoDecode] = Field(default_factory=list)
    # Signs SSE stream tokens and unsubscribe links. Must be stable: changing it invalidates
    # every unsubscribe link already sent. Required when APP_ENV=prod.
    secret_key: SecretStr | None = None
    # Lifetime of the token in the `events` link (EventSource cannot send an Authorization header).
    events_token_ttl_seconds: int = Field(default=300, ge=10)
    # Append an unsubscribe line to every message body.
    # (The List-Unsubscribe headers are always set.)
    unsubscribe_footer: bool = True

    # --- Database ------------------------------------------------------------
    # Swap to "postgresql+asyncpg://user:pass@host/db" once Postgres support lands (Phase 6).
    database_url: str = "sqlite+aiosqlite:///./data/email_service.db"
    # Apply Alembic migrations on startup. Turn off when a separate step runs
    # `python -m email_service.migrate` (e.g. several API/worker processes on one Postgres).
    auto_migrate: bool = True

    # --- Email provider ------------------------------------------------------
    email_provider: Literal["console", "smtp", "simulated"] = "console"
    email_from: EmailStr = "no-reply@example.com"
    default_subject: str = Field(default="Notification", min_length=1, max_length=255)

    smtp_host: str = "localhost"
    smtp_port: int = Field(default=1025, ge=1, le=65535)
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None
    smtp_use_tls: bool = False
    provider_timeout_seconds: float = Field(default=10.0, gt=0)
    # Only for EMAIL_PROVIDER=simulated: how long a "+slow" address takes to deliver.
    simulated_slow_seconds: float = Field(default=1.0, ge=0)

    # --- Input limits --------------------------------------------------------
    max_csv_bytes: int = Field(default=5 * 1024 * 1024, gt=0)
    max_recipients_per_list: int = Field(default=50_000, gt=0)
    max_body_chars: int = Field(default=10_000, gt=0)

    # --- Worker --------------------------------------------------------------
    worker_enabled: bool = True
    worker_concurrency: int = Field(default=10, ge=1)
    worker_batch_size: int = Field(default=50, ge=1)
    worker_poll_interval_seconds: float = Field(default=1.0, gt=0)
    send_rate_per_second: float = Field(default=20.0, gt=0)

    # --- Retry / exponential backoff ----------------------------------------
    # delay = min(base * 2**(attempt-1), max) * (1 ± jitter_ratio)
    retry_max_attempts: int = Field(default=5, ge=1)
    retry_base_delay_seconds: float = Field(default=2.0, gt=0)
    retry_max_delay_seconds: float = Field(default=300.0, gt=0)
    retry_jitter_ratio: float = Field(default=0.2, ge=0, le=1)

    # --- Suppression ---------------------------------------------------------
    # An address that already received a message within this window (from any campaign) is
    # marked SUPPRESSED instead of being sent to again. 0 disables the window.
    suppression_window_seconds: int = Field(default=86_400, ge=0)

    # --- Resilience ----------------------------------------------------------
    sending_lease_seconds: int = Field(default=60, ge=1)
    circuit_breaker_failure_threshold: int = Field(default=5, ge=1)
    circuit_breaker_reset_seconds: float = Field(default=30.0, gt=0)
    shutdown_grace_seconds: float = Field(default=20.0, ge=0)

    # --- Notifications -------------------------------------------------------
    webhook_timeout_seconds: float = Field(default=5.0, gt=0)
    webhook_max_attempts: int = Field(default=5, ge=1)
    webhook_retry_base_delay_seconds: float = Field(default=1.0, gt=0)
    webhook_retry_max_delay_seconds: float = Field(default=30.0, gt=0)
    # When set, webhook bodies are signed: X-Signature-SHA256 = hex(HMAC-SHA256(secret, body)).
    webhook_secret: SecretStr | None = None
    sse_interval_seconds: float = Field(default=1.0, gt=0)

    @field_validator("api_keys", "cors_allowed_origins", mode="before")
    @classmethod
    def _split_csv(cls, value: object) -> object:
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        return value

    @field_validator("cors_allowed_origins")
    @classmethod
    def _check_origins(cls, value: list[str]) -> list[str]:
        for origin in value:
            if origin != "*" and not origin.startswith(("http://", "https://")):
                raise ValueError(f"CORS origin must start with http:// or https://: {origin!r}")
        return [o.rstrip("/") for o in value]

    @field_validator(
        "smtp_username", "smtp_password", "webhook_secret", "secret_key", mode="before"
    )
    @classmethod
    def _blank_is_unset(cls, value: object) -> object:
        # `SMTP_PASSWORD=` in a .env file means "not set", not "empty password".
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def _check_consistency(self) -> Settings:
        if self.retry_max_delay_seconds < self.retry_base_delay_seconds:
            raise ValueError("RETRY_MAX_DELAY_SECONDS must be >= RETRY_BASE_DELAY_SECONDS")
        if self.email_provider == "simulated" and self.app_env == "prod":
            raise ValueError("EMAIL_PROVIDER=simulated is not allowed when APP_ENV=prod")
        if self.app_env == "prod":
            if not self.api_keys:
                raise ValueError("API_KEYS must be set when APP_ENV=prod")
            if self.secret_key is None:
                raise ValueError("SECRET_KEY must be set when APP_ENV=prod")
            if "*" in self.cors_allowed_origins:
                raise ValueError("CORS_ALLOWED_ORIGINS=* is not allowed when APP_ENV=prod")
        if self.secret_key is not None and len(self.secret_key.get_secret_value()) < 32:
            raise ValueError("SECRET_KEY must be at least 32 characters")
        if self.sending_lease_seconds <= self.provider_timeout_seconds:
            # Otherwise a slow-but-successful send could be reclaimed and sent twice.
            raise ValueError("SENDING_LEASE_SECONDS must be > PROVIDER_TIMEOUT_SECONDS")
        return self

    @property
    def auth_enabled(self) -> bool:
        return bool(self.api_keys)

    @property
    def signing_key(self) -> bytes:
        secret = self.secret_key.get_secret_value() if self.secret_key else DEV_SECRET_KEY
        return secret.encode()

    @property
    def suppression_enabled(self) -> bool:
        return self.suppression_window_seconds > 0

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")


@lru_cache
def get_settings() -> Settings:
    return Settings()
