# Tomato Live Backend

Production-oriented food delivery dispatch and live tracking backend for the Accio India AI Open hackathon.

- Mandatory hackathon requirements: [docs/requirements.md](docs/requirements.md)
- Architecture decisions: [docs/architecture.md](docs/architecture.md)
- Measured benchmark results: [docs/benchmarks.md](docs/benchmarks.md)

## Current Status — Phase 9 (Operations Frontend & Interactive Demo Controller)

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
- **Phase 8 opt-in bonus dispatch features (default `false`):**
  - Route-compatible two-order batching (`app/services/batching_service.py`) with Haversine + road-factor permutation evaluation, same-restaurant/READY-only safety gates, deadlock-free `FOR NO KEY UPDATE` single-order locking, immediate stale-batch expiry/redispatch, and route-aware second-stop SSE ETA (`ESTIMATED_BATCHED`).
  - Surge-aware dispatch priority (`app/services/surge_service.py`) using bounded grid-cell demand-to-supply ratios and starvation-free wait-time aging (operational priority only; no dynamic pricing or fees).
  - Alembic migration `c82da7204f51` adding lightweight nullable batch/surge metadata columns with explicit PostgreSQL `CHECK` constraints.
- **Phase 9 frontend & gated demo controller:**
  - Server-side `/api/demo/*` controller (`app/api/demo.py`, `app/services/demo_service.py`) reusing `scripts/simulator.py::SimulationEngine` directly behind `ENABLE_DEMO_ENDPOINTS=false` (returns `404` when disabled; single-instance process-local run state; run-scoped `X-Demo-Run-Token` header auth; zero exposed actor JWTs or secrets).
  - Explicit non-wildcard CORS allowlist (`CORS_ALLOW_ORIGINS`).
  - Responsive React + TypeScript + Vite + Tailwind CSS + Leaflet operations dashboard in [frontend/](file:///D:/Arko_Work/tomato-live-backend/frontend) featuring Launch Live Simulation presets (`Quick Demo`, `Standard Simulation`, `Evaluator Stress Test`), live moving rider map (with automatic SVG grid fallback), searchable orders/riders tables, authenticated SSE customer live tracking, grounded AI support panel, dispatch activity feed, latency distribution chart, and system architecture page.
  - Isolated local demo Compose stack (`docker-compose.demo.yml`) exposing `http://127.0.0.1:8002` with `ENABLE_DEMO_ENDPOINTS=true` and `GROQ_API_KEY=""`.

Not yet implemented / deferred:

- Live Groq provider verification (awaiting separate authorization; automated tests use mocked Groq clients).
- Phase 10 cloud deployment (Vercel frontend + managed Postgres/Redis + containerized API/worker).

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
| `ENABLE_ROUTE_BATCHING` | `false` | Opt-in conservative two-order route batching |
| `BATCH_REQUIRE_SAME_RESTAURANT` | `true` | Restrict batches to the same restaurant pickup |
| `BATCH_MAX_PICKUP_DISTANCE_KM` | `0.2` | Max pickup separation when same-restaurant is relaxed |
| `BATCH_MAX_DROPOFF_DISTANCE_KM` | `2.0` | Max dropoff separation between paired orders |
| `BATCH_MAX_EXTRA_DISTANCE_KM` | `1.5` | Max extra road distance imposed on existing order |
| `BATCH_MAX_DETOUR_RATIO` | `1.35` | Max detour ratio imposed on existing order |
| `ENABLE_SURGE_AWARE_DISPATCH` | `false` | Opt-in demand-to-supply operational priority scheduling |
| `SURGE_DEMAND_SUPPLY_THRESHOLD` | `1.5` | Local demand/supply ratio threshold for priority boost |
| `SURGE_MAX_PRIORITY_BOOST` | `30.0` | Max bounded priority boost in seconds (anti-starvation) |
| `SURGE_GRID_SIZE_DEG` | `0.01` | Coarse grid cell size (~1.1 km latitude) |
| `SURGE_MAX_BATCH_LOOKAHEAD` | `64` | Max due dispatch jobs scored per claim cycle |
| `CORS_ALLOW_ORIGINS` | `http://localhost:5173,http://127.0.0.1:5173` | Explicit comma-separated CORS allowlist (no wildcard) |
| `ENABLE_DEMO_ENDPOINTS` | `false` | Gate interactive `/api/demo/*` controller (`404` when false) |
| `DEMO_TARGET_BASE_URL` | `http://127.0.0.1:8000` | Server-side loopback URL used by `SimulationEngine` |
| `DEMO_MAX_CONCURRENT_RUNS` | `1` | Max active demo simulations per controller instance |
| `DEMO_MAX_RIDERS` | `100` | Hard upper bound on demo riders |
| `DEMO_MAX_ORDERS` | `300` | Hard upper bound on demo orders |
| `DEMO_MAX_DURATION_SECONDS` | `300` | Hard cap on demo run timeout |
| `DEMO_RUN_RETENTION_SECONDS` | `1800` | Retention window for finished demo metadata |
| `DEMO_ALLOWED_PRESETS` | `quick,standard,stress` | Allowed presets (`quick`, `standard`, `stress`) |

## Frontend Demo Dashboard (`frontend/`)

Requires Node.js LTS (tested with `v26.15.1` / `npm 11.21.3`).

```powershell
# 1. Start the isolated demo backend (does NOT touch dev/eval data or .env)
docker compose -p tomato-demo -f docker-compose.demo.yml up --build -d

# 2. Start the frontend dev server (in frontend/)
cd frontend
npm install
npm run dev
# Open http://localhost:5173
```

Set `VITE_API_BASE_URL` in `frontend/.env` (defaults to `http://127.0.0.1:8002`). **Never place secrets in `VITE_*` variables.**

Simulation presets:
- **Quick Demo (default):** 10 riders, 20 orders, accelerated progression.
- **Standard Simulation:** 100 riders, 200 orders, 5-second location pings.
- **Evaluator Stress Test:** 100 riders, 300 orders targeting the 120-second window.

Security & deployment notes:
- Demo controller state is **process-local**—deploy as a **single API replica** when `ENABLE_DEMO_ENDPOINTS=true`.
- Keep the public demo deployment on an **isolated database/Redis/worker** separate from automated evaluation workloads.
- Run-access tokens are passed strictly in `X-Demo-Run-Token` headers (never URL query params) and never logged.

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
