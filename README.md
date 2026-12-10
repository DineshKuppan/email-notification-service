# Email Notification Service

A small bulk-email backend. A browser client uploads a CSV of email addresses and a plain-text message. The service
sends the message to every address, tracks progress for each recipient (delivered, retrying, failed, suppressed),
and notifies the client when the campaign is done.

The requirements are in [`DRAFT-PLAN-SPEC.md`](DRAFT-PLAN-SPEC.md). The design and phased roadmap are in [`PLAN.md`](PLAN.md).

**Status:** Phases 0–5 are done: CSV import, sending, retries with backoff, suppression, progress tracking, the completion webhook and graceful degradation. Phase 6 (Postgres, migrations, Docker) is next.

## API (prefix `/api/v1`)

| Endpoint | Purpose |
|---|---|
| `POST /lists` (multipart `file`, `name?`) | Import a CSV (`email` column; `name` and other columns kept). Returns counts and the rejected rows |
| `GET /lists/{id}`, `GET /lists/{id}/recipients` | List details and recipients (cursor paging) |
| `POST /campaigns` (JSON `list_id`, `body`, `subject?`, `callback_url?`; header `Idempotency-Key?`) | Queue the message for every recipient. Returns `202` |
| `POST /campaigns:send` (multipart `file`, `body`, `subject?`, `callback_url?`) | Import and send in one call |
| `GET /campaigns/{id}` | Progress: status, per-status counts, `percent_complete` |
| `GET /campaigns/{id}/events` | Server-Sent Events: `progress` events, then one `completed` event |
| `GET /campaigns/{id}/deliveries?status=FAILED` | Per-recipient status, attempts and last error |
| `POST /campaigns/{id}/cancel` | Cancel the deliveries still waiting to be sent |
| `GET /health`, `GET /ready` | Liveness; readiness (`ok` / `degraded` / `unavailable`) |

From a browser:

```js
const es = new EventSource(`/api/v1/campaigns/${id}/events`);
es.addEventListener("progress", (e) => render(JSON.parse(e.data)));
es.addEventListener("completed", (e) => { render(JSON.parse(e.data)); es.close(); });
```

Delivery statuses are `PENDING`, `SENDING`, `DELIVERED` (the provider accepted the message), `RETRYING`, `FAILED`, `SUPPRESSED` and `CANCELLED`.

**Known limitations:**
- Sending is at-least-once. If a worker dies after the provider accepted a message but before the result was saved, that message is retried, so the recipient can get it twice.
- `callback_url` can point anywhere. In production, restrict webhook destinations to prevent server-side request forgery (SSRF).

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
