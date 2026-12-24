# Tomato Live Backend

Production-oriented food delivery dispatch and live tracking backend for the Accio India AI Open hackathon.

- Mandatory hackathon requirements: [docs/requirements.md](docs/requirements.md)
- System architecture overview (diagrams, data model, concurrency, trade-offs): [ARCHITECTURE.md](ARCHITECTURE.md)
- Detailed phase-by-phase architecture notes: [docs/architecture.md](docs/architecture.md)
- Measured benchmark results: [docs/benchmarks.md](docs/benchmarks.md)
- Azure production deployment guide: [deploy/README.md](deploy/README.md)

## Live Production Deployment (Phase 10)

| Service | Public URL |
| --- | --- |
| **Live Operations Dashboard (Vercel Free Plan)** | https://tomato-live-two.vercel.app |
| **Evaluation Backend API (root, all mandatory routes)** | https://tomato-live-arrow.centralindia.cloudapp.azure.com |
| **Swagger / OpenAPI Docs** | https://tomato-live-arrow.centralindia.cloudapp.azure.com/docs |
| **Service Discovery Root (`GET /`)** | https://tomato-live-arrow.centralindia.cloudapp.azure.com/ |
| **Demo Backend (allowlisted `/demo/*` only)** | https://tomato-live-arrow.centralindia.cloudapp.azure.com/demo |

### Deployment Architecture

- **Azure for Students Linux VM (`centralindia`, Zone 1):** Ubuntu Server 24.04 LTS x86-64, `Standard_B2als_v2` (2 vCPU, 4 GiB RAM), 32 GiB Standard SSD (`E4`), Static Standard Public IPv4 (`98.70.41.92`, DNS label `tomato-live-arrow`), 2 GiB swap cushion, UFW + Azure NSG (`80/tcp`, `443/tcp`, `443/udp`, SSH `22/tcp` restricted to trusted IP `/32`; **no public DB, Redis, or app ports**).
- **Caddy 2.9 Reverse Proxy (`tomato-proxy`):** Automatic Let's Encrypt **TLSv1.3**, HSTS + security headers, `2MB` request-body limit, rotated JSON logs, and `flush_interval -1` on SSE routes. Fixed internal IP `172.30.0.10` trusted by Uvicorn `--proxy-headers`.
- **Two Logically Isolated Backend Stacks:**
  - `tomato-eval` (`eval_internal`): FastAPI + dispatch worker + PostgreSQL 16 + Redis 7. `ENABLE_EVAL_ENDPOINTS=true`, `ENABLE_DEMO_ENDPOINTS=false`, `PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test`, nearest-rider baseline (`batching=false`, `surge=false`), distributed rate limiting enabled.
  - `tomato-demo` (`demo_internal`): Separate FastAPI + worker + PostgreSQL 16 + Redis 7 + independent JWT/webhook secrets. Exposed **only** via Caddy `/demo/{health,health/ready,api/demo/*}` allowlist (`/demo/api/eval/*`, `/demo/api/payments/*`, `/demo/api/orders/*`, `/demo/api/auth/*` return `404`). Route batching and surge priority enabled; publicly restricted to `DEMO_ALLOWED_PRESETS=quick`, `DEMO_MAX_CONCURRENT_RUNS=1`.
- **Vercel Frontend:** React/Vite SPA built from `frontend/` (`VITE_API_BASE_URL=https://tomato-live-arrow.centralindia.cloudapp.azure.com/demo`), strict non-credentialed CORS allowlist.

### Using the Live Frontend Simulation

1. Open https://tomato-live-two.vercel.app and verify the green **API Ready** indicator.
2. Click **Launch Live Simulation** (`Quick Demo`: 10 moving riders, 20 orders, accelerated timings). Larger presets (`Standard Simulation` 100×200 and `Evaluator Stress Test` 100×300) are intentionally disabled on the public demo deployment to protect evaluator resources.
3. Watch live rider markers on the Kolkata Leaflet/OSM map, KPI counters, latency histogram, dispatch activity feed, orders/riders tables, and the read-only PostgreSQL invariant audit badge.
4. Click **Inspect** on any order to open the Order Detail Drawer with authenticated SSE live tracking, lifecycle timeline, ETA approximation, and live Groq-powered AI support (`source: "groq_tool_call"`, `ai_used: true`, with deterministic fallback if the provider is unavailable).

### Verified Live Groq Tool Calling (Production HTTPS)

Verified with minimal live API calls (1 eval + 1 demo, zero key exposure):

- **Evaluation (`POST /api/support/ask`, `578.0 ms`):** `PLACED` / `PAYMENT_PENDING` order → `ai_used: true`, `source: "groq_tool_call"`, `delay_detected: false`, `delay_reason: "PAYMENT_PENDING"`, `eta_seconds: null`, grounded answer with no invented ETA or delivery status.
- **Demo (`POST /demo/api/demo/runs/{run_id}/orders/{order_id}/support`, `609.0 ms`):** `DELIVERED` order (run completed `20/20`, `0` violations) → `ai_used: true`, `source: "groq_tool_call"`, `delay_detected: false`, `delay_reason: "DELIVERED"`, `eta_seconds: 0`, grounded answer.
- **Deterministic fallback:** Previously verified live when `GROQ_API_KEY` was blank (`ai_used: false`, `source: "deterministic_fallback"`) and continuously covered by mocked-failure unit tests.

### Consecutive Demo Verification & Cleanup

- On run exit (`completed`, `failed`, or `cancelled`), after all rider movement/ping tasks stop, `DemoController` removes **only that run's riders** from Redis (`ZREM riders:geo`, `DEL rider:{id}:online rider:{id}:location`) and cancels any orphaned open offers/dispatch jobs belonging to that run (preserving all historical order, payment, and audit records).
- Verified with two immediately consecutive Quick Demo runs (zero delay between them) over public HTTPS:
  - **Run 1 (`e055305147ce`):** `11.41 s`, `20/20` delivered, `p50=528.2 ms`, `p95=3043.2 ms`, `0` violations, `online_riders_after=0`
  - **Run 2 (`7f16a95608b9`):** `11.83 s`, `20/20` delivered, `p50=377.9 ms`, `p95=2925.8 ms`, `expired=0`, `0` violations, `online_riders_after=0`

### Measured Cloud Stress Benchmark (`Standard_B2als_v2`, Isolated `tomato-bench-cloud`)

*Synthetic load benchmark — separate from local laptop benchmarks in [docs/benchmarks.md](docs/benchmarks.md) and distinct from organic production traffic. Executed on an ephemeral isolated Compose stack (`127.0.0.1:8009`, auto-removed with `down -v`; zero impact on `tomato_eval` or `tomato_demo`):*

- **Workload:** 100 moving riders (capacity 2), 300 orders, 10 restaurants, 200 customers, 90s arrival window, 5s location pings, baseline nearest-rider dispatch + rate limiting enabled (`run_id=87c55f915a96`).
- **Completion:** **`300 / 300` delivered in `100.08 s`** (`300/300` created, ready, assigned, and delivered within 120s).
- **Throughput / Errors:** `13,066` HTTP requests (`130.55 req/s`, `3.0 ord/s`), **`0` unexpected errors**, **`0` HTTP 429s**, **`0` expired offers**, **`0` race conflicts**.
- **Authoritative DB Latency (`n=300`):**
  - `READY → first offer`: p50 **`323.60 ms`**, p95 **`630.41 ms`**, p99 **`714.84 ms`**, max `890.31 ms`
  - `READY → assigned`: p50 **`1758.05 ms`**, p95 **`3444.11 ms`**, p99 **`4816.51 ms`**, max `5135.24 ms`
- **Client-Observed Polling Latency (`0.5s` poll interval):**
  - `READY → first observed offer`: p50 `913.05 ms`, p95 `2253.63 ms`, p99 `2808.02 ms`, max `4215.14 ms`
  - `READY → assignment`: p50 `1718.31 ms`, p95 `3444.80 ms`, p99 `4707.32 ms`, max `5435.75 ms`
- **Invariant Audits:** `9 / 9` periodic audits passed, final audit `ok=True` (**`0` violations across 10 checks**, max capacity `2/2`, `0` duplicate assignments).
- **VM Utilization (13 containers running during test):** RAM `1.4 GiB / 3.8 GiB` (`2.5 GiB` available), Swap `20 KiB / 2.0 GiB`, Disk `6.3 GiB / 30 GiB` (`21%`).

### Feature Compliance Summary

- **Mandatory M1–M7 (implemented & verified):** M1 JWT auth + RBAC + error envelope, M2 idempotent orders + state machine, M3 Redis GEO + 60s offline detection, M4 async queue-driven nearest-rider dispatch + 30s offers + zero double assignments/capacity violations, M5 SSE live tracking + ETA, M6 raw-body HMAC payment webhooks + payment-gated acceptance, M7 live Groq AI support with local tool calling + deterministic fallback.
- **Good-to-have G1–G2 (implemented):** G1 dispatch race integration tests, G2 reusable 200/300-order async simulator + read-only DB invariant auditor.
- **Bonus features (3/3 implemented):** Distributed Redis-backed rate limiting (active on both environments), route-compatible two-order batching, and surge-aware dispatch priority (both default `false` in code; enabled on the isolated public **demo** stack, disabled on **eval** for baseline nearest-rider dispatch).

### Limitations

- **Feature-flag split:** Route batching and surge-aware dispatch default to `false` and remain `false` on the evaluation backend (baseline nearest-rider dispatch); both are enabled in the isolated public demo stack (`quick` preset, max 1 concurrent run).
- **Process-local demo state:** `DemoController` lives in memory; keep `tomato-demo-api-1` at 1 replica.
- **ETA & simulation timings:** Straight-line Haversine approximations (with road factor), not traffic-aware navigation; simulation pickup/delivery delays are accelerated (benchmarks are synthetic load tests, not real-world courier traffic).

## Current Status — Final Submission Ready (All Phases Complete)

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
  - Responsive React + TypeScript + Vite + Tailwind CSS + Leaflet operations dashboard in [frontend/](frontend/) featuring Launch Live Simulation presets (`Quick Demo`, `Standard Simulation`, `Evaluator Stress Test`), live moving rider map (with automatic SVG grid fallback), searchable orders/riders tables, authenticated SSE customer live tracking, grounded AI support panel, dispatch activity feed, latency distribution chart, and system architecture page.
  - Isolated local demo Compose stack (`docker-compose.demo.yml`) exposing `http://127.0.0.1:8002` with `ENABLE_DEMO_ENDPOINTS=true` and `GROQ_API_KEY=""`.

All phases (1–10D) are complete and verified live in production, including live Groq tool calling on both the evaluation and demo endpoints.

## Local Setup & `.env.example` Configuration

1. Copy the safe environment template (`.env` is gitignored — never commit real secrets):

```bash
cp .env.example .env
```

2. Update the placeholder values in `.env`:
   - `JWT_SECRET`: generate a random secret (`openssl rand -hex 32` or Python `secrets.token_hex(32)`).
   - `PAYMENT_WEBHOOK_SECRET`: set a unique secret (use `whsec_aiopen_r2_test` **only** when `ENABLE_EVAL_ENDPOINTS=true` for automated evaluation).
   - `ENABLE_EVAL_ENDPOINTS`: set `true` locally when testing `POST /api/eval/actors` (defaults to `false`).
   - `GROQ_API_KEY`: optional — leave blank to use deterministic fallback (`source: "deterministic_fallback"`), or supply a Groq key for live tool calling (`source: "groq_tool_call"`).
   - For Docker Compose, `DATABASE_URL` and `REDIS_URL` are automatically overridden to the internal `postgres` and `redis` service hosts.

3. Build and start the stack:

```bash
docker compose config --quiet
docker compose up --build -d
docker compose ps
```

4. Verify locally at `http://localhost:8000/health`, `http://localhost:8000/health/ready`, and `http://localhost:8000/docs`.

## Test Login & Evaluation Actor Provisioning

### Standard Auth Flow (`POST /api/auth/register` & `POST /api/auth/login`)

```bash
# Register a customer (roles: CUSTOMER, RESTAURANT, RIDER, ADMIN)
curl -X POST http://localhost:8000/api/auth/register \
  -H "Content-Type: application/json" \
  -d '{"email":"demo-customer@example.com","password":"StrongPassword123!","role":"CUSTOMER"}'

# Log in to obtain a Bearer JWT access token
curl -X POST http://localhost:8000/api/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email":"demo-customer@example.com","password":"StrongPassword123!"}'
```

### Automated Evaluation Actor Provisioning (`POST /api/eval/actors`)

Requires `ENABLE_EVAL_ENDPOINTS=true` (returns `404` when disabled). Provisions synthetic riders (seeded into Redis GEO), restaurants, and customers with ready-to-use Bearer JWTs:

```bash
curl -X POST http://localhost:8000/api/eval/actors \
  -H "Content-Type: application/json" \
  -d '{
    "riders": 10,
    "restaurants": 5,
    "customers": 20,
    "near": {"lat": 22.5726, "lng": 88.3639},
    "rider_capacity": 2
  }'
```

Response returns `{"riders": [{"id": "...", "token": "...", "capacity": 2}], "restaurants": [{"id": "...", "token": "..."}], "customers": [{"id": "...", "token": "..."}]}`.

## Transparent AI Usage Log

### Runtime AI (Application Feature — `POST /api/support/ask`)

- **Provider & model:** Groq Cloud via official `AsyncGroq` SDK (`openai/gpt-oss-20b`, configurable via `GROQ_MODEL`, `max_retries=0`, `timeout=10s`).
- **Scope & grounding:** Single tool-calling request selecting the strict local `get_order_context` tool (`{"intent": "WHERE_IS_ORDER" | "WHY_LATE" | "BOTH" | "UNSUPPORTED"}`, `additionalProperties: false`). No customer emails, raw coordinates, credentials, or order UUIDs are sent to Groq.
- **Anti-hallucination guardrail:** Customer-facing answers are rendered deterministically from authoritative PostgreSQL/Redis order facts and delay classifications (`source: "groq_tool_call"`, `ai_used: true`). Missing credentials or provider failures fall back transparently (`source: "deterministic_fallback"`, `ai_used: false`).

### Development-Time AI Assistance

- **Coding & review assistant:** Google Antigravity (`agy`) assisted with architecture review, scaffolding, test authoring, refactoring, benchmarking scripts, debugging concurrency issues (including the Phase 8 PostgreSQL `FOR NO KEY UPDATE` deadlock fix and Phase 10D demo rider cleanup), React/TypeScript dashboard implementation, deployment configuration, and documentation.
- **Verification & accountability:** All application contracts, database constraints, migrations, unit/integration tests, live Azure HTTPS smoke tests, the isolated `100×300` cloud stress benchmark, browser checks, and live Groq verification were executed and verified directly against real code and infrastructure. No fabricated test or benchmark numbers are included anywhere in this repository.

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
