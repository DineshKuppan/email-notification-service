# Email Notification Service: Implementation Plan

Source requirements: `DRAFT-PLAN-SPEC.md`. This is a small bulk-email product. A browser web app uploads a CSV of
addresses and a plain-text message. The service sends the message to every address, reports progress, and tells
the client when the job is done.

Status: **All phases (0–6) done.** Each phase ends with passing tests and is reviewed before the next one starts.

---

## 1. Scope and assumptions

| Topic | Decision |
|---|---|
| Stack | Python 3.13, FastAPI, Uvicorn, SQLAlchemy 2.0 (async), Pydantic v2 + pydantic-settings, managed by `uv` |
| Storage | SQLite (`aiosqlite`) now. The only DB-specific code sits behind `DATABASE_URL` and the repository layer, so Postgres (`asyncpg`) is a config change plus migrations later |
| Email transport | `EmailSender` protocol with a `console` (log only, the default for dev) and an `smtp` (`aiosmtplib`) implementation. Tests use a mock sender |
| Work execution | A durable **DB-backed queue**: one `deliveries` row per recipient per campaign. An async worker claims rows in batches. Nothing is held only in memory, so a restart loses no work |
| Progress | Polling `GET /campaigns/{id}` plus a Server-Sent Events stream (`EventSource` works natively in the browser) |
| Completion notice | A final `completed` SSE event, plus an optional `callback_url` webhook POST (retried with backoff) |
| "Delivered" | Means the provider accepted the message (SMTP 250). Real inbox delivery and bounces need provider webhooks, which are out of scope and listed as a future enhancement |
| Suppression window (**assumption: please confirm**) | An address that already received a message within `SUPPRESSION_WINDOW_SECONDS`, from any campaign, is marked `SUPPRESSED` and is not sent to again. Addresses on the suppression list (permanent failures) are always suppressed. `0` turns the window off |
| Auth | None in v1 (local and interview scope). Hooks for an API key are left in `api/deps.py` |

## 2. Domain model and state machines

### Tables

- **recipient_lists**: `id (uuid)`, `name`, `source_filename`, `total_rows`, `valid_count`, `invalid_count`, `duplicate_count`, `created_at`
- **recipients**: `id`, `list_id → recipient_lists`, `email` (normalized to lower case), `name` (optional CSV column), `extra (JSON)`, `UNIQUE(list_id, email)`
- **campaigns**: `id (uuid)`, `list_id`, `subject`, `body (text)`, `status`, `callback_url`, `idempotency_key UNIQUE NULL`, `request_fingerprint` (reused key + different request → 409), counters (`total`, `delivered`, `failed`, `suppressed`, `retrying`, `pending`), `created_at`, `started_at`, `completed_at`, `completion_notified_at`
- **deliveries** (the work queue): `id`, `campaign_id`, `recipient_id`, `email`, `status`, `attempts`, `next_attempt_at`, `lease_expires_at`, `last_error`, `provider_message_id`, `sent_at`, `updated_at`, `UNIQUE(campaign_id, recipient_id)`, `INDEX(status, next_attempt_at)`
- **delivery_attempts** (audit history): `id`, `delivery_id`, `attempt_no`, `outcome`, `error`, `duration_ms`, `created_at`
- **suppressions**: `email (PK)`, `reason` (`PERMANENT_FAILURE`, `MANUAL`), `created_at`

### Delivery status

```
PENDING ──claim──▶ SENDING ──ok──────────────▶ DELIVERED
   │                  │
   │                  ├─transient error, attempts < max ─▶ RETRYING ──(next_attempt_at reached)──▶ SENDING
   │                  ├─transient error, attempts = max ─▶ FAILED
   │                  └─permanent error (5xx, invalid) ──▶ FAILED (+ add to suppressions)
   └─on suppression list / inside window ─────────────▶ SUPPRESSED
SENDING with an expired lease (worker crashed) ─▶ returned to RETRYING by the reaper
```

### Campaign status

`QUEUED → PROCESSING → COMPLETED | COMPLETED_WITH_FAILURES | CANCELLED`.
A campaign is done when no delivery is left in `PENDING`, `SENDING` or `RETRYING`.

## 3. API (v1, prefix `/api/v1`)

| Method & path | Purpose |
|---|---|
| `POST /lists` (multipart: `file`, `name?`) | Import a CSV and store the recipients. Returns `201` with counts and a sample of rejected rows (`row`, `value`, `reason`) |
| `GET /lists/{id}` / `GET /lists/{id}/recipients?limit&cursor` | List metadata / paged recipients |
| `POST /campaigns` (JSON: `list_id`, `subject?`, `body`, `callback_url?`; header `Idempotency-Key?`) | Create a campaign and fan out the delivery rows. Returns `202` with `id` and links to the status and events URLs |
| `POST /campaigns:send` (multipart: `file`, `body`, `subject?`, `callback_url?`) | One-shot convenience for the web app: import and send in one call |
| `GET /campaigns/{id}` | Progress: status, per-status counts, `percent_complete`, timestamps |
| `GET /campaigns/{id}/deliveries?status=FAILED&limit&cursor` | Per-recipient detail (attempts, last error) |
| `GET /campaigns/{id}/events` | SSE stream: `progress` events every N seconds or on change, then a final `completed` event, then close |
| `POST /campaigns/{id}/cancel` | Marks remaining `PENDING`/`RETRYING` rows as cancelled |
| `GET /health` (liveness), `GET /ready` (DB reachable, worker alive, circuit state, so it can report `degraded`) | Ops |

CSV rules: UTF-8 (BOM tolerated). An `email` header column is found case-insensitively; with no header, the first
column is used. Addresses are validated with `email-validator` (syntax only, no DNS lookup by default). Duplicates
within the file are removed. The upload is limited by `MAX_CSV_BYTES` and `MAX_RECIPIENTS_PER_LIST`. The file is
streamed and inserted in batches. Bad rows are reported but do not fail the import. A file with no valid rows returns `422`.

The SSE stream reads progress from the DB, not from an in-memory bus, so it still works with several processes and on Postgres.

## 4. Configuration (`config.py`, pydantic-settings, read from env / `.env`)

| Variable | Default | Purpose |
|---|---|---|
| `APP_ENV` | `dev` | `dev` / `test` / `prod` |
| `LOG_LEVEL` | `INFO` | |
| `DATABASE_URL` | `sqlite+aiosqlite:///./data/email_service.db` | Change to `postgresql+asyncpg://…` later |
| `EMAIL_PROVIDER` | `console` | `console` / `smtp` |
| `EMAIL_FROM`, `DEFAULT_SUBJECT` | — | |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_USE_TLS`, `PROVIDER_TIMEOUT_SECONDS` | — | SMTP transport |
| `MAX_CSV_BYTES`, `MAX_RECIPIENTS_PER_LIST`, `MAX_BODY_CHARS` | 5 MiB, 50 000, 10 000 | Input limits |
| `WORKER_ENABLED` | `true` | Run the worker inside the API process (set to `false` to run it as its own process) |
| `WORKER_CONCURRENCY`, `WORKER_BATCH_SIZE`, `WORKER_POLL_INTERVAL_SECONDS` | 10, 50, 1.0 | Throughput |
| `SEND_RATE_PER_SECOND` | 20 | Token-bucket limit toward the provider |
| `RETRY_MAX_ATTEMPTS` | 5 | |
| `RETRY_BASE_DELAY_SECONDS`, `RETRY_MAX_DELAY_SECONDS`, `RETRY_JITTER_RATIO` | 2, 300, 0.2 | `delay = min(base * 2**(attempt-1), max) * (1 ± jitter)` |
| `SUPPRESSION_WINDOW_SECONDS` | 86 400 | `0` turns it off |
| `SENDING_LEASE_SECONDS` | 60 | Reclaims rows a crashed worker was holding |
| `CIRCUIT_BREAKER_FAILURE_THRESHOLD`, `CIRCUIT_BREAKER_RESET_SECONDS` | 5, 30 | |
| `WEBHOOK_TIMEOUT_SECONDS`, `WEBHOOK_MAX_ATTEMPTS` | 5, 5 | |
| `SSE_INTERVAL_SECONDS` | 1.0 | |
| `SHUTDOWN_GRACE_SECONDS` | 20 | |

Settings are reached through a cached `get_settings()` and injected with FastAPI `Depends`, so tests can override them.

## 5. Graceful degradation

1. **Transient and permanent errors are kept apart.** Timeouts, connection errors and SMTP 4xx are retried with backoff. SMTP 5xx and invalid recipients fail at once and go on the suppression list.
2. **A circuit breaker sits around the sender.** After N failures in a row it opens, and the worker stops claiming work. Rows stay `PENDING`/`RETRYING` and do not burn their attempts. A half-open probe resumes sending. `/ready` reports `degraded`.
3. **Rate limiting.** A token bucket keeps the worker from flooding the provider.
4. **Crash safety.** Claimed rows carry a lease, and a reaper returns expired leases to `RETRYING`. Claiming is an atomic `UPDATE … RETURNING` on SQLite and `FOR UPDATE SKIP LOCKED` on Postgres.
5. **Graceful shutdown.** The lifespan hook stops claiming, waits up to `SHUTDOWN_GRACE_SECONDS` for in-flight sends, and releases leases it holds.
6. **The API does not depend on the provider.** Imports and campaign creation succeed while the provider is down. The work waits in the queue.
7. **SQLite settings.** WAL mode, `busy_timeout`, short write transactions, and batched inserts on import.
8. **Webhook failures never affect the campaign result.** The webhook is retried separately, and `completion_notified_at` makes sure it is sent once.

## 6. Project layout

```
src/email_service/
  main.py                  # app factory, lifespan (start/stop worker), router wiring
  config.py                # Settings (pydantic-settings), get_settings()
  logging.py
  api/
    deps.py                # DB session, settings, sender dependencies
    schemas.py             # Pydantic request/response models
    routes/{lists,campaigns,events,health}.py
  db/
    base.py session.py     # engine/session factory, SQLite pragmas
    models.py              # SQLAlchemy ORM models + enums
    repositories.py        # every query; the claim/lease SQL lives here (the only dialect-specific code)
  services/
    csv_importer.py        # streaming parse + validate + dedupe
    campaign_service.py    # create campaign, fan out deliveries, progress/finalize
    suppression.py         # list + window checks
  worker/
    dispatcher.py          # poll → claim → send → record loop, concurrency, shutdown
    backoff.py             # pure function: compute next_attempt_at
    circuit_breaker.py
    rate_limiter.py
    reaper.py              # expired lease recovery
  providers/
    base.py                # EmailSender protocol, SendResult, TransientError/PermanentError
    console.py smtp.py
  notifications/
    webhook.py             # completion callback with retry
tests/
  conftest.py              # tmp SQLite DB, settings override, MockSender, httpx AsyncClient, frozen clock
  fixtures/*.csv
  unit/                    # backoff, circuit breaker, csv parsing, suppression, state transitions
  integration/             # API + worker end-to-end against SQLite with a mock sender
```

Time comes from an injectable `Clock`, so tests of backoff, suppression and leases never sleep.

## 7. Phases

Each phase is one reviewable change. The suite (`uv run pytest`) and `uv run ruff check` must pass before moving on.

### Phase 0: Scaffolding ✅
- Move to a `src/email_service` package layout and delete the placeholder `main.py`.
- Add dependencies: `fastapi`, `uvicorn[standard]`, `sqlalchemy[asyncio]`, `aiosqlite`, `pydantic-settings`, `email-validator`, `python-multipart`, `aiosmtplib`, `httpx`.
- Add dev dependencies: `pytest`, `pytest-asyncio`, `pytest-cov`, `ruff`, `mypy`.
- Add `config.py` with every variable in §4, plus `.env.example`. Add `data/` and `.env` to `.gitignore`.
- Add the app factory and `/health`, and fill in the README.
- **Tests:** settings load from env and overrides; `/health` returns 200.

### Phase 1: Persistence and CSV import ✅
- Add the ORM models, session factory with SQLite pragmas, and `create_all` on startup (Alembic comes in Phase 6).
- Add the CSV importer (streaming, validation, dedupe, limits) and `POST /lists`, `GET /lists/{id}`, `GET /lists/{id}/recipients`.
- **Tests:** valid, invalid, duplicate, no-header, BOM, oversize and empty CSVs; the right rows are stored; counts in the response.

### Phase 2: Campaigns and basic sending ✅
- Add `POST /campaigns` (with an `Idempotency-Key`), delivery fan-out, and `POST /campaigns:send`.
- Add the `EmailSender` protocol with the console and SMTP senders.
- Add the worker: claim batch → send → mark `DELIVERED`/`FAILED`, started and stopped from the lifespan hook, with a semaphore for concurrency.
- Finalize the campaign once nothing is left to do.
- **Tests:** a mock sender receives every address once; a repeated idempotency key returns the same campaign; the campaign reaches `COMPLETED`.

### Phase 3: Retries, backoff and suppression ✅
- Classify errors as transient or permanent. Add `backoff.py`, the `RETRYING` state, the `delivery_attempts` audit rows, and the max-attempts limit.
- Add the suppression list and the time-window check (applied at claim time, so it also covers campaigns created earlier).
- **Tests:** backoff values and cap (table-driven, with the clock injected); transient errors then success leave `DELIVERED` with `attempts = 3`; a permanent error gives `FAILED` and adds a suppression row; the window marks the second campaign's rows `SUPPRESSED`; window `0` disables it.

### Phase 4: Progress tracking and completion notice ✅
- Add the progress endpoint with counts and percent, `GET /campaigns/{id}/deliveries` with filters, and the SSE endpoint.
- Add the completion webhook with retry and the sent-once guard, and the cancel endpoint.
- **Tests:** counts are correct mid-run; the SSE stream sends `progress` events and then `completed`; the webhook is called once (mocked `httpx` transport); a webhook failure leaves the campaign `COMPLETED`.

### Phase 5: Graceful degradation ✅
- Add the circuit breaker, rate limiter, lease reaper, graceful shutdown, and `/ready` with a degraded state.
- **Tests:** after the provider fails N times the circuit opens, attempts are not used up, and sending resumes after the reset; an expired lease is reclaimed; shutdown releases in-flight leases; the rate limiter allows no more than the configured rate (fake clock).

### Phase 6: Hardening and Postgres readiness ✅
- Add Alembic migrations and the `FOR UPDATE SKIP LOCKED` claim path chosen by dialect.
- Make the worker runnable on its own (`python -m email_service.worker`).
- Add a Dockerfile and docker-compose (app + Postgres + MailHog for local SMTP).
- Add structured logs with `campaign_id` and `delivery_id`. Raise coverage to ≥ 85 %.
- Optional: run the integration tests against Postgres in CI.
- **As built:**
  - Mailpit replaced MailHog, which is unmaintained.
  - The claim also re-checks status in its outer `UPDATE`, so a row can't be claimed twice even without `SKIP LOCKED`.
  - Pre-migration databases are adopted automatically.
  - Coverage is 97% with branch coverage on both SQLite and Postgres.
  - CI runs the suite on both databases.

## 8. Future enhancements (out of scope)
*Done after Phase 6:* API keys, CORS and stream tokens; one-click unsubscribe (RFC 8058).

Provider bounce and complaint webhooks (true delivered and bounced states), templating and
personalization from CSV columns, auth and multi-tenancy, scheduled sends, Redis/Celery or SQS when one process is not enough.

## 9. Open questions
1. Suppression window semantics (§1): does "don't re-send to the same address within the window, across campaigns" match what you want?
2. Should the subject be required, or default to `DEFAULT_SUBJECT`? (The spec only mentions plain-text content.)
3. Is the one-shot `POST /campaigns:send` wanted, or only the two steps (import list, then create campaign)?
