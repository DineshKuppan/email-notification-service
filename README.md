# Email Notification Service

A small bulk-email backend. A browser client uploads a CSV of email addresses and a plain-text message. The service
sends the message to every address, tracks progress for each recipient (delivered, retrying, failed, suppressed),
and notifies the client when the campaign is done.

The requirements are in [`DRAFT-PLAN-SPEC.md`](DRAFT-PLAN-SPEC.md). The design and phased roadmap are in [`PLAN.md`](PLAN.md).

**Status:** Phases 0–5 are done: CSV import, sending, retries with backoff, suppression, progress tracking, the completion webhook and graceful degradation. Phase 6 (Postgres, migrations, Docker, a separate worker process) is next.

---

## 1. Prerequisites

- **[uv](https://docs.astral.sh/uv/)** (tested with 0.6). uv installs Python 3.13 (pinned in `.python-version`) and all dependencies, so you don't need a system Python.
- `curl` for the examples below.

No database server is needed: the service uses SQLite and creates `data/email_service.db` on first start.

## 2. Install

```bash
uv sync                  # creates .venv with runtime + dev dependencies
cp .env.example .env     # optional: every setting has a default; edit .env to change them
```

## 3. Start the service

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

## 4. Send a campaign (walkthrough)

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

## 5. Configuration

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

## 6. Operating notes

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

## 7. API reference (prefix `/api/v1`)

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

## 8. Development

```bash
uv run pytest                                   # all tests (~5s); never sends real email
uv run pytest tests/unit -q                     # unit tests only
uv run pytest -k suppression                    # by keyword
uv run pytest tests/integration/test_degradation.py::test_failed_probe_reopens_circuit
uv run ruff check . && uv run ruff format --check .
uv run mypy                                     # strict type check
```
