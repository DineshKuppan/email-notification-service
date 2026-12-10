# Email Notification Service

A small bulk-email backend. A browser client uploads a CSV of email addresses and a plain-text message. The service
sends the message to every address, tracks progress for each recipient (delivered, retrying, failed, suppressed),
and notifies the client when the campaign is done.

The requirements are in [`DRAFT-PLAN-SPEC.md`](DRAFT-PLAN-SPEC.md). The design and phased roadmap are in [`PLAN.md`](PLAN.md).

**Status:** All planned phases (0–6) are done: CSV import, sending, retries with backoff, suppression, progress tracking, the completion webhook, graceful degradation, Alembic migrations, PostgreSQL, standalone workers, Docker, and structured logs.

**Contents:** [1. How it works](#1-how-it-works) · [2. Prerequisites](#2-prerequisites) · [3. Install](#3-install) · [4. Start the service](#4-start-the-service) · [5. Send a campaign (walkthrough)](#5-send-a-campaign-walkthrough) · [6. Simulating delivery failures](#6-simulating-delivery-failures) · [7. Security and unsubscribe](#7-security-and-unsubscribe) · [8. Configuration](#8-configuration) · [9. Operating notes](#9-operating-notes) · [10. API reference (prefix `/api/v1`)](#10-api-reference-prefix-apiv1) · [11. Development](#11-development)

---

## 1. How it works

### Components

By default the API and the delivery worker run in one process. For more throughput, run the API with the worker turned off, plus any number of standalone worker processes against PostgreSQL ([Run with Docker Compose](#run-with-docker-compose)). Every process shares one database, which is also the work queue: every recipient of a campaign becomes a row in `deliveries`, and the worker claims rows from that table. A restart therefore loses no work, and progress can be read from any process.

```mermaid
flowchart LR
    subgraph Client["Browser web app"]
        UI["Upload CSV + message"]
        VIEW["Progress view<br/>(EventSource)"]
    end

    subgraph Service["email-notification-service (API + worker in one process, or N worker processes)"]
        API["FastAPI routes<br/>lists · campaigns · events · health"]
        IMP["CSV importer<br/>validate · dedupe"]
        SVC["Campaign service<br/>fan-out · progress · cancel"]
        subgraph Worker["Delivery worker"]
            DSP["Dispatcher<br/>claim · screen · send · record"]
            RL["Rate limiter<br/>token bucket"]
            CB["Circuit breaker"]
        end
        NOTIF["Completion notifier<br/>webhook + retries"]
    end

    DB[("SQLite or PostgreSQL<br/>lists · recipients · campaigns<br/>deliveries (queue) · attempts · suppressions")]
    PROV["Email provider<br/>console or SMTP"]
    HOOK["Client webhook<br/>callback_url"]

    UI -- "POST /lists, /campaigns, /campaigns:send" --> API
    VIEW -- "GET /campaigns/{id}/events (SSE)" --> API
    API --> IMP --> DB
    API --> SVC --> DB
    API -- "read progress" --> DB
    DSP <-- "claim / record results" --> DB
    DSP --> RL --> CB --> PROV
    DSP -- "campaign finished" --> NOTIF
    NOTIF -- "POST campaign.finished" --> HOOK
```

### Data model

```mermaid
erDiagram
    RECIPIENT_LISTS ||--o{ RECIPIENTS : contains
    RECIPIENT_LISTS ||--o{ CAMPAIGNS : "is sent by"
    CAMPAIGNS ||--o{ DELIVERIES : "fans out to"
    RECIPIENTS ||--o{ DELIVERIES : receives
    DELIVERIES ||--o{ DELIVERY_ATTEMPTS : "logs each try"

    RECIPIENT_LISTS {
        string id PK
        string name
        int valid_count
        int invalid_count
        int duplicate_count
    }
    RECIPIENTS {
        int id PK
        string list_id FK
        string email "unique per list"
        string name
        json extra
    }
    CAMPAIGNS {
        string id PK
        string list_id FK
        string subject
        text body
        string status
        string callback_url
        string idempotency_key "unique"
        string request_fingerprint "sha256"
        datetime completion_notified_at
    }
    DELIVERIES {
        int id PK
        string campaign_id FK
        int recipient_id FK
        string email
        string status
        int attempts
        datetime next_attempt_at
        datetime lease_expires_at
        string locked_by
        string last_error
    }
    DELIVERY_ATTEMPTS {
        int id PK
        int delivery_id FK
        int attempt_no
        string outcome
        string error
    }
    SUPPRESSIONS {
        string email PK
        string reason
    }
```

`SUPPRESSIONS` is keyed by address, not linked to any one campaign. An address that fails permanently (for example, "550 unknown user") is skipped by every later campaign.

### Sending a campaign, end to end

```mermaid
sequenceDiagram
    autonumber
    actor U as User
    participant B as Browser app
    participant A as API
    participant D as Database
    participant W as Delivery worker
    participant P as Email provider
    participant N as Notifier
    participant H as Client webhook

    U->>B: Choose CSV, type message
    B->>A: POST /api/v1/campaigns:send (file, body, subject, callback_url)
    A->>A: Parse and validate CSV, drop duplicates
    A->>D: Insert list and recipients
    A->>D: Insert campaign (QUEUED) and one PENDING delivery per recipient
    A-->>B: 202 Accepted (id, status, links)

    B->>A: GET /campaigns/{id}/events (EventSource)
    A->>D: Count deliveries by status
    A-->>B: event: progress (0%)

    loop Until no delivery is due
        W->>D: Claim a batch (SENDING, with lease)
        W->>P: Send each message
        P-->>W: Accepted
        W->>D: Mark DELIVERED, log attempt
        A->>D: Count deliveries by status (every SSE_INTERVAL_SECONDS)
        A-->>B: event: progress (only when something changed)
    end

    W->>D: No active deliveries left, mark campaign COMPLETED
    A-->>B: event: completed, then the stream closes
    W-)N: Campaign finished
    N->>D: Claim the right to notify (at most once)
    N->>H: POST campaign.finished (retried on failure)
    H-->>N: 200 OK
    N->>D: webhook_status = SENT
```

### Inside one worker batch

Each step of `Dispatcher.run_once()`: recover crashed work, claim a batch, apply suppression rules, then send under the rate limiter and the circuit breaker.

```mermaid
sequenceDiagram
    autonumber
    participant W as Dispatcher
    participant D as Database
    participant RL as Rate limiter
    participant CB as Circuit breaker
    participant P as Email provider

    W->>D: Reap expired leases (crashed worker): back to RETRYING, or FAILED
    W->>CB: How many may I claim? (0 if open, 1 if half-open)
    W->>D: Claim due deliveries: UPDATE ... RETURNING, status SENDING, lease
    W->>D: Screen: suppression list, delivered within window, duplicates
    Note over W,D: Screened-out rows become SUPPRESSED. Duplicates are released untouched.

    loop Each remaining delivery (WORKER_CONCURRENCY at a time)
        W->>RL: Acquire a token
        W->>CB: Allowed to send?
        alt Circuit open or shutting down
            W->>D: Release the row (no attempt used)
        else Allowed
            W->>P: Send message
            alt Accepted
                P-->>W: Message id
                W->>CB: Record success
                W->>D: DELIVERED, log attempt
            else Transient error (timeout, 4xx, connection refused)
                P-->>W: Error
                W->>CB: Record failure (may open the circuit)
                W->>D: RETRYING at now + backoff, or FAILED if out of attempts
            else Permanent error (5xx for this recipient)
                P-->>W: Error
                W->>CB: Record success (the provider is up)
                W->>D: FAILED, add address to suppressions
            end
        end
    end

    W->>D: Finalize campaigns with no active deliveries
```

### Delivery lifecycle

```mermaid
stateDiagram-v2
    [*] --> PENDING: campaign created
    PENDING --> SENDING: claimed with a lease
    RETRYING --> SENDING: next_attempt_at reached
    SENDING --> DELIVERED: provider accepted
    SENDING --> RETRYING: transient error, attempts left
    SENDING --> FAILED: permanent error, or out of attempts
    SENDING --> SUPPRESSED: on suppression list, or inside window
    SENDING --> PENDING: released - circuit open, shutdown, duplicate
    SENDING --> RETRYING: lease expired - worker crashed
    PENDING --> CANCELLED: campaign cancelled
    RETRYING --> CANCELLED: campaign cancelled
    DELIVERED --> [*]
    FAILED --> [*]
    SUPPRESSED --> [*]
    CANCELLED --> [*]
```

A released row goes back to `PENDING`, or to `RETRYING` if it has already used an attempt. Releasing never uses an attempt. An expired lease does use one, so a message that keeps crashing the worker eventually fails instead of looping forever.

### Campaign lifecycle and circuit breaker

```mermaid
stateDiagram-v2
    [*] --> QUEUED: POST /campaigns
    QUEUED --> PROCESSING: first delivery claimed
    PROCESSING --> COMPLETED: no active deliveries, none failed
    PROCESSING --> COMPLETED_WITH_FAILURES: no active deliveries, some failed
    QUEUED --> CANCELLED: POST cancel
    PROCESSING --> CANCELLED: POST cancel
    COMPLETED --> [*]
    COMPLETED_WITH_FAILURES --> [*]
    CANCELLED --> [*]
```

```mermaid
stateDiagram-v2
    direction LR
    [*] --> Closed
    Closed --> Open: N consecutive transient failures
    Open --> HalfOpen: CIRCUIT_BREAKER_RESET_SECONDS elapsed
    HalfOpen --> Closed: probe send succeeded
    HalfOpen --> Open: probe send failed
```

While the circuit is open, the worker claims nothing. Queued deliveries wait with their attempts intact, the API keeps accepting work, and `/ready` reports `degraded`.

### Graceful shutdown

```mermaid
sequenceDiagram
    autonumber
    participant OS as Ctrl+C / SIGTERM
    participant L as App lifespan
    participant W as Delivery worker
    participant D as Database
    participant N as Notifier

    OS->>L: Shutdown
    L->>W: stop()
    W->>W: Stop starting new sends
    alt In-flight sends finish within SHUTDOWN_GRACE_SECONDS
        W-->>L: Loop exits
    else Grace period exceeded
        L->>W: Cancel
    end
    W->>D: Release every row this worker still holds (back to PENDING / RETRYING)
    L->>N: Wait for pending webhooks, then close
    L->>D: Dispose connections
    Note over D: The next start continues from the queue
```

---

## 2. Prerequisites

- **[uv](https://docs.astral.sh/uv/)** (tested with 0.6). uv installs Python 3.13 (pinned in `.python-version`) and all dependencies, so you don't need a system Python.
- `curl` for the examples below.
- Optional: **Docker** with Compose, to run the full stack (PostgreSQL, API, workers, Mailpit).

No database server is needed for local development: the service uses SQLite and creates `data/email_service.db` on first start. Schema migrations run automatically at startup.

## 3. Install

```bash
uv sync                  # creates .venv with runtime + dev dependencies
cp .env.example .env     # optional: every setting has a default; edit .env to change them
```

## 4. Start the service

For local development, the API and the delivery worker run in **one process**. The worker starts with the app and stops when it shuts down.

```bash
uv run uvicorn email_service.main:create_app --factory --reload
```

- API: <http://127.0.0.1:8000>
- Interactive docs (Swagger UI): <http://127.0.0.1:8000/docs>
- Health: `curl localhost:8000/health` → `{"status":"ok"}`
- Readiness: `curl localhost:8000/ready` → `"status": "ok"`, with checks for the database, the worker and the email provider

Notes:
- `--factory` is required: the app is built by `create_app()`, and there is no module-level `app`.
- Add `--port 9000` to use another port, and leave out `--reload` outside development.
- Use **one** uvicorn process (the default). Several would each run a worker. That is safe, because claiming work is atomic, but SQLite handles one writer at a time.
- Stop with `Ctrl+C`. Shutdown is graceful: sends already in progress get up to `SHUTDOWN_GRACE_SECONDS` to finish, and everything else goes back to the queue. The next start picks up where it stopped.

### Run with Docker Compose

`docker-compose.yml` runs the production-shaped stack:
- **PostgreSQL 17.**
- **A one-off `migrate` step.**
- **The API** with its built-in worker turned off.
- **Two `worker` replicas.**
- **[Mailpit](https://mailpit.axllent.org/)** as the SMTP server, so every message is caught and shown in a web UI instead of being sent.

```bash
docker compose up --build -d
open http://localhost:8000/docs        # API
open http://localhost:8025             # Mailpit: every email the workers sent
docker compose logs -f worker          # JSON logs
docker compose up -d --scale worker=4  # more workers; claims are atomic, nothing is sent twice
docker compose down -v                 # stop and delete the database volume
```

Set `API_PORT` / `MAILPIT_UI_PORT` to use other host ports. On some Colima setups, uv cannot reach the network inside `docker build`. The Dockerfile therefore installs the locked, hash-checked dependencies with pip, and builds work there too.

### Run the API and workers separately (without Docker)

```bash
export DATABASE_URL=postgresql+asyncpg://user:pass@localhost:5432/email_service
uv run python -m email_service.migrate                     # apply migrations once
AUTO_MIGRATE=false WORKER_ENABLED=false \
  uv run uvicorn email_service.main:create_app --factory   # API only
AUTO_MIGRATE=false uv run python -m email_service.worker    # run one per terminal / container
```

Workers stop gracefully on `SIGTERM` or `Ctrl+C`. With SQLite, keep the single-process mode, because SQLite allows one writer at a time.

### Database migrations

The schema is managed with Alembic (`src/email_service/migrations/`). Startup applies pending migrations when `AUTO_MIGRATE=true` (the default). A database file created before migrations existed is adopted automatically.

```bash
uv run alembic current                                    # revision of the database in DATABASE_URL
uv run alembic revision --autogenerate -m "add a column"  # after changing db/models.py
uv run alembic upgrade head
```

### Choosing how email is sent

| Mode | Settings | What happens |
|---|---|---|
| **Console** (default) | `EMAIL_PROVIDER=console` | Nothing is sent. Each message is logged as `console email to=… subject=…`. Best for trying out the API |
| **Local SMTP catcher** | `EMAIL_PROVIDER=smtp`, `SMTP_HOST=127.0.0.1`, `SMTP_PORT=1025` | Real SMTP, delivered to a local debug server that prints every message. Nothing leaves your machine |
| **Real SMTP relay** | `EMAIL_PROVIDER=smtp` plus your provider's host, port and credentials | Real email. See below |
| **Simulated failures** | `EMAIL_PROVIDER=simulated` | Nothing is sent. Each address's `+tag` picks an outcome (bounce, reject, flaky, down, crash, slow). See [Simulating delivery failures](#6-simulating-delivery-failures) |

**Local SMTP catcher.** In one terminal, start a debug SMTP server that prints each message it receives:

```bash
PYTHONUNBUFFERED=1 uvx aiosmtpd -n -l 127.0.0.1:1025
```

In a second terminal, start the service against it:

```bash
EMAIL_PROVIDER=smtp SMTP_HOST=127.0.0.1 SMTP_PORT=1025 \
  uv run uvicorn email_service.main:create_app --factory --reload
```

Each message appears in the first terminal with its `From`, `To`, `Subject` and body. Start the SMTP server first. If the service starts sending before the server is up, the sends fail with "connection refused", the deliveries are marked `RETRYING`, and after `CIRCUIT_BREAKER_FAILURE_THRESHOLD` failures sending pauses for `CIRCUIT_BREAKER_RESET_SECONDS` (30s by default). Sending then resumes on its own. This is the graceful-degradation path working as intended.

**Real SMTP relay.** Set these in `.env`:

```dotenv
EMAIL_PROVIDER=smtp
EMAIL_FROM=notifications@your-domain.com
SMTP_HOST=smtp.your-provider.com
SMTP_PORT=587            # STARTTLS is used automatically when the server offers it
SMTP_USE_TLS=false       # set true only for implicit TLS, usually port 465
SMTP_USERNAME=...
SMTP_PASSWORD=...
SEND_RATE_PER_SECOND=5   # stay under your provider's rate limit
```

## 5. Send a campaign (walkthrough)

These examples assume `API_KEYS` is empty, which is the local default. If you set keys, add `-H "Authorization: Bearer <key>"` to every `/api/v1` call (see [Security and unsubscribe](#7-security-and-unsubscribe)).

These steps use a sample list at `data/recipients.csv`. The `data/` folder is in `.gitignore`, so create the file if it isn't there:

```bash
mkdir -p data && cat > data/recipients.csv <<'EOF'
email,name,city
ada.lovelace@example.com,Ada Lovelace,London
alan.turing@example.com,Alan Turing,Manchester
grace.hopper@example.org,Grace Hopper,New York
EOF
```

CSV rules:
- The file must be UTF-8 and comma-separated.
- The address column header can be `email`, `email_address`, `e-mail` and so on, in any case. Without a header, the first column that contains an `@` is used.
- A `name` column is stored with each recipient, and any other columns are kept as extra fields.
- Invalid addresses are reported back but don't fail the import. Duplicates are dropped.

### Option A: one call (upload and send)

```bash
curl -s -X POST localhost:8000/api/v1/campaigns:send \
  -F "file=@data/recipients.csv;type=text/csv" \
  --form-string "subject=Hello" \
  --form-string "body=Hi there, this is a test message."
```

The response is `202 Accepted` with the campaign's `id`, `status` (`QUEUED`), `total`, and `links` to its progress, events and deliveries.

### Option B: two steps (import a list, then send to it)

Use this when you want to reuse the same list for several campaigns.

```bash
# 1. Import. The response includes the list id and any rejected rows.
curl -s -X POST localhost:8000/api/v1/lists \
  -F "file=@data/recipients.csv;type=text/csv" -F "name=Newsletter"

# 2. Create a campaign for that list.
curl -s -X POST localhost:8000/api/v1/campaigns \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: newsletter-2026-12" \
  -d '{"list_id": "<list-id>", "subject": "Hello", "body": "Hi there!"}'
```

`Idempotency-Key` is optional. It makes retrying after a timeout safe:

| Request with a key that was used before | Response |
|---|---|
| Same request (same list, body, subject, `callback_url`) | `200` with the original campaign. Nothing new is created or sent |
| Different request | `409 Conflict` with `{"detail": "…", "campaign_id": "<the key's campaign>"}`. Nothing is created. Use a new key for a new campaign |

- **What counts as the same request:** requests are compared after validation and normalisation. A trimmed subject equals the untrimmed one, an omitted subject equals `DEFAULT_SUBJECT`, and unknown fields are ignored. For `POST /campaigns:send`, the uploaded file's contents and `list_name` count too, and a conflicting upload is not imported.
- **Across endpoints:** a key used on one create endpoint returns `409` on the other.
- **No key:** every request creates a new campaign.
- **Older campaigns:** campaigns created before this check existed have no stored fingerprint, so their keys still replay without comparison.

To keep the campaign id in a shell variable:

```bash
CID=$(curl -s -X POST localhost:8000/api/v1/campaigns:send \
  -F "file=@data/recipients.csv;type=text/csv" --form-string "body=Hi!" \
  | python3 -c "import json,sys; print(json.load(sys.stdin)['id'])")
```

### Track progress

```bash
# Snapshot: status, per-status counts, percent_complete
curl -s localhost:8000/api/v1/campaigns/$CID

# Live stream: progress events as they happen, then one "completed" event; the stream then closes
curl -N localhost:8000/api/v1/campaigns/$CID/events

# Per-recipient detail (filter by status: PENDING, RETRYING, DELIVERED, FAILED, SUPPRESSED, ...)
curl -s "localhost:8000/api/v1/campaigns/$CID/deliveries?status=FAILED"

# Cancel whatever has not been sent yet
curl -s -X POST localhost:8000/api/v1/campaigns/$CID/cancel
```

In the browser, the web app uses `EventSource`. Open the campaign's `links.events`: when API keys are on, it carries the stream token that `EventSource` needs, because it can't send headers.

```js
const es = new EventSource(campaign.links.events);
es.addEventListener("progress", (e) => render(JSON.parse(e.data)));
es.addEventListener("completed", (e) => { render(JSON.parse(e.data)); es.close(); });
```

### Get notified on completion (webhook)

Add `callback_url` when creating the campaign (a form field for `campaigns:send`, a JSON field for `campaigns`). When the campaign finishes or is cancelled, the service POSTs once to that URL:

```json
{"event": "campaign.finished", "campaign": {"id": "…", "status": "COMPLETED", "counts": {…}, …}}
```

- **Retries:** network errors, 5xx, 408 and 429 are retried with backoff. The result is shown as `webhook_status` (`SENT` / `FAILED`) on the campaign.
- **Signing:** if `WEBHOOK_SECRET` is set, the body is signed. The receiver should check that `X-Signature-SHA256` equals `hex(HMAC_SHA256(secret, raw_body))`.

## 6. Simulating delivery failures

To see what the service does when delivery fails, run it with the **simulated provider**. Nothing is sent. Instead, a *scenario tag* in each recipient's address decides what happens, so every failure path can be triggered through the normal `POST /api/v1/campaigns` endpoint.

```bash
EMAIL_PROVIDER=simulated uv run uvicorn email_service.main:create_app --factory --reload
```

| Address | Simulated provider response | Result |
|---|---|---|
| `alice@example.com` | accepted | `DELIVERED` after 1 attempt |
| `alice+slow@example.com` | accepted after `SIMULATED_SLOW_SECONDS` | `DELIVERED` |
| `bob+bounce@example.com` | `550 5.1.1 mailbox does not exist` (permanent) | `FAILED` after 1 attempt. The address is added to the suppression list, so later campaigns skip it |
| `carol+reject@example.com` | `554 5.7.1 message content rejected` (permanent) | `FAILED` after 1 attempt. Not suppressed, because the address itself is fine |
| `dave+flaky2@example.com` | `451` twice, then accepted (`+flaky` = once, `+flakyN` = N times) | `RETRYING` with backoff, then `DELIVERED` on attempt 3 |
| `erin+down@example.com` | `421 service not available` every time | Retried with backoff, then `FAILED` with "gave up after `RETRY_MAX_ATTEMPTS` attempts". Several in a row open the circuit breaker |
| `frank+crash@example.com` | unexpected exception (a bug in the provider) | Treated as transient: retried, then `FAILED` with the error recorded |

- **Tag rules:** a tag only counts as a plus-part of the local part. Tags are case-insensitive and can be combined with other plus-parts (`ada+news+bounce@…`).
- **Restarts:** `+flaky` attempt counts are kept in memory, so a restart resets them.
- **Production:** the simulated provider is refused when `APP_ENV=prod`.

```mermaid
flowchart TD
    SEND["Worker sends to an address"] --> TAG{"Scenario tag<br/>in the address?"}
    TAG -- "none or +slow" --> OK["DELIVERED"]
    TAG -- "+bounce" --> BOUNCE["Permanent error 550<br/>suppress = true"] --> F1["FAILED<br/>address added to suppressions"]
    TAG -- "+reject" --> REJECT["Permanent error 554"] --> F2["FAILED<br/>address not suppressed"]
    TAG -- "+flakyN" --> FLAKY{"Attempt number ≤ N?"}
    FLAKY -- "no" --> OK
    FLAKY -- "yes" --> LEFT
    TAG -- "+down or +crash" --> LEFT{"Attempts left?<br/>(RETRY_MAX_ATTEMPTS)"}
    LEFT -- "yes" --> RETRY["RETRYING<br/>next_attempt_at = now + backoff"] --> SEND
    LEFT -- "no" --> F3["FAILED<br/>gave up after N attempts"]
```

### Run the whole failure flow (Postman CLI)

[`postman/failure-flows.postman_collection.json`](postman/failure-flows.postman_collection.json) drives the flow against a live server, using [`samples/failure-scenarios.csv`](samples/failure-scenarios.csv): one address per scenario, plus an invalid row and a duplicate. [`scripts/run_failure_flow.sh`](scripts/run_failure_flow.sh) starts the service with a fresh database and fast retries, runs the collection with the [Postman CLI](https://learning.postman.com/docs/postman-cli/postman-cli-overview/), stops the service, and exits non-zero if any assertion fails:

```bash
scripts/run_failure_flow.sh                       # server on port 8099
PORT=9000 POSTMAN=/path/to/postman scripts/run_failure_flow.sh
```

The collection checks the following, in about 7 seconds:

1. **Import:** 7 valid rows, 1 invalid (line 9, `not-an-email`), 1 duplicate.
2. **`POST /api/v1/campaigns`:** returns `202`, `QUEUED`, 7 recipients and a `Location` header. Replaying it with the same `Idempotency-Key` returns `200` and the same campaign. Reusing the key with a different body returns `409` and the campaign that owns the key.
3. **Polling:** the collection polls until the campaign finishes, which ends `COMPLETED_WITH_FAILURES` with 3 delivered and 4 failed.
4. **Failure reasons:** `?status=FAILED` gives the reason and attempt count for each failure: bounce `550` ×1, reject `554` ×1, down ×5 ("gave up"), crash ×5 (`SimulatedCrash`). `?status=DELIVERED` shows flaky2 needed 3 attempts.
5. **Event stream:** the progress stream ends with `completed`. Cancelling the finished campaign returns `409`.
6. **Second campaign to the same list:** 4 suppressed (the bounced address via the suppression list, the 3 delivered ones via the suppression window) and 3 failed again.
7. **Bad requests to `POST /api/v1/campaigns`:**
   - an unknown list returns `404`;
   - a blank body, a missing `list_id`, a CR/LF header injection in `subject`, an `ftp://` `callback_url`, or malformed JSON each return `422`.

To run it by hand, import the collection into the Postman app. Start the server with the settings at the top of `scripts/run_failure_flow.sh`, set `baseUrl`, and start from an empty database, because suppression state carries over between runs.

### Try a failure by hand (curl)

```bash
cat > /tmp/fail.csv <<'EOF'
email
ok@example.com
someone+bounce@example.com
someone+flaky2@example.com
EOF
CID=$(curl -s -X POST localhost:8000/api/v1/campaigns:send -F "file=@/tmp/fail.csv;type=text/csv" \
  --form-string "body=Testing failures" | python3 -c "import json,sys; print(json.load(sys.stdin)['id'])")
curl -N localhost:8000/api/v1/campaigns/$CID/events                          # watch it retry and finish
curl -s "localhost:8000/api/v1/campaigns/$CID/deliveries?status=FAILED"     # why it failed
```

### Automated tests for these flows

| Test file | Covers |
|---|---|
| `tests/integration/test_campaign_failure_flows.py` | Every scenario in one campaign: exact status and attempt count for each address, error text, suppression entries, the attempt audit trail and the webhook payload. Also: exact backoff spacing (2, 4, 8, 16 s), an all-bounce list followed by a fully suppressed second campaign, reject not suppressing, a retry budget of 1, flaky recovering on the last allowed attempt, an outage opening the circuit while the API still accepts campaigns, crash, slow, cancelling during retries, and an idempotent replay after failures |
| `tests/integration/test_campaigns_api.py` | Request edge cases for `POST /api/v1/campaigns`: missing, null or wrongly typed fields, malformed JSON, form-encoded bodies, bad `callback_url` schemes, CR/LF in `subject`, an over-long `Idempotency-Key`, exact length limits for body and subject, Unicode content, unknown fields being ignored, and one list used by several campaigns. Idempotency: `409` when a key is reused with a different body, subject, `callback_url`, list or uploaded file, or across endpoints. Equivalent payloads (trimmed or default subject, unknown fields) still replay, a conflict leaves the original replayable, legacy campaigns without a fingerprint still replay, and requests without a key are never deduplicated |
| `tests/unit/test_simulated_provider.py` | Tag parsing (including look-alikes that must *not* match) and each scenario's error type |

## 7. Security and unsubscribe

### API keys and CORS (for the browser app)

```bash
API_KEYS=key-for-web-app,key-being-rotated-out      # clients send: Authorization: Bearer <key>
CORS_ALLOWED_ORIGINS=https://app.example.com         # the web app's origin(s)
SECRET_KEY=$(python -c "import secrets; print(secrets.token_urlsafe(48))")
PUBLIC_BASE_URL=https://mail-api.example.com         # where this service is reachable
```

- **Keys:** every `/api/v1` route requires `Authorization: Bearer <key>`. Without a valid key the response is `401` with `WWW-Authenticate: Bearer`. List several keys to rotate without downtime. `/health`, `/ready` and the unsubscribe pages stay public. Swagger UI's **Authorize** button takes a key.
- **Development:** with `API_KEYS` empty the API is open, and a warning is logged at startup.
- **Production checks:** with `APP_ENV=prod`, startup fails unless `API_KEYS` and a `SECRET_KEY` of at least 32 characters are set, and `CORS_ALLOWED_ORIGINS=*` is refused.
- **CORS:** allows `Authorization`, `Content-Type` and `Idempotency-Key`, and exposes `Location`. No cookies are involved.
- **Progress stream:** a browser's `EventSource` cannot send headers. Campaign responses therefore include `links.events` with a short-lived signed token (`EVENTS_TOKEN_TTL_SECONDS`, default 5 min) that only opens *that* campaign's stream. Get a fresh link with `GET /campaigns/{id}`. The token is checked when the stream opens, and an open stream keeps running after it expires.

```js
const headers = { Authorization: `Bearer ${apiKey}` };
const campaign = await (await fetch(`${api}/api/v1/campaigns/${id}`, { headers })).json();
const es = new EventSource(`${api}${campaign.links.events}`);   // the link carries the token
es.addEventListener("progress", (e) => render(JSON.parse(e.data)));
es.addEventListener("completed", (e) => { render(JSON.parse(e.data)); es.close(); });
```

Keep API keys on a backend you control where possible. A key embedded in a public single-page app can be read by its users.

### One-click unsubscribe

Gmail and Yahoo require bulk senders to support one-click unsubscribe (RFC 8058). Every message carries a personal, signed link:

```
List-Unsubscribe: <https://mail-api.example.com/unsubscribe/eyJk…>
List-Unsubscribe-Post: List-Unsubscribe=One-Click
```

The same link appears in a footer line at the end of the body. Set `UNSUBSCRIBE_FOOTER=false` to drop the footer; the headers are always sent.

```mermaid
sequenceDiagram
    autonumber
    participant W as Delivery worker
    participant P as Mail provider (Gmail, Yahoo, …)
    actor R as Recipient
    participant U as /unsubscribe/{token}
    participant D as Database

    W->>P: Message with List-Unsubscribe + List-Unsubscribe-Post headers
    P->>R: Shows an "Unsubscribe" button next to the sender
    alt One-click button in the mail app
        R->>P: Click
        P->>U: POST List-Unsubscribe=One-Click
    else Footer link in the message
        R->>U: GET (opens a confirmation page, changes nothing)
        R->>U: POST (presses "Unsubscribe")
    end
    U->>U: Verify the signed token (address + campaign)
    U->>D: Add the address to suppressions (UNSUBSCRIBED)
    U-->>R: "You are unsubscribed" (repeating it is harmless)
    Note over W,D: Later campaigns, and deliveries already queued, skip the address as SUPPRESSED
```

- **GET never unsubscribes:** mail scanners and link previewers fetch URLs with GET, so only the POST changes anything.
- **Bad links:** an invalid or tampered link returns `400` and changes nothing.
- **Page safety:** pages set `Referrer-Policy: no-referrer` (the URL holds the token), forbid framing, and aren't cached.
- **Scope:** unsubscribing is global, covering every list and campaign from this service. An address that's already suppressed (for example after a hard bounce) keeps its original reason.
- **`SECRET_KEY` must stay stable:** links don't expire, but changing `SECRET_KEY` invalidates every unsubscribe link already sent.
- **`PUBLIC_BASE_URL`:** must be the address recipients can reach. A path prefix such as `https://example.com/mail` works.

## 8. Configuration

All settings are environment variables (or `.env`) loaded by `src/email_service/config.py`. [`.env.example`](.env.example) lists every variable with its default. Invalid values stop the service at startup with a clear error. These are the settings you're most likely to change:

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | `sqlite+aiosqlite:///./data/email_service.db` | Database location. PostgreSQL: `postgresql+asyncpg://user:pass@host:5432/db` |
| `AUTO_MIGRATE` | `true` | Apply migrations at startup. Set `false` when `python -m email_service.migrate` runs as a separate step |
| `LOG_FORMAT` | `text` | `json` writes one JSON object per line, with `campaign_id`, `delivery_id`, `worker_id`, `attempt` and `outcome` fields |
| `EMAIL_PROVIDER` | `console` | `console`, `smtp`, or `simulated` (failure scenarios; refused when `APP_ENV=prod`) |
| `SEND_RATE_PER_SECOND` | `20` | Maximum messages handed to the provider per second |
| `RETRY_MAX_ATTEMPTS` | `5` | Attempts before a delivery is marked `FAILED` |
| `RETRY_BASE_DELAY_SECONDS` / `RETRY_MAX_DELAY_SECONDS` | `2` / `300` | Exponential backoff: `min(base·2^(n-1), max)` ± `RETRY_JITTER_RATIO` |
| `SUPPRESSION_WINDOW_SECONDS` | `86400` | Don't email an address again within this window, across all campaigns. `0` turns it off |
| `CIRCUIT_BREAKER_FAILURE_THRESHOLD` / `CIRCUIT_BREAKER_RESET_SECONDS` | `5` / `30` | Pause sending after this many consecutive failures, for this long |
| `WORKER_ENABLED` | `true` | Set to `false` to run the API only. Campaigns are queued, and standalone workers (`python -m email_service.worker`) send them |
| `MAX_CSV_BYTES` / `MAX_RECIPIENTS_PER_LIST` | 5 MiB / 50 000 | Upload limits |
| `API_KEYS` | *(empty: open)* | Comma-separated Bearer keys for `/api/v1`. Required when `APP_ENV=prod` |
| `CORS_ALLOWED_ORIGINS` | *(empty: no CORS)* | Comma-separated browser origins allowed to call the API |
| `SECRET_KEY` | dev-only default | Signs stream tokens and unsubscribe links. At least 32 characters, keep it stable. Required when `APP_ENV=prod` |
| `PUBLIC_BASE_URL` | `http://localhost:8000` | Public address used in unsubscribe links |
| `EVENTS_TOKEN_TTL_SECONDS` / `UNSUBSCRIBE_FOOTER` | `300` / `true` | Stream-link lifetime; whether to add the unsubscribe footer line |

## 9. Operating notes

- **Reset all data:** stop the service and delete the database, `rm data/email_service.db*`. It's recreated, and migrated, on the next start. With Docker: `docker compose down -v`.
- **Delivery statuses:**
  - `PENDING`: queued.
  - `SENDING`: being sent now.
  - `DELIVERED`: the provider accepted the message.
  - `RETRYING`: waiting for its next attempt.
  - `FAILED`: gave up.
  - `SUPPRESSED`: skipped because of the suppression list or window.
  - `CANCELLED`: removed when the campaign was cancelled.
- **Campaign statuses:** `QUEUED → PROCESSING → COMPLETED | COMPLETED_WITH_FAILURES | CANCELLED`.
- **Readiness (`/ready`):**
  - `ok`: everything is healthy.
  - `degraded` (still 200): the API works but sending is paused, because the provider circuit is open or the worker isn't running. Queued work waits and continues on its own.
  - With separate worker processes, the API's `/ready` shows `worker: disabled`, and it can't see the workers' circuit breakers. Watch the workers' logs, or the age of `PENDING`/`RETRYING` deliveries, instead.
  - `unavailable` (503): the database can't be reached.
- **Database busy:** if the database is temporarily busy, API calls return `503` with `Retry-After: 5` instead of an error page.

**Troubleshooting:**

| Symptom | Likely cause |
|---|---|
| `Error loading ASGI app. Attribute "app" not found in module "email_service.main"` | The target must be `email_service.main:create_app` with `--factory` |
| Deliveries stuck in `RETRYING`, `/ready` shows `email_provider: open` | The SMTP server is unreachable or rejecting the login. Check `SMTP_*` settings and the server logs. Sending resumes once the provider recovers |
| Everything stays `PENDING` | `WORKER_ENABLED=false`, or the service isn't running |
| An address comes back `SUPPRESSED` | It was sent a message within `SUPPRESSION_WINDOW_SECONDS`, or an earlier send failed permanently (for example, 550 unknown user) |
| `401` with `WWW-Authenticate: Bearer` | `API_KEYS` is set and the request has no valid `Authorization: Bearer <key>`. For the stream, the link's token expired: `GET` the campaign again for a fresh `links.events` |
| Browser shows a CORS error | The page's origin isn't in `CORS_ALLOWED_ORIGINS` (scheme, host and port must match exactly) |
| Unsubscribe link says "not valid" | `SECRET_KEY` changed after the email was sent, or the link was cut off. Links only stay valid with the same `SECRET_KEY` |
| `422` on upload | No email column, no valid address, or a file that isn't UTF-8. The response lists rejected rows with reasons |
| `413` on upload | The file is larger than `MAX_CSV_BYTES`, or has more than `MAX_RECIPIENTS_PER_LIST` valid addresses |

## 10. API reference (prefix `/api/v1`)

The full schema is in the Swagger UI at `/docs`. When `API_KEYS` is set, every `/api/v1` route needs `Authorization: Bearer <key>`. The events stream also accepts the `token` from `links.events`.

| Endpoint | Purpose |
|---|---|
| `POST /lists` (multipart `file`, `name?`) | Import a CSV. Returns counts and a sample of the rejected rows |
| `GET /lists/{id}`, `GET /lists/{id}/recipients` | List details and recipients (cursor paging) |
| `POST /campaigns` (JSON `list_id`, `body`, `subject?`, `callback_url?`; header `Idempotency-Key?`) | Queue the message for every recipient. Returns `202`. With a reused `Idempotency-Key`: `200` for the same request, `409` for a different one |
| `POST /campaigns:send` (multipart `file`, `body`, `subject?`, `callback_url?`, `list_name?`; header `Idempotency-Key?`) | Import and send in one call. Same idempotency rules; the file contents count as part of the request |
| `GET /campaigns/{id}` | Progress: status, per-status counts, `percent_complete` |
| `GET /campaigns/{id}/events` | Server-Sent Events: `progress` events, then one `completed` event |
| `GET /campaigns/{id}/deliveries?status=&limit=&cursor=` | Per-recipient status, attempts and last error |
| `POST /campaigns/{id}/cancel` | Cancel the deliveries not yet sent (`409` if the campaign has already finished) |
| `GET /health`, `GET /ready` | Liveness; readiness (`ok` / `degraded` / `unavailable`). Public |
| `GET /unsubscribe/{token}` | Confirmation page for the link in every email. Public; changes nothing |
| `POST /unsubscribe/{token}` | Unsubscribe (also the RFC 8058 one-click target). Public, idempotent |

**Known limitations:**
- Sending is at-least-once. If the process dies after the provider accepted a message but before the result was saved, that message is retried, so the recipient can get it twice.
- `callback_url` can point anywhere. In production, restrict webhook destinations to prevent server-side request forgery (SSRF).

## 11. Development

```bash
uv run pytest                                   # all tests (~10s); never sends real email
uv run pytest tests/unit -q                     # unit tests only
uv run pytest -k suppression                    # by keyword
uv run pytest tests/integration/test_degradation.py::test_failed_probe_reopens_circuit
uv run ruff check . && uv run ruff format --check .
uv run mypy                                     # strict type check
uv run pytest --cov                             # coverage with branches; fails under 85%
scripts/run_failure_flow.sh                     # live server + Postman CLI failure flow (~7s)

# The whole suite against PostgreSQL (the public schema is reset before every test):
TEST_DATABASE_URL=postgresql+asyncpg://user:pass@localhost:5432/ens_test uv run pytest
```

CI (`.github/workflows/ci.yml`) runs lint and types, the suite on SQLite and on PostgreSQL 17, and a Docker build.
