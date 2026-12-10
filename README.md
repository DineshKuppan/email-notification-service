# Email Notification Service

A small bulk-email backend. A browser client uploads a CSV of email addresses and a plain-text message. The service
sends the message to every address, tracks progress for each recipient (delivered, retrying, failed, suppressed),
and notifies the client when the campaign is done.

The requirements are in [`DRAFT-PLAN-SPEC.md`](DRAFT-PLAN-SPEC.md). The design and phased roadmap are in [`PLAN.md`](PLAN.md).

**Status:** Phases 0–5 are done: CSV import, sending, retries with backoff, suppression, progress tracking, the completion webhook and graceful degradation. Phase 6 (Postgres, migrations, Docker, a separate worker process) is next.

**Contents:** [1. How it works](#1-how-it-works) · [2. Prerequisites](#2-prerequisites) · [3. Install](#3-install) · [4. Start the service](#4-start-the-service) · [5. Send a campaign (walkthrough)](#5-send-a-campaign-walkthrough) · [6. Configuration](#6-configuration) · [7. Operating notes](#7-operating-notes) · [8. API reference (prefix `/api/v1`)](#8-api-reference-prefix-apiv1) · [9. Development](#9-development)

---

## 1. How it works

### Components

The API and the delivery worker run in one process and share one database. The database is also the work queue: every recipient of a campaign becomes a row in `deliveries`, and the worker claims rows from that table. A restart therefore loses no work, and progress can be read from any process.

```mermaid
flowchart LR
    subgraph Client["Browser web app"]
        UI["Upload CSV + message"]
        VIEW["Progress view<br/>(EventSource)"]
    end

    subgraph Service["email-notification-service (one process)"]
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

    DB[("SQLite<br/>lists · recipients · campaigns<br/>deliveries (queue) · attempts · suppressions")]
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

No database server is needed: the service uses SQLite and creates `data/email_service.db` on first start.

## 3. Install

```bash
uv sync                  # creates .venv with runtime + dev dependencies
cp .env.example .env     # optional: every setting has a default; edit .env to change them
```

## 4. Start the service

The API and the delivery worker run in **one process**. The worker starts with the app and stops when it shuts down.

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

### Choosing how email is sent

| Mode | Settings | What happens |
|---|---|---|
| **Console** (default) | `EMAIL_PROVIDER=console` | Nothing is sent. Each message is logged as `console email to=… subject=…`. Best for trying out the API |
| **Local SMTP catcher** | `EMAIL_PROVIDER=smtp`, `SMTP_HOST=127.0.0.1`, `SMTP_PORT=1025` | Real SMTP, delivered to a local debug server that prints every message. Nothing leaves your machine |
| **Real SMTP relay** | `EMAIL_PROVIDER=smtp` plus your provider's host, port and credentials | Real email. See below |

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

`Idempotency-Key` is optional. Sending the same key again returns the original campaign (`200`) instead of creating a duplicate, so a client can safely retry after a timeout.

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

In the browser, the web app uses `EventSource`:

```js
const es = new EventSource(`/api/v1/campaigns/${id}/events`);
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

## 6. Configuration

All settings are environment variables (or `.env`) loaded by `src/email_service/config.py`. [`.env.example`](.env.example) lists every variable with its default. Invalid values stop the service at startup with a clear error. These are the settings you're most likely to change:

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | `sqlite+aiosqlite:///./data/email_service.db` | Database location |
| `EMAIL_PROVIDER` | `console` | `console` or `smtp` |
| `SEND_RATE_PER_SECOND` | `20` | Maximum messages handed to the provider per second |
| `RETRY_MAX_ATTEMPTS` | `5` | Attempts before a delivery is marked `FAILED` |
| `RETRY_BASE_DELAY_SECONDS` / `RETRY_MAX_DELAY_SECONDS` | `2` / `300` | Exponential backoff: `min(base·2^(n-1), max)` ± `RETRY_JITTER_RATIO` |
| `SUPPRESSION_WINDOW_SECONDS` | `86400` | Don't email an address again within this window, across all campaigns. `0` turns it off |
| `CIRCUIT_BREAKER_FAILURE_THRESHOLD` / `CIRCUIT_BREAKER_RESET_SECONDS` | `5` / `30` | Pause sending after this many consecutive failures, for this long |
| `WORKER_ENABLED` | `true` | Set to `false` to run the API only: campaigns are queued but nothing is sent |
| `MAX_CSV_BYTES` / `MAX_RECIPIENTS_PER_LIST` | 5 MiB / 50 000 | Upload limits |

## 7. Operating notes

- **Reset all data:** stop the service and delete the database, `rm data/email_service.db*`. It's recreated on the next start.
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
  - `unavailable` (503): the database can't be reached.
- **Database busy:** if the database is temporarily busy, API calls return `503` with `Retry-After: 5` instead of an error page.

**Troubleshooting:**

| Symptom | Likely cause |
|---|---|
| `Error loading ASGI app. Attribute "app" not found in module "email_service.main"` | The target must be `email_service.main:create_app` with `--factory` |
| Deliveries stuck in `RETRYING`, `/ready` shows `email_provider: open` | The SMTP server is unreachable or rejecting the login. Check `SMTP_*` settings and the server logs. Sending resumes once the provider recovers |
| Everything stays `PENDING` | `WORKER_ENABLED=false`, or the service isn't running |
| An address comes back `SUPPRESSED` | It was sent a message within `SUPPRESSION_WINDOW_SECONDS`, or an earlier send failed permanently (for example, 550 unknown user) |
| `422` on upload | No email column, no valid address, or a file that isn't UTF-8. The response lists rejected rows with reasons |
| `413` on upload | The file is larger than `MAX_CSV_BYTES`, or has more than `MAX_RECIPIENTS_PER_LIST` valid addresses |

## 8. API reference (prefix `/api/v1`)

The full schema is in the Swagger UI at `/docs`.

| Endpoint | Purpose |
|---|---|
| `POST /lists` (multipart `file`, `name?`) | Import a CSV. Returns counts and a sample of the rejected rows |
| `GET /lists/{id}`, `GET /lists/{id}/recipients` | List details and recipients (cursor paging) |
| `POST /campaigns` (JSON `list_id`, `body`, `subject?`, `callback_url?`; header `Idempotency-Key?`) | Queue the message for every recipient. Returns `202` |
| `POST /campaigns:send` (multipart `file`, `body`, `subject?`, `callback_url?`, `list_name?`) | Import and send in one call |
| `GET /campaigns/{id}` | Progress: status, per-status counts, `percent_complete` |
| `GET /campaigns/{id}/events` | Server-Sent Events: `progress` events, then one `completed` event |
| `GET /campaigns/{id}/deliveries?status=&limit=&cursor=` | Per-recipient status, attempts and last error |
| `POST /campaigns/{id}/cancel` | Cancel the deliveries not yet sent (`409` if the campaign has already finished) |
| `GET /health`, `GET /ready` | Liveness; readiness (`ok` / `degraded` / `unavailable`) |

**Known limitations:**
- Sending is at-least-once. If the process dies after the provider accepted a message but before the result was saved, that message is retried, so the recipient can get it twice.
- `callback_url` can point anywhere. In production, restrict webhook destinations to prevent server-side request forgery (SSRF).

## 9. Development

```bash
uv run pytest                                   # all tests (~5s); never sends real email
uv run pytest tests/unit -q                     # unit tests only
uv run pytest -k suppression                    # by keyword
uv run pytest tests/integration/test_degradation.py::test_failed_probe_reopens_circuit
uv run ruff check . && uv run ruff format --check .
uv run mypy                                     # strict type check
```
