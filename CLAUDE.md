# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project state

This is a bulk-email backend: it takes a CSV of addresses and a plain-text message, sends the message to every address, and reports progress and completion to a browser client. The requirements are in `DRAFT-PLAN-SPEC.md`. The design and the phased roadmap are in `PLAN.md`.

**Phase 0 (scaffolding) is done.** The `src/email_service` package has `config.py`, the app factory in `main.py`, and `GET /health`. Everything else under "Architecture" below is still the target design. Work goes phase by phase, following `PLAN.md` §7. Do not start a phase until the previous one is reviewed. When a phase lands, update this file, the Status line at the top of PLAN.md, and add ✅ to that phase's heading in §7.

## Commands

Tooling is `uv` with Python 3.13 (`.python-version`). The package uses the src layout and is built with hatchling, so `uv sync` installs `email_service` in editable mode.

```bash
uv sync                                                    # install deps (incl. dev group)
uv run uvicorn email_service.main:create_app --factory --reload             # run API (+ in-process worker)
uv run pytest                                              # all tests
uv run pytest tests/unit/test_config.py::test_get_settings_is_cached   # single test
uv run pytest -k config                                    # by keyword
uv run ruff check . && uv run ruff format .                # lint / format
uv run mypy                                                 # strict; targets src/email_service
```

## Architecture (target; see PLAN.md for detail)

- **The DB is the queue.** Creating a campaign writes one `deliveries` row for each recipient. An async worker (`worker/dispatcher.py`, started from the FastAPI lifespan hook when `WORKER_ENABLED=true`) claims batches with an atomic `UPDATE … RETURNING` and a lease (`lease_expires_at`). A reaper returns expired leases. Do not add in-memory queues that hold work the DB doesn't know about.
- **Delivery states:** `PENDING → SENDING → DELIVERED | RETRYING | FAILED | SUPPRESSED`. A campaign finishes (`COMPLETED` / `COMPLETED_WITH_FAILURES`) once no delivery is left in `PENDING`/`SENDING`/`RETRYING`. "Delivered" means the provider accepted the message.
- **Retries:** providers raise `TransientError` (retried with exponential backoff and jitter, see `worker/backoff.py`) or `PermanentError` (fails at once and adds the address to `suppressions`). Every attempt is written to `delivery_attempts`.
- **Suppression:** an address is skipped if it is on the suppression list, or if it received a message within `SUPPRESSION_WINDOW_SECONDS` (from any campaign). The check runs at claim time, not at fan-out.
- **Degradation:** a circuit breaker around the sender stops claiming while the provider is down, so rows wait and do not use up their attempts. A token bucket limits the send rate. Shutdown stops claiming and releases leases. The API (import and campaign creation) never depends on the provider being up.
- **Progress and completion:** `GET /api/v1/campaigns/{id}` and an SSE stream (`/events`) read their counts from the DB, so they work with several processes. Completion sends a final SSE `completed` event, plus an optional `callback_url` webhook sent once (guarded by `completion_notified_at`).
- **Portability to Postgres:** all SQL lives in `db/repositories.py`. The claim query is the only dialect-specific code (`SKIP LOCKED` on Postgres). Switching databases should only need `DATABASE_URL` and migrations.
- **Config:** every tunable comes from env vars or `.env` through `config.py` (pydantic-settings, cached `get_settings()`). `.env.example` lists them all. `create_app(settings)` stores the settings in `app.state.settings` and overrides the `get_settings` dependency, so routes should take `Settings = Depends(get_settings)`. Do not read `os.environ` anywhere else.

## Testing conventions

- Tests never send real email or make real HTTP calls. Use the `MockSender` fixture and an `httpx.MockTransport` for webhooks.
- Time goes through an injectable `Clock`. Tests of backoff, suppression, leases and the circuit breaker advance a fake clock and never call `sleep`.
- `tests/conftest.py` provides `settings` (temp SQLite DB, `worker_enabled=False`, `.env` ignored), `app`, and `client` (an `httpx.AsyncClient` over ASGI with the lifespan running). Build settings in tests with `Settings(_env_file=None, ...)`. `asyncio_mode=auto`, so async tests need no marker.
- Integration tests use a temporary SQLite file per test and an `httpx.AsyncClient` against the app. The worker is driven step by step (`dispatcher.run_once()`) rather than left running in the background.
