"""Application settings.

Every tunable comes from environment variables (or a local ``.env`` file) through this module.
Nothing else in the codebase should read ``os.environ`` directly; take a ``Settings`` instance
via ``get_settings()`` / FastAPI ``Depends`` instead so tests can override it.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import EmailStr, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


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

    @field_validator("smtp_username", "smtp_password", "webhook_secret", mode="before")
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
        if self.sending_lease_seconds <= self.provider_timeout_seconds:
            # Otherwise a slow-but-successful send could be reclaimed and sent twice.
            raise ValueError("SENDING_LEASE_SECONDS must be > PROVIDER_TIMEOUT_SECONDS")
        return self

    @property
    def suppression_enabled(self) -> bool:
        return self.suppression_window_seconds > 0

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")


@lru_cache
def get_settings() -> Settings:
    return Settings()
