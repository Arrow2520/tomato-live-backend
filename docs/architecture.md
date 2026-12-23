# Tomato Live — Architecture Decisions

This document captures key architectural and security decisions across all implementation phases.

---

## Phase 1 — Foundation

- **Modular monolith + separate async worker:** HTTP API routes live in `app/api/`, domain logic in `app/services/`, data access in `app/repositories/`, ORM models in `app/models/`, and the standalone dispatch worker in `app/workers/`.
- **Pure ASGI request ID middleware:** `RequestIDMiddleware` avoids `BaseHTTPMiddleware` buffering so future SSE live tracking endpoints stream incrementally.
- **Consistent error envelope:** All errors return `{"error": {"code": "...", "message": "..."}}`.
- **PostgreSQL authoritative, Redis ephemeral:** Orders, payments, offers, assignments, rider capacity, and durable dispatch jobs live in PostgreSQL. Rider coordinates, online presence, and real-time tracking state live in Redis.

## Phase 2 — Identity, Auth, RBAC & Evaluation Actors

- **Shared primary keys:** `restaurant_profiles`, `rider_profiles`, and `customer_profiles` use `user_id` as both PK and FK to `users.id`.
- **Canonical roles (`StrEnum`):** `CUSTOMER`, `RESTAURANT`, `RIDER`, `ADMIN` across DB enum, JWT claims, and JSON responses.
- **Environment precedence:** explicit kwargs > process env vars > gitignored `.env` > defaults in `app/config.py`. Docker Compose `api` and `worker` load `.env` via `env_file` and override only `DATABASE_URL` and `REDIS_URL`.

## Phase 3 — Orders, Payments & Durable Dispatch Queue

- **Exact money representation:** INR decimal unit stored as `NUMERIC(12, 2)`, compared in `Decimal`, serialized as JSON numbers (`500`, `500.5`).
- **Concurrency-safe idempotency:** Customer-scoped unique `(customer_id, idempotency_key)` with atomic `INSERT ... ON CONFLICT DO NOTHING RETURNING *`.
- **State machine & payment gate:** `PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED` (plus cancellation rules and terminal `DELIVERED`/`CANCELLED`). Paid cancelled orders retain `payment_status = SUCCEEDED` (refunds out of mock scope).
- **Webhook security:** Raw-byte HMAC-SHA256 verification (`X-Signature: t=...,v1=...`), `hmac.compare_digest`, `300s` drift tolerance, `provider_event_id` replay protection. `whsec_aiopen_r2_test` is permitted in production only when `ENABLE_EVAL_ENDPOINTS=true`.

## Phase 4 — Rider Location, Dispatch Worker, Offers & Capacity

### Redis Geospatial Location & Presence

- `POST /api/riders/{id}/location` updates `riders:geo` (`(lng, lat, rider_uuid)`), `rider:{id}:online` (TTL `RIDER_OFFLINE_TIMEOUT_SECONDS`, default `60s`), and `rider:{id}:location` (`lat`, `lng`, server UTC `last_seen`, 24h retention TTL) in one Redis `MULTI`/`EXEC` pipeline.
- Riders without a valid `rider:{id}:online` key are always treated as offline even if stale coordinates remain in `riders:geo`. Stale GEO entries are never deleted opportunistically to avoid racing against concurrent location pings.
- `GEOSEARCH` returns all candidates within `DISPATCH_RADIUS_KM` (default `5.0` km) with no arbitrary result cap, followed by a single batched `MGET` for online presence.

### Authoritative Capacity Semantics

No persistent capacity counter column exists. Capacity is computed under a `rider_profiles` row lock:

```text
available_capacity = rider.capacity - active_assigned_orders - unexpired_pending_offers
```

- **Active assigned orders:** orders with `rider_id = rider.id` and `status IN ('READY', 'PICKED_UP')`.
- **Unexpired pending offers:** offers with `rider_id = rider.id`, `status = 'PENDING'`, and `expires_at > clock_timestamp()`.
- Accepting a valid pending offer converts that existing reserved slot into an active assignment (`active_orders + unexpired_pending_offers <= rider.capacity` — never double-counted).
- Cancelling an order atomically cancels its dispatch job and any `PENDING` offer; reaching `DELIVERED` or `CANCELLED` releases active capacity automatically.

### Strict PostgreSQL Locking Protocol

Every operation touching order/dispatch/rider/offer state acquires row locks in the exact same order:

1. `orders`
2. `dispatch_jobs` (when applicable)
3. `rider_profiles` (when applicable)
4. `offers` (when applicable)

- Queue claiming (`SELECT ... FROM dispatch_jobs ... FOR UPDATE SKIP LOCKED`) executes in a **separate short transaction** and commits its lease (`lease_token`, `lease_expires_at`, `attempts + 1`) **before** any order-level lock is acquired.
- All deadline checks (offer expiration, lease validity, cooldowns) use PostgreSQL `clock_timestamp()` **after** acquiring locks—never transaction-start `now()`.
- If a candidate fails capacity/cooldown rechecks under its rider lock, the transaction rolls back immediately before attempting the next candidate (never accumulating multiple rider locks in one transaction).
- When expiring an offer, the worker commits the `EXPIRED` update to release all row locks before selecting the next candidate (retaining the logical job lease for recovery safety).

### Offer Timeout, Cooldown & Reassignment

- Default offer TTL: `OFFER_EXPIRY_SECONDS=30` (measured from `clock_timestamp()` at offer creation).
- Default retry cooldown: `OFFER_RETRY_COOLDOWN_SECONDS=60` (prevents immediately re-offering an expired order to the same unresponsive rider, while preferring never-offered riders first and allowing eventual retry when no other riders exist).
- PostgreSQL partial unique indexes guarantee at most one `PENDING` offer and at most one `ACCEPTED` offer per order.
- `GET /api/riders/{id}/offers` filters `expires_at > clock_timestamp()` directly, hiding expired offers immediately even before the worker marks them `EXPIRED`.
- Repeated acceptance of an already-`ACCEPTED` offer by the legitimate assigned rider returns the order idempotently (`200`). Stale/expired offers can never overwrite a newer assignment.

### Historical Notes (Phase 4 snapshot)

- There is no `ASSIGNED` order status; assignment is represented by `order.rider_id` and `order.assigned_at` while the order stays `READY` until `PICKED_UP`.
- Going offline after assignment does not automatically reassign already-assigned or picked-up orders (it affects future offers only).
- Redis unavailability during dispatch or offer acceptance fails closed (rescheduling dispatch jobs with backoff or returning `503` on acceptance).
- PostgreSQL and Redis do not share a distributed transaction across `POST /api/eval/actors` (handled with best-effort cleanup).
- Live SSE tracking, ETA computation, and Groq AI support were deferred at the end of Phase 4 and subsequently implemented in Phases 5 and 6.

## Phase 5 — Live SSE Tracking, Redis Pub/Sub & ETA Estimation

### Zero Held Database Connections During Streaming

`GET /api/orders/{id}/track` intentionally avoids FastAPI's yield-based `get_db_session` and `get_current_user` dependencies. Instead, `authorize_tracking_stream()` validates the bearer JWT, user status/role, order existence, and ownership inside a **short-lived session that closes before `StreamingResponse` starts**. Every subsequent snapshot refresh/reconciliation opens and closes its own short-lived session.

### Subscribe-Before-Snapshot Ordering

1. Subscribe to Redis Pub/Sub channel `order:{order_id}:tracking` **before** fetching the initial snapshot (eliminating any snapshot-to-subscription race).
2. Immediately emit `event: snapshot`.
3. Refresh the trusted snapshot from PostgreSQL + Redis on every Pub/Sub signal, and periodically every `TRACKING_RECONCILE_INTERVAL_SECONDS` (default `5s`) even when no signals arrive (recovering missed notifications and detecting offline rider transitions).
4. Emit `: heartbeat` comments every `SSE_HEARTBEAT_SECONDS` (default `15s`).
5. Terminate cleanly on client disconnect, JWT expiration (`event: auth_expired`), PostgreSQL outage (`event: tracking_unavailable`), or terminal status (`DELIVERED`/`CANCELLED` after emitting the final snapshot).

### Post-Commit Redis Pub/Sub Signals

- Channel naming: `order:{order_id}:tracking`.
- Published **only after PostgreSQL commit**: `payment_update`, `status_update`, `rider_assigned`.
- Rider location pings publish `location_update` only to the rider's active assigned orders (`READY`, `PICKED_UP`), never to unrelated customers or completed/cancelled orders.
- Pub/Sub payloads are minimal refresh signals—never authoritative state—and failures are logged without failing committed DB mutations or location pings.

### ETA Formula & Assumptions

Uses Haversine great-circle distance with configurable multipliers (no external routing/traffic APIs):

- `PLACED` / `ACCEPTED` → `eta_seconds=null`, `eta_reason="AWAITING_PREPARATION"`
- `READY` (unassigned) → `eta_seconds=null`, `eta_reason="AWAITING_RIDER"`
- `READY` (online assigned rider) → `round(((d(rider, pickup) + d(pickup, delivery)) * road_factor / speed_kmh) * 3600) + pickup_buffer_seconds`
- `PICKED_UP` (online assigned rider) → `round((d(rider, delivery) * road_factor / speed_kmh) * 3600)` (no pickup buffer)
- `DELIVERED` → `eta_seconds=0`, `eta_reason="DELIVERED"`
- `CANCELLED` → `eta_seconds=null`, `eta_reason="ORDER_CANCELLED"`
- Offline rider → `eta_seconds=null`, `eta_reason="RIDER_OFFLINE"` (last-known coordinates stay visible with `rider_online=false` and `last_seen`).
- Missing coordinates / Redis lookup failure → `eta_seconds=null`, `eta_reason="LOCATION_UNAVAILABLE"`.

### Historical Notes (Phase 5 snapshot)

- Redis Pub/Sub does not replay historical events; reconnecting restores the latest authoritative snapshot, and periodic reconciliation recovers missed signals.
- ETA is an approximate distance-based estimate (no live road graph or traffic).
- Groq LLM customer support and the 200-order/100-rider load simulator were deferred at the end of Phase 5 and subsequently implemented in Phases 6 and 7.

## Phase 6 — AI Customer Support (Groq Local Tool Calling)

### Single-Call Intent Selection & Deterministic Answer Rendering

`POST /api/support/ask` makes **at most one** asynchronous Groq chat completion call (default model `openai/gpt-oss-20b`, `max_retries=0`, `timeout=10s`, `max_completion_tokens=1024`) to genuinely choose the `get_order_context` tool and one intent from the strict allowlist:

- `WHERE_IS_ORDER`
- `WHY_LATE`
- `BOTH`
- `UNSUPPORTED`

The final customer-facing answer is **intentionally rendered deterministically by the application** from the authoritative `get_order_context` tool result and `classify_order_delay()` output rather than allowing free-form LLM generation to invent order status, rider assignments, or ETA promises.

### Security, Authorization & Data Minimization

- `authorize_support_request()` authenticates JWT, role (`CUSTOMER` or `ADMIN`), order existence, and ownership inside a **short-lived database session that closes before contacting Groq**.
- Only the system prompt, customer question, and minimal `get_order_context` tool schema are sent to Groq—never raw coordinates, emails, database records, order UUIDs, or credentials.
- The tool schema accepts **only** `{"intent": ...}` (`additionalProperties: false`). Arbitrary order IDs, SQL, URLs, or state-change requests are impossible regardless of model output.
- `get_order_context()` re-enforces authorization inside the tool as defense in depth and is strictly read-only.

### Delay Classification & Stale Diagnostics

- Reason codes: `PAYMENT_PENDING`, `AWAITING_RESTAURANT_ACCEPTANCE`, `RESTAURANT_PREPARING`, `PREPARATION_DELAY`, `AWAITING_RIDER`, `OFFER_PENDING`, `NO_AVAILABLE_RIDER`, `DISPATCH_UNAVAILABLE`, `RIDER_OFFLINE`, `LOCATION_UNAVAILABLE`, `DELIVERY_IN_PROGRESS`, `DELIVERED`, `CANCELLED`, `UNKNOWN`.
- Thresholds: acceptance delay `300s`, preparation delay `1200s`, dispatch delay `120s`.
- Because orders do not store a promised delivery deadline, `facts.delay_promise_verified` is always `false`, distinguishing operational wait-time indicators from confirmed missed promises.
- Dispatch diagnostics older than `300s` are flagged `diagnostic_is_stale=true` and never presented as current unavailability.

### Graceful Deterministic Fallback

When `GROQ_API_KEY` is missing or Groq times out, rate-limits, errors, or returns an unexpected tool/malformed arguments, the endpoint transparently runs a local deterministic intent classifier and the exact same authoritative `get_order_context` tool, returning:

- `source: "deterministic_fallback"`
- `ai_used: false`

`ai_used: true` and `source: "groq_tool_call"` are returned **only** when a real Groq response produced a schema-valid `get_order_context` tool call.

### Historical Notes (Phase 6 snapshot)

- No promised delivery deadline column exists yet, so delays reflect operational wait-time thresholds rather than SLA breaches.
- No `paid_at` column exists on `orders`; `PLACED` paid wait time approximates using `max(created_at, updated_at)`.
- Live Groq API verification remains deferred until explicitly authorized with a live `GROQ_API_KEY` in the gitignored `.env` file.
- The 200-order / 100-rider load simulator was deferred at the end of Phase 6 and subsequently implemented in Phase 7.

## Phase 7 — Simulator, Invariant Auditing & Distributed Rate Limiting

### Reusable Asynchronous Simulator (`scripts/simulator.py`)

- Self-contained (`asyncio` + `httpx`, stdlib only) so it can exercise either a local isolated Compose stack or a deployed backend without importing `app.*` or touching PostgreSQL/Redis directly.
- Exposes reusable `SimulationConfig`, `SimulationEngine`, `SimulationEvent`, `SimulationResult`, and `run_simulation()` primitives with optional `progress_callback`, `audit_hook`, and `cancel_event` so a future backend simulation controller (Phase 9) can invoke the exact same engine.
- Uses one shared `httpx.AsyncClient` with bounded concurrency, reproducible seeded arrival offsets, exact raw-byte HMAC-SHA256 webhook signing, safe read-before-retry reconciliation on uncertain non-idempotent transitions, optional duplicate order/webhook replay injection, and clean task cancellation.
- Reports both client-observed polling latencies (`READY->first observed offer` includes `offer_poll_interval_seconds`) and, when `--audit-database-url` is provided, authoritative DB-side `offers.created_at - orders.ready_at` and `orders.assigned_at - orders.ready_at` percentiles.

### Read-Only Invariant Auditor (`scripts/invariant_auditor.py`)

- Executes 10 invariant checks inside a single `REPEATABLE READ READ ONLY` PostgreSQL snapshot transaction so concurrent workers and offer acceptances cannot trigger cross-query snapshot skew.
- Checks: multiple pending/accepted offers per order, active assigned orders without accepted offers, offers accepted at/after expiry, rider capacity usage (`active_orders + unexpired_pending_offers` vs `capacity` at `statement_timestamp()`), READY unassigned orders without recoverable dispatch jobs, duplicate `(customer_id, idempotency_key)`, duplicate `provider_event_id`, accepted/progressed orders without succeeded payment, and illegal `order_status_history` chains.
- Supports scoped periodic auditing during load runs and final auditing on completion without ever mutating database records.

### Redis-Backed Distributed Rate Limiting (`app/core/rate_limit.py`)

- Uses an atomic Redis Lua fixed-window script (`INCR` + `PEXPIRE` on creation + `PTTL` self-healing) safe across multiple API replicas.
- Keys live in the isolated `ratelimit:{scope}:{identifier}` namespace, completely separate from `riders:geo`, `rider:{id}:*`, and `order:{id}:tracking`.
- Limits:
  - `POST /api/auth/register`, `POST /api/auth/login`: `AUTH_REQUESTS_PER_MINUTE` (default `60`) per `request.client.host` (never blindly trusting spoofable `X-Forwarded-For` headers).
  - `POST /api/orders`: `ORDER_CREATION_REQUESTS_PER_MINUTE` (default `120`) per verified `current_user.id`.
  - `POST /api/riders/{id}/location`: `RIDER_LOCATION_REQUESTS_PER_MINUTE` (default `120`) per verified `current_user.id`.
  - `POST /api/support/ask`: `SUPPORT_REQUESTS_PER_MINUTE` (default `30`) per verified `user_id` (checked after `authorize_support_request()` and before contacting Groq).
- Exempt routes: `/health`, `/health/ready`, `/docs`, `/redoc`, `/openapi.json`, `POST /api/payments/webhook`, `POST /api/eval/actors`, and `GET /api/riders/{id}/offers`.
- Avoids shared IP throttling across authenticated customers and riders so automated evaluations simulating hundreds of actors from one IP never trip false-positive `429` errors.
- Returns HTTP `429` using the standard `{"error": {"code": "RATE_LIMITED", "message": "..."}}` envelope with `Retry-After` and `X-RateLimit-*` headers.
- **Redis failure behavior:** fails open with a warning log on Redis transport errors so a transient Redis outage does not block API traffic. Authoritative PostgreSQL locking, idempotency, and payment verification remain enforced, and dispatch/offer acceptance continue to fail closed on Redis outages.
- **Known limitation:** Fixed-window counters can permit brief boundary bursts across adjacent minute boundaries; sliding-window or token-bucket algorithms can be substituted later if stricter smoothing is required. Reverse-proxy deployments must configure trusted proxy headers at the ASGI layer (e.g., Uvicorn `--proxy-headers` with explicit `--forwarded-allow-ips`).

## Phase 8 — Route-Compatible Two-Order Batching & Surge-Aware Dispatch

Both features are strictly **opt-in** (`ENABLE_ROUTE_BATCHING=false`, `ENABLE_SURGE_AWARE_DISPATCH=false`) so default nearest-available-rider dispatch remains unchanged unless explicitly enabled.

### Conservative Two-Order Batching Policy (`app/services/batching_service.py`)

When `ENABLE_ROUTE_BATCHING=true` and an eligible candidate rider already holds `1` active/reserved order (and has `capacity >= 2`), the worker evaluates route compatibility instead of blindly assigning a second order:

- **Eligibility gates:** Rider `capacity >= 2`, total load `< 2` (never a 3-order batch), existing order still `READY` (not yet `PICKED_UP`), existing order not already batched (unless accepting the exact paired second half of an already-formed batch), same restaurant by default (`BATCH_REQUIRE_SAME_RESTAURANT=true`), pickup distance `<= BATCH_MAX_PICKUP_DISTANCE_KM` (`0.2 km`), dropoff distance `<= BATCH_MAX_DROPOFF_DISTANCE_KM` (`2.0 km`).
- **Permutation evaluation:** Evaluates both dropoff orders (`existing → candidate` and `candidate → existing`) using `haversine_km * eta_road_distance_factor` (zero external mapping APIs). Selects the shorter combined route (ties favor the existing order for fairness).
- **Detour bounds:** Rejects batches where extra distance imposed on the existing order exceeds `BATCH_MAX_EXTRA_DISTANCE_KM` (`1.5 km`) or detour ratio exceeds `BATCH_MAX_DETOUR_RATIO` (`1.35`).
- **No artificial hold:** Solo dispatchable orders are never delayed to wait for a batching partner.
- **Metadata persistence (Alembic `c82da7204f51`):** Lightweight nullable columns on `orders` (`batch_id`, `batch_sequence`) and `offers` (`is_batched`, `batched_with_order_id`, `batch_sequence`, `batch_existing_sequence`, `estimated_route_km`, `estimated_detour_km`, `surge_ratio`, `surge_priority_boost`) with explicit PostgreSQL `CHECK` constraints and partial indexes. No unnecessary new tables.

### Deadlock-Free Concurrency & Revalidation Protocol

Every transaction preserves the exact canonical lock order and locks **at most one row per table**:

1. `orders` (target order only — never a secondary order row!)
2. `dispatch_jobs` (target order's job only)
3. `rider_profiles` (target rider only)
4. `offers` (target order's offers only)

- `order_service.transition_order_status` acquires `rider_profiles(rider_id)` strictly at position 3 during `PICKED_UP` and `CANCELLED` (when `order.rider_id` is set), serializing state changes against concurrent batch offer creation and acceptance with zero circular lock edges possible.
- `accept_rider_offer` revalidates batch compatibility under the rider lock using `get_rider_existing_batch_orders()` (unlocked read serialized by `rider_profiles`). If the partner transitioned `READY → PICKED_UP` before acceptance, acceptance is rejected with `409 BATCH_INCOMPATIBLE`. If the partner was cancelled/delivered and the rider is empty, the order safely proceeds solo.
- No secondary `orders` row is ever updated during acceptance or cancellation. Partner stop lookups read accepted batched `offers`, so cancelling one order automatically degrades the remaining order's SSE ETA back to solo `ESTIMATED`.
- **Route-aware SSE ETA:** `TrackingSnapshot` adds optional backward-compatible fields `is_batched` and `batch_sequence` (never exposing the partner customer's `order_id`). Orders scheduled as stop #2 use `estimate_batched_second_stop_eta()` (`eta_reason="ESTIMATED_BATCHED"`), accounting for the preceding active stop plus a `60s` handoff buffer.

### Surge-Aware Dispatch Scheduling (`app/services/surge_service.py`)

Operational priority ONLY—never modifies customer prices, fees, order totals, or nearest-eligible-rider selection for an individual order:

1. Bounded lookahead reads up to `SURGE_MAX_BATCH_LOOKAHEAD` (`64`) due `dispatch_jobs`.
2. Buckets pickup coordinates into coarse grid cells (`SURGE_GRID_SIZE_DEG=0.01`, ~1.1 km latitude).
3. Runs **one** bounded PostgreSQL query for local unassigned `READY` demand counts in the active bounding box.
4. Runs **one** Redis `GEOSEARCH` per distinct active cell (never per order) plus **one** batched PostgreSQL capacity check to measure online riders with remaining capacity.
5. Computes `ratio = demand / available_supply` (bounded `min(demand, 10.0)` with `zero_supply=true` when supply is `0`) and bounded priority boost `clamp((ratio - threshold) / threshold, 0, 1) * SURGE_MAX_PRIORITY_BOOST`.
6. Claims due jobs via `FOR UPDATE SKIP LOCKED` ordered by `priority_score = wait_seconds + boost` descending (ties broken by FIFO `run_at`, `created_at`, `order_id`).
- **Starvation freedom:** Because `boost <= SURGE_MAX_PRIORITY_BOOST` (default `30s`), any older order always overtakes a newer surge order once `wait_seconds > SURGE_MAX_PRIORITY_BOOST`.
- **Safe fallback:** Any Redis or DB error during surge scoring logs a warning and falls back immediately to standard FIFO claiming.

### Known Limitations (Phase 8)

- Batching uses straight-line Haversine × road factor rather than live road graphs or traffic data.
- Batching conservatively excludes already-`PICKED_UP` orders to avoid mid-trip route disruption.
- Surge scoring operates within the bounded lookahead window (`64` due jobs) rather than global fleet optimization.
- Single-city grid cells approximate local catchment areas and do not model bridges/barriers or restaurant prep times.

## Phase 9 — Demo Simulation Controller & Operations Frontend

### Server-Side Demo Controller (`app/api/demo.py`, `app/services/demo_service.py`)

- Gated independently by `ENABLE_DEMO_ENDPOINTS=false` (all `/api/demo/*` endpoints return `404` when disabled, even when `ENABLE_EVAL_ENDPOINTS=true`).
- Reuses `scripts/simulator.py::SimulationEngine` directly (packaged into the Docker image alongside `scripts/invariant_auditor.py`). Zero duplicated simulation logic exists in the frontend.
- **Process-local single-instance state:** Active and recent run snapshots live in process memory (`_MAX_RETAINED_RUNS=5`, `_MAX_EVENTS_PER_RUN=400`, pruned after `DEMO_RUN_RETENTION_SECONDS`). Deploy the demo controller as a **single API replica**; multi-replica sharing is not claimed.
- **Run isolation & secret safety:** Every `POST /api/demo/runs` mints a cryptographically random `run_token` (`secrets.token_urlsafe(32)`) returned once and validated in constant time via the `X-Demo-Run-Token` header (never accepted in URL query parameters or logged). Synthetic actor JWTs remain strictly server-side inside `SimulationEngine` and are attached only inside the run-scoped tracking SSE proxy (`GET /api/demo/runs/{run_id}/orders/{order_id}/track`) and support proxy (`POST /api/demo/runs/{run_id}/orders/{order_id}/support`).
- **CORS:** Explicit non-wildcard allowlist via `CORS_ALLOW_ORIGINS` with `allow_credentials=False`.
- **Deployment separation (Phase 10):** Run the public demo UI against an isolated demo backend/PostgreSQL/Redis/worker deployment (`docker-compose.demo.yml` locally) so synthetic demo actors never interfere with automated evaluation workloads.

### Frontend (`frontend/`)

- React 18, TypeScript, Vite, Tailwind CSS, Lucide icons, and Leaflet (with automatic interactive SVG coordinate grid fallback if external OpenStreetMap tiles fail).
- Configured exclusively via public `VITE_API_BASE_URL` (no secrets in `VITE_*` variables).
- Streams one aggregate simulation progress SSE connection (`GET /api/demo/runs/{run_id}/events`) plus one selected-order tracking SSE connection when inspecting an order drawer, both using authenticated `fetch` streaming readers with `AbortController` cleanup.
- Clearly distinguishes historical measured benchmark results (`docs/benchmarks.md`, accelerated local runs) from live simulation metrics, and displays `"Not measured"` whenever invariant audit data is unavailable.
