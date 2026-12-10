# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project state

This is a bulk-email backend: it takes a CSV of addresses and a plain-text message, sends the message to every address, and reports progress and completion to a browser client. The requirements are in `DRAFT-PLAN-SPEC.md`. The design and the phased roadmap are in `PLAN.md`.

**All planned phases (0–6) are done** (see `PLAN.md` §7). New work gets its own plan, and each change updates this file, the README and its diagrams.

## Commands

Tooling is `uv` with Python 3.13 (`.python-version`). The package uses the src layout and is built with hatchling, so `uv sync` installs `email_service` in editable mode.

```bash
uv sync                                                          # install deps (incl. dev group)
uv run uvicorn email_service.main:create_app --factory --reload  # API + in-process worker
uv run pytest                                                    # all tests (~5s)
uv run pytest tests/integration/test_degradation.py::test_failed_probe_reopens_circuit  # one test
uv run pytest -k suppression                                     # by keyword
uv run ruff check . && uv run ruff format .                      # lint / format
uv run mypy                                                      # strict; targets src/email_service
scripts/run_failure_flow.sh   # live server (EMAIL_PROVIDER=simulated, fresh DB) + Postman CLI collection
uv run pytest --cov                                              # branch coverage, fail_under=85
TEST_DATABASE_URL=postgresql+asyncpg://u:p@localhost:5432/test uv run pytest   # suite on Postgres
uv run alembic revision --autogenerate -m "..."                  # after any change to db/models.py
uv run python -m email_service.worker                            # standalone worker (API: WORKER_ENABLED=false)
docker compose up --build -d                                     # Postgres + migrate + API + 2 workers + Mailpit
```

There is no module-level `app`. Always start the server with `create_app --factory`, so that importing the package has no side effects.

## Architecture

- **Wiring:** `container.py` builds the long-lived objects (`Database`, `EmailSender`, `CompletionNotifier`, `Dispatcher`, `DeliveryWorker`) and stores them on `app.state.container`. Routes get them through `api/deps.py` (`SessionDep`, `SettingsDep`, `ClockDep`, `NotifierDep`). `create_app(settings, clock=, sender=, webhook_transport=)` is how tests inject fakes. The lifespan hook runs `create_all`, starts the worker, and on shutdown stops the worker, then the notifier, then the sender, then the DB.
- **The DB is the queue.** Creating a campaign fans out one `deliveries` row per recipient with a single `INSERT … SELECT`. `Dispatcher.run_once()` runs these steps:
  1. Reap expired leases.
  2. Claim a batch with an atomic `UPDATE … WHERE id IN (SELECT … LIMIT n) RETURNING`, setting a lease (`lease_expires_at`, `locked_by`).
  3. Screen for suppression.
  4. Send under a semaphore, the rate limiter and the circuit breaker.
  5. Record each attempt and finalize the campaigns touched.

  Do not add in-memory queues that hold work the DB doesn't know about.
- **Every write to a claimed row is guarded on `status == SENDING AND locked_by == worker_id`** (`record_attempt`, `mark_suppressed`, `release_deliveries`). This keeps a worker whose lease was reaped from overwriting the row. Keep that guard on any new write.
- **Delivery states:** `PENDING → SENDING → DELIVERED | RETRYING | FAILED | SUPPRESSED | CANCELLED`. A campaign moves `QUEUED → PROCESSING → COMPLETED | COMPLETED_WITH_FAILURES | CANCELLED`. `finalize_campaign_if_done` uses a conditional UPDATE, so exactly one caller wins the transition and fires the completion hook. Counts are always computed with `GROUP BY` over `deliveries` and are never stored.
- **Error semantics:**
  - Providers raise `TransientProviderError` (retried with `worker/backoff.py`, `FAILED` after `RETRY_MAX_ATTEMPTS`) or `PermanentProviderError` (`FAILED` at once; `suppress=True` also adds the address to `suppressions`).
  - Unknown exceptions are treated as transient.
  - SMTP auth failures and sender-refused errors count as *transient*: they're provider-wide, and the circuit breaker should handle them, not every recipient's status.
- **Releasing vs failing:** `release_deliveries` returns a claimed row to the queue *without* using up an attempt. It is used for in-batch duplicate addresses, an open circuit, and shutdown. The lease reaper *does* count the lost attempt, so a message that crashes the worker eventually fails instead of looping forever.
- **Suppression runs at claim time, not at fan-out.** An address is suppressed if it's on the suppression list, or if it was `DELIVERED` within `SUPPRESSION_WINDOW_SECONDS` in any campaign. If the same address appears twice in one batch, the later row is deferred and checked again once the first send has a result.
- **Progress and notification:**
  - The SSE stream (`api/routes/events.py`) polls the DB each tick, so it works no matter which process runs the worker.
  - The completion webhook (`notifications/webhook.py`) runs in background tasks and is sent at most once, guarded by an atomic set of `completion_notified_at`.
  - The webhook retries on network errors, 5xx, 408 and 429, and is HMAC-signed when `WEBHOOK_SECRET` is set.
- **Idempotency:** both create endpoints hash the *validated, normalised* request into `campaigns.request_fingerprint` (`services/campaigns.request_fingerprint`, which includes the operation name). A reused key with a matching fingerprint replays (`200`). A mismatch raises `IdempotencyKeyConflict`, which becomes `409` with `campaign_id`. A NULL fingerprint (a legacy row) replays without comparison. `campaigns:send` reads the upload once (`read_upload_limited`) so the file's hash is part of the fingerprint, and it checks the key before importing. If you add a field that changes what gets sent, add it to the fingerprint.
- **Schema changes go through Alembic** (`src/email_service/migrations/`, which ships inside the package). Any change to `db/models.py` needs `alembic revision --autogenerate`. `tests/integration/test_migrations.py::test_migrations_match_the_models` fails if the models and migrations drift apart. Startup runs `db/migrate.migrate()` when `AUTO_MIGRATE=true`. Databases created before migrations existed (no `alembic_version`) get their missing nullable columns added and are stamped at baseline `0001`.
- **Process topology:** the default runs the worker inside the API process. In split mode, run `WORKER_ENABLED=false` for the API and N × `python -m email_service.worker`. Claims stay safe with several processes because of `SKIP LOCKED` *and* a status re-check in the claim's outer `UPDATE` (`tests/integration/test_concurrent_workers.py` fails if `SKIP LOCKED` is removed).
- **Auth and CORS:** `api/deps.require_api_key` guards the lists and campaigns routers (wired in `main.py`). The events router uses `require_events_access`, which accepts the Bearer key or a `token` query parameter (signed, purpose `events`, scoped to one campaign, expiring). `/health`, `/ready` and `/unsubscribe` are public. Tokens come from `security.sign_token`/`verify_token`, signed with `settings.signing_key`; the purpose is part of the signature, so tokens can't be used for another purpose.
- **Unsubscribe:** `Dispatcher._compose` adds `List-Unsubscribe` and `List-Unsubscribe-Post` plus a footer (`services/unsubscribe.py`) to every message. GET on `/unsubscribe/{token}` must never unsubscribe (mail scanners prefetch links); only POST does. Unsubscribed addresses go on the global suppression list.
- **SMTP serialisation:** `SmtpSender` flattens messages itself with `WIRE_POLICY` (998-char lines) and passes bytes to aiosmtplib. With the default 78-char policy, Python rewrites the long `List-Unsubscribe` URL as RFC 2047 encoded-words, which breaks one-click unsubscribe. `test_smtp_wire_format_keeps_the_link_intact` guards this.
- **Logging:** `LOG_FORMAT=json` uses `logging_config.JsonFormatter`. Pass correlation fields through `extra=` (`Dispatcher._ctx()` builds them for deliveries) so they become top-level JSON keys.
- **Postgres portability:** all SQL lives in `db/repositories.py`. The only dialect-specific code is `SKIP LOCKED` in the claim query and `ON CONFLICT DO NOTHING` in `add_suppression`. `UTCDateTime` stores naive UTC and returns aware UTC datetimes; always pass aware datetimes, and naive ones raise.
- **Config:** every setting comes from env vars or `.env` through `config.py` (pydantic-settings). `.env.example` lists them all. Blank values for optional secrets count as unset. Cross-field rules are checked at startup (for example, the lease must be longer than the provider timeout). Do not read `os.environ` anywhere else.

## Failure simulation

- **`EMAIL_PROVIDER=simulated`** (`providers/simulated.py`): a plus-tag in the recipient address picks the outcome: `+bounce`, `+reject`, `+flaky[N]`, `+down`, `+crash` or `+slow`. Config validation refuses it when `APP_ENV=prod`. If you add a scenario, update the tag regex, `tests/unit/test_simulated_provider.py`, `samples/failure-scenarios.csv`, the Postman collection's expected counts, and the README table.
- **`postman/failure-flows.postman_collection.json`** asserts exact counts against `samples/failure-scenarios.csv`, so the CSV and the collection must change together. It needs an empty database and fast retries (both set up by `scripts/run_failure_flow.sh`). Its circuit-breaker threshold is raised on purpose, because the breaker is covered by `tests/integration/test_degradation.py`.
- **`tests/integration/test_campaign_failure_flows.py`** overrides the `sender` fixture with a `SimulatedSender` and uses `settle()` to let every backoff play out.

## Testing conventions

- **Auth in tests:** the default `settings` fixture has no `API_KEYS`, so routes are open. `tests/integration/test_auth_and_cors.py` overrides `settings` to turn on keys, CORS and `SECRET_KEY`. Every message now ends with the unsubscribe footer, so compare bodies with `tests/helpers.campaign_text()`.
- **Databases in tests:** the `database_url` fixture is a temporary SQLite file, or, when `TEST_DATABASE_URL` is set, a Postgres database whose public schema is reset per test. Every test must pass on both. Coverage needs `concurrency = ["greenlet", "thread"]`, which is already in `pyproject.toml`, or lines after async DB calls show as missed.
- Fixtures in `tests/conftest.py`:
  - `settings`: a temporary SQLite file, `worker_enabled=False`, an effectively unlimited send rate, and `.env` ignored.
  - `clock`: a `FakeClock`.
  - `sender`: a `MockSender` (scripted per-address outcomes, or `fail_all` to simulate an outage).
  - `webhook`: a `FakeWebhook` (an `httpx.MockTransport`).
  - `app`, `container`, and `client`: an ASGI `httpx.AsyncClient` with the lifespan running.
- Shared helpers are in `tests/helpers.py`:
  - `import_list`, `create_campaign` and `get_campaign`.
  - `drain(container)`, which runs `dispatcher.run_once()` until nothing is due.
- Drive the worker deterministically with `run_once()` and `clock.advance(seconds)`. `FakeClock.sleep` advances time instead of waiting, and it never yields. Any loop that waits on the clock must make progress on every iteration (see the minimum sleep in `rate_limiter.py`).
- Settings are mutable in tests (`container.settings.x = …`). Objects built from settings at construction time are not rebuilt (the breaker, the rate limiter and the dispatcher's semaphore), so replace them directly when a test needs different values.
- To run the suite with a hard time limit, use `subprocess.run(..., timeout=)` from Python. `perl alarm`/`timeout` on `uv run` leaves the pytest child process running.
