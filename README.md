# Tomato Live Backend

Production-oriented food delivery dispatch and live tracking backend for the Accio India AI Open hackathon.

- Mandatory hackathon requirements: [docs/requirements.md](docs/requirements.md)
- Architecture decisions: [docs/architecture.md](docs/architecture.md)
- Measured benchmark results: [docs/benchmarks.md](docs/benchmarks.md)

## Current Status — Phase 7 (Simulator, Stress Testing, Invariant Auditor & Rate Limiting)

Implemented:

- **Phase 1 foundation:** FastAPI lifespan, structured JSON logging with `X-Request-ID`, pure ASGI middleware, consistent error envelope, pooled async SQLAlchemy 2.0, async Redis client, `/health`, `/health/ready`, `/docs`, non-root `Dockerfile`.
- **Phase 2 identity & RBAC:** `users`, `restaurant_profiles`, `rider_profiles`, `customer_profiles`, Argon2id + HS256 JWT auth, reusable RBAC/ownership helpers, gated `POST /api/eval/actors`.
- **Phase 3 orders, payments & durable queue:** `orders`, `order_status_history`, `payment_events`, `dispatch_jobs`, idempotent `POST /api/orders`, `GET /api/orders/{id}`, `POST /api/orders/{id}/status`, and HMAC-SHA256 `POST /api/payments/webhook`.
- **Phase 4 dispatch & offers:** `offers` model/migration (`d2773e5645b9`), `POST /api/riders/{id}/location`, `GET /api/riders/{id}/offers`, concurrency-safe `POST /api/riders/{id}/offers/{offerId}/accept`, standalone async dispatch worker (`python -m app.workers.dispatch_worker`), and Docker Compose `migrate` + `worker` services.
- **Phase 5 live tracking & ETA:** `GET /api/orders/{id}/track` (SSE), reusable `build_tracking_snapshot()`, Haversine ETA service, post-commit Redis Pub/Sub on `order:{order_id}:tracking`, periodic reconciliation, and zero held DB connections.
- **Phase 6 AI customer support:**
  - `POST /api/support/ask` using official `AsyncGroq` client (optional; default model `openai/gpt-oss-20b`, `max_retries=0`, `timeout=10s`, `max_completion_tokens=1024`).
  - Genuine single-call Groq local tool calling (`get_order_context`) accepting only `{"intent": "WHERE_IS_ORDER" | "WHY_LATE" | "BOTH" | "UNSUPPORTED"}` with `additionalProperties: false`.
  - Backend-enforced ownership checked before contacting Groq (releasing DB connection before external I/O) and re-verified inside `get_order_context`.
  - Deterministic delay classifier (`app/services/delay_classifier.py`) and fact-grounded answer renderer returning `facts`, `delay_reason`, `delay_detected`, `source`, `ai_used`, and `as_of`.
  - Transparent fallback (`source: "deterministic_fallback"`, `ai_used: false`) when `GROQ_API_KEY` is missing or Groq errors/times out/rate-limits/returns invalid tool calls.
- **Phase 7 simulator, auditing & rate limiting:**
  - Reusable async HTTP load simulator (`scripts/simulator.py`) with CLI wrapper, structured `SimulationResult`, progress callbacks, cancellation, optional idempotency/webhook replay injection, and periodic audit hooks.
  - Read-only single-snapshot PostgreSQL invariant auditor (`scripts/invariant_auditor.py`) checking 10 assignment, capacity, offer expiry, payment, idempotency, and lifecycle transition invariants.
  - Isolated disposable benchmark Compose stack (`docker-compose.benchmark.yml`).
  - Atomic Redis-backed distributed rate limiting (`app/core/rate_limit.py`) using Lua fixed-window counters in an isolated `ratelimit:*` key namespace.

Not yet implemented / deferred:

- Live Groq provider verification (awaiting separate authorization; automated tests use mocked Groq clients).
- Bonus route-compatible two-order batching and surge-aware dispatch.
- Frontend demo UI (`frontend/`) and cloud deployment.

## Running with Docker Compose

```bash
docker compose config --quiet
docker compose up --build -d
docker compose ps
```

## Phase 6 Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `GROQ_API_KEY` | empty (optional) | Groq API key; leave blank to use deterministic fallback |
| `GROQ_MODEL` | `openai/gpt-oss-20b` | Configurable Groq chat model |
| `GROQ_TIMEOUT_SECONDS` | `10` | External Groq API timeout in seconds |
| `GROQ_MAX_COMPLETION_TOKENS` | `1024` | Max tokens for the single tool-call response |
| `GROQ_MAX_RETRIES` | `0` | Retry count (kept at `0` to protect free-tier quota) |
| `SUPPORT_PREPARATION_DELAY_SECONDS` | `1200` | `ACCEPTED` wait threshold before `PREPARATION_DELAY` |
| `SUPPORT_DISPATCH_DELAY_SECONDS` | `120` | `READY` wait threshold for dispatch delay indicator |
| `SUPPORT_RESTAURANT_ACCEPTANCE_DELAY_SECONDS` | `300` | Paid `PLACED` wait threshold for acceptance delay |
| `ENABLE_RATE_LIMITING` | `true` | Enable atomic Redis-backed distributed rate limiting |
| `AUTH_REQUESTS_PER_MINUTE` | `60` | Auth (`register`/`login`) limit per peer IP |
| `ORDER_CREATION_REQUESTS_PER_MINUTE` | `120` | `POST /api/orders` limit per authenticated customer |
| `RIDER_LOCATION_REQUESTS_PER_MINUTE` | `120` | `POST /api/riders/{id}/location` limit per authenticated rider |
| `SUPPORT_REQUESTS_PER_MINUTE` | `30` | `POST /api/support/ask` limit per authenticated user |

## Simulator & Isolated Benchmarking

Start the isolated benchmark stack (never touches dev containers, volumes, or `.env`):

```powershell
docker compose -p tomato-bench -f docker-compose.benchmark.yml up --build -d

# 100 riders / 300 orders evaluator-scale workload with periodic read-only DB audits
.venv\Scripts\python.exe scripts\simulator.py `
  --base-url http://127.0.0.1:8001 `
  --riders 100 --orders 300 --restaurants 10 --customers 200 --rider-capacity 2 `
  --arrival-window-seconds 90 --sla-window-seconds 120 --timeout-seconds 240 `
  --ping-interval-seconds 5 --offer-poll-interval-seconds 0.5 --seed 303 `
  --audit-database-url "postgresql://bench:bench_ephemeral_password@127.0.0.1:5433/tomato_bench" `
  --audit-interval-seconds 5

# Tear down ONLY benchmark containers, network, and volumes
docker compose -p tomato-bench -f docker-compose.benchmark.yml down -v
```

See [docs/benchmarks.md](docs/benchmarks.md) for measured 200-order, 300-order, oversubscription burst, and rate-limited benchmark results.

## AI Customer Support API (`POST /api/support/ask`)

**Authorization:** Owning `CUSTOMER` or `ADMIN` only (verified before contacting Groq).

```bash
curl -X POST http://localhost:8000/api/support/ask \
  -H "Authorization: Bearer <CUSTOMER_OR_ADMIN_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{
    "order_id": "<ORDER_UUID>",
    "question": "Why is my order late?"
  }'
```

Response includes `order_id`, `answer`, `intent`, `delay_reason`, `delay_detected`, `facts` (`status`, `payment_status`, `rider_assigned`, `rider_online`, `last_seen`, `eta_seconds`, `eta_reason`, `waiting_seconds`, `pending_offer_active`, `last_dispatch_error`, `last_dispatch_updated_at`, `diagnostic_is_stale`, `delay_promise_verified`), `source` (`groq_tool_call` or `deterministic_fallback`), `ai_used`, and `as_of`.

### Enabling Live Groq Testing

Add your key to the gitignored `.env` file (never commit it):

```bash
GROQ_API_KEY=gsk_...
GROQ_MODEL=openai/gpt-oss-20b
```

Restart the API container (`docker compose up -d api`) and verify responses return `"source": "groq_tool_call"` and `"ai_used": true`.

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
