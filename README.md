# Email Notification Service

A small bulk-email backend. A browser client uploads a CSV of email addresses and a plain-text message. The service
sends the message to every address, tracks progress for each recipient (delivered, retrying, failed, suppressed),
and notifies the client when the campaign is done.

The requirements are in [`DRAFT-PLAN-SPEC.md`](DRAFT-PLAN-SPEC.md). The design and phased roadmap are in [`PLAN.md`](PLAN.md).

**Status:** Phase 0 (scaffolding, configuration and a health check) is done.

## Quick start

```bash
uv sync                                          # install runtime + dev dependencies
cp .env.example .env                             # optional: adjust settings
uv run uvicorn email_service.main:create_app --factory --reload   # http://127.0.0.1:8000/health, docs at /docs
```

## Development

```bash
uv run pytest                     # all tests
uv run pytest tests/unit -q       # unit tests only
uv run ruff check . && uv run ruff format --check .
uv run mypy
```

## Configuration

All settings are environment variables (or `.env`) loaded by `src/email_service/config.py`. `.env.example` lists every variable with its default.
The main groups are the database URL, the email provider (`console` or `smtp`), retry backoff, the suppression window, worker throughput and resilience.
