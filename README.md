# Tomato Live Backend

Production-oriented food delivery dispatch and live tracking backend for the Accio India AI Open hackathon.

- Mandatory hackathon requirements: [docs/requirements.md](docs/requirements.md)
- Architecture decisions: [docs/architecture.md](docs/architecture.md)

## Current Status — Phase 5 (Live SSE Tracking, Pub/Sub & ETA)

Implemented:

- **Phase 1 foundation:** FastAPI lifespan, structured JSON logging with `X-Request-ID`, pure ASGI middleware (SSE-safe, zero buffering), centralized error envelope, pooled async SQLAlchemy 2.0, async Redis client, `/health`, `/health/ready`, `/docs`, non-root `Dockerfile`.
- **Phase 2 identity & RBAC:** `users`, `restaurant_profiles`, `rider_profiles`, `customer_profiles`, Argon2id + HS256 JWT auth, reusable RBAC/ownership helpers, gated `POST /api/eval/actors`.
- **Phase 3 orders, payments & durable queue:** `orders`, `order_status_history`, `payment_events`, `dispatch_jobs`, idempotent `POST /api/orders`, `GET /api/orders/{id}`, `POST /api/orders/{id}/status`, and HMAC-SHA256 `POST /api/payments/webhook`.
- **Phase 4 dispatch & offers:** `offers` model/migration (`d2773e5645b9`), `POST /api/riders/{id}/location`, `GET /api/riders/{id}/offers`, concurrency-safe `POST /api/riders/{id}/offers/{offerId}/accept`, standalone async dispatch worker (`python -m app.workers.dispatch_worker`), and Docker Compose `migrate` + `worker` services.
- **Phase 5 live tracking & ETA:**
  - `GET /api/orders/{id}/track` (`Content-Type: text/event-stream`) with bearer JWT auth (never query params), owning-customer/admin authorization checked before streaming, and zero held DB connections across stream lifetime.
  - Reusable tracking snapshot service (`app/services/tracking_service.py`) combining authoritative PostgreSQL state with Redis location/presence (`rider_online`, `last_seen`).
  - Separately testable Haversine ETA estimation service (`app/services/eta_service.py`).
  - Post-commit Redis Pub/Sub notifications on `order:{order_id}:tracking` for payments, status updates, rider assignments, and active-order rider location pings.
  - Subscribe-before-snapshot ordering, periodic reconciliation (detects missed notifications and offline transitions), heartbeat comments, JWT expiry cutoff, clean Pub/Sub teardown on disconnect, and graceful stream closure after `DELIVERED`/`CANCELLED`.

Not yet implemented (scheduled for subsequent phases):

- Groq LLM customer support endpoint (`POST /api/support/ask`)
- Load simulator for 200 orders and 100 moving riders

## Running with Docker Compose

```bash
docker compose config --quiet
docker compose up --build -d
docker compose ps
```

Services: `postgres`, `redis`, `migrate` (one-shot `alembic upgrade head`), `api` (port `8000`), and `worker` (standalone dispatch worker).

## Phase 5 Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `ETA_AVERAGE_SPEED_KMH` | `20.0` | Average assumed rider speed for Haversine ETA |
| `ETA_ROAD_DISTANCE_FACTOR` | `1.3` | Road-to-straight-line multiplier (`>= 1.0`) |
| `ETA_PICKUP_BUFFER_SECONDS` | `120` | Pickup dwell buffer added only during `READY` |
| `SSE_HEARTBEAT_SECONDS` | `15.0` | Interval between `: heartbeat` SSE comments |
| `TRACKING_RECONCILE_INTERVAL_SECONDS` | `5.0` | Fallback snapshot reconciliation interval |

## Live Order Tracking (`GET /api/orders/{id}/track`)

- **Authorization:** Owning `CUSTOMER` or `ADMIN` only (`401`/`403`/`404` returned before streaming starts).
- **SSE Events:** `snapshot` (initial state), `payment_update`, `status_update`, `rider_assigned`, `location_update`, `auth_expired`, `tracking_unavailable`, plus `: heartbeat` comments.
- **Snapshot JSON schema:** `order_id`, `status`, `payment_status`, `rider_id`, `lat`, `lng`, `rider_online`, `last_seen`, `eta_seconds`, `eta_reason`, `updated_at`, `timestamp`.
- **Reconnection:** Historical event replay is not stored; reconnecting immediately emits the latest authoritative snapshot.
- **Offline rider:** `rider_online: false`, `eta_seconds: null`, `eta_reason: "RIDER_OFFLINE"`, while retaining last-known coordinates and `last_seen` from Redis.

### `curl` example

```bash
curl -N http://localhost:8000/api/orders/<ORDER_UUID>/track \
  -H "Authorization: Bearer <CUSTOMER_OR_ADMIN_TOKEN>"
```

### Browser `fetch` streaming example

Because native browser `EventSource` cannot send arbitrary `Authorization` headers, use `fetch` with a `ReadableStream` reader:

```javascript
async function trackOrder(orderId, token, onEvent) {
  const res = await fetch(`/api/orders/${orderId}/track`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const frames = buffer.split("\n\n");
    buffer = frames.pop();

    for (const frame of frames) {
      if (!frame || frame.startsWith(":")) continue;
      let event = "message";
      let data = "";
      for (const line of frame.split("\n")) {
        if (line.startsWith("event:")) event = line.slice(6).trim();
        else if (line.startsWith("data:")) data += line.slice(5).trim();
      }
      if (data) onEvent(event, JSON.parse(data));
    }
  }
}
```

## Testing & Linting

```bash
# Unit & mock-backed API tests
pytest -v

# Real PostgreSQL 16 + Redis 7 + live Uvicorn SSE integration tests
docker run --rm -u root --network tomato-live-backend_default \
  -v "$PWD:/workspace" -w /workspace \
  -e RUN_INTEGRATION_TESTS=1 \
  -e DATABASE_URL="postgresql+asyncpg://tomato:tomato@postgres:5432/tomato_live" \
  -e REDIS_URL="redis://redis:6379/0" \
  tomato-live-backend-api \
  sh -c "pip install --no-cache-dir --quiet 'pytest>=8.3,<9' 'pytest-asyncio>=0.24,<1' && pytest -m integration -v"

# Lint & formatting
ruff check .
ruff format --check .
```
