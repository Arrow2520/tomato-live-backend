# Tomato Live — Architecture Overview

High-level system architecture, data model, dispatch concurrency protocol, and engineering trade-offs for **Tomato Live** (Accio India AI Open 2026). For detailed phase-by-phase design notes, see [docs/architecture.md](docs/architecture.md).

---

## 1. System Architecture Diagram

```mermaid
flowchart LR
    subgraph Clients["Clients & Evaluators"]
        EVAL["Automated Evaluator / REST"]
        BROWSER["Browser (Vercel React/Vite SPA)"]
    end

    subgraph Azure["Azure Linux VM (Standard_B2als_v2, centralindia)"]
        CADDY["Caddy 2.9 Reverse Proxy\nTLSv1.3 (Let's Encrypt)\n80 / 443 only"]

        subgraph EvalStack["Evaluation Stack (eval_internal)"]
            EAPI["eval-api (FastAPI)\nRoot /* • Nearest-Rider"]
            EWK["eval-worker\nAsync Dispatch Worker"]
            EPG[("PostgreSQL 16\nAuthoritative Store")]
            ERD[("Redis 7\nGEO • Presence • Pub/Sub")]
        end

        subgraph DemoStack["Demo Stack (demo_internal)"]
            DAPI["demo-api (FastAPI)\n/demo/* Allowlist Only\nBatching + Surge On"]
            DWK["demo-worker\nAsync Dispatch Worker"]
            DPG[("PostgreSQL 16\nIsolated Demo DB")]
            DRD[("Redis 7\nIsolated Demo Redis")]
        end
    end

    GROQ["Groq Cloud API\nopenai/gpt-oss-20b\n(get_order_context tool)"]

    EVAL -- "HTTPS /*" --> CADDY
    BROWSER -- "HTTPS /demo/*" --> CADDY
    CADDY --> EAPI
    CADDY --> DAPI

    EAPI --> EPG
    EAPI --> ERD
    EWK --> EPG
    EWK --> ERD
    EAPI -. "single tool call" .-> GROQ

    DAPI --> DPG
    DAPI --> DRD
    DWK --> DPG
    DWK --> DRD
    DAPI -. "single tool call" .-> GROQ
```

- **Modular monolith + standalone worker:** HTTP handlers (`app/api/`), domain services (`app/services/`), repositories (`app/repositories/`), SQLAlchemy 2.0 ORM models (`app/models/`), and async dispatch worker (`app/workers/dispatch_worker.py`).
- **Evaluation & demo isolation:** Separate Docker internal networks, PostgreSQL volumes, Redis volumes, dispatch workers, JWT secrets, and payment webhook secrets. Only Caddy connects to `tomato_proxy` (`172.30.0.10`), and Uvicorn trusts forwarded headers strictly from `172.30.0.10`.
- **Internal demo routes blocked:** Caddy allows only `/demo/{health,health/ready,api/demo/*}` externally (`/demo/api/eval/*`, `/demo/api/payments/*`, `/demo/api/orders/*`, `/demo/api/auth/*` return `404`).

---

## 2. Data Model (PostgreSQL 16 — Authoritative Store)

```mermaid
erDiagram
    users ||--o| customer_profiles : has
    users ||--o| restaurant_profiles : has
    users ||--o| rider_profiles : has
    customer_profiles ||--o{ orders : places
    restaurant_profiles ||--o{ orders : fulfills
    rider_profiles ||--o{ orders : assigned_to
    orders ||--o{ order_status_history : tracks
    orders ||--o{ payment_events : confirms
    orders ||--|| dispatch_jobs : enqueues
    orders ||--o{ offers : generates
    rider_profiles ||--o{ offers : receives
```

| Table | Purpose & Key Integrity Constraints |
| --- | --- |
| `users` | UUID identity, email, Argon2id password hash, canonical role (`CUSTOMER`, `RESTAURANT`, `RIDER`, `ADMIN`). |
| `customer_profiles`, `restaurant_profiles`, `rider_profiles` | Shared PK/FK (`user_id → users.id`). Stores restaurant pickup coordinates and `rider_profiles.capacity`. |
| `orders` | Authoritative order state (`PLACED`, `ACCEPTED`, `READY`, `PICKED_UP`, `DELIVERED`, `CANCELLED`), `payment_status`, `NUMERIC(12,2)` `total`, pickup/delivery coordinate snapshots, optional `batch_id`/`batch_sequence`. Unique `(customer_id, idempotency_key)`. |
| `order_status_history` | Append-only audit log of legal state transitions. |
| `payment_events` | Unique `provider_event_id`, `payload_hash`, `signature_timestamp`, exact `NUMERIC(12,2)` `amount`. |
| `dispatch_jobs` | Durable PostgreSQL queue (1 row per order), `status` (`PENDING`, `PROCESSING`, `COMPLETED`, `CANCELLED`), `run_at`, `attempts`, `lease_token`, `lease_expires_at`, `last_error`. |
| `offers` | Partial unique indexes: at most **1 `PENDING` offer per order** and **1 `ACCEPTED` offer per order**. Stores `distance_km`, `expires_at`, lifecycle timestamps, and nullable batch/surge metadata with `CHECK` constraints. |

**Ephemeral Redis 7 keyspaces:**
- `riders:geo` — GEO sorted set storing `(lng, lat, rider_uuid)`.
- `rider:{id}:online` — Presence marker with TTL (`RIDER_OFFLINE_TIMEOUT_SECONDS=60`).
- `rider:{id}:location` — Latest coordinate hash + UTC `last_seen` (24h retention).
- `order:{id}:tracking` — Post-commit Pub/Sub refresh signals for SSE streams.
- `ratelimit:{scope}:{identifier}` — Atomic Lua fixed-window counters (isolated from GEO/tracking keys).

---

## 3. Dispatch Concurrency Design

1. **Decoupled HTTP & Worker:** Transitioning an order to `READY` atomically inserts a durable `dispatch_jobs` row inside the same PostgreSQL transaction. Dispatch **never** runs inside HTTP requests.
2. **Recoverable Queue Claiming:** The worker claims due jobs in a short separate transaction using `SELECT ... FROM dispatch_jobs ... FOR UPDATE SKIP LOCKED`, commits a recoverable lease (`lease_token`, `lease_expires_at`, `attempts + 1`), and releases locks before acquiring any order lock.
3. **Canonical Lock Order (Deadlock-Free):** Every mutating transaction locks at most one row per table in the exact sequence:
   ```text
   1. orders  →  2. dispatch_jobs  →  3. rider_profiles  →  4. offers
   ```
   Row locks use **`FOR NO KEY UPDATE`** (`with_for_update(key_share=True)`) to prevent PostgreSQL FK `FOR KEY SHARE` deadlocks during batched offer updates.
4. **Live Capacity Accounting:** No mutable counter column exists. Under the `rider_profiles` lock:
   ```text
   available_capacity = rider.capacity - active_assigned_orders - unexpired_pending_offers
   ```
   Unexpired pending offers reserve capacity immediately; accepting converts the reserved slot into an assignment (zero double-counting); expiry, cancellation, and delivery release capacity automatically.
5. **Database Clock Authority:** All deadline checks (offer expiration, lease recovery, retry cooldown) evaluate PostgreSQL `clock_timestamp()` **after** acquiring locks—never transaction-start `now()`.
6. **Offer Timeout & Cooldown:** Default `OFFER_EXPIRY_SECONDS=30` and `OFFER_RETRY_COOLDOWN_SECONDS=60`. Expired offers are hidden immediately by `GET /api/riders/{id}/offers` and trigger automatic reassignment to the next eligible rider.
7. **SSE Live Tracking Without Held Connections:** `GET /api/orders/{id}/track` validates JWT/ownership in a short session, subscribes to Redis Pub/Sub **before** fetching the initial snapshot, and refreshes using short-lived sessions plus 5s reconciliation and 15s heartbeats.
8. **Opt-In Bonus Policies:**
   - **Route-compatible two-order batching (`ENABLE_ROUTE_BATCHING`):** Same-restaurant `READY`-only pairing, Haversine × road-factor stop permutation, detour caps, offer-time + accept-time revalidation (`409 BATCH_INCOMPATIBLE` immediately expires stale offers for redispatch), and second-stop SSE ETA (`ESTIMATED_BATCHED`).
   - **Surge-aware dispatch (`ENABLE_SURGE_AWARE_DISPATCH`):** Bounded grid-cell demand/supply ratio boosts priority up to `SURGE_MAX_PRIORITY_BOOST=30s` (anti-starvation aging; operational priority only, no fee changes).

---

## 4. Engineering Trade-Offs

| Decision | Trade-Off Chosen | Why |
| --- | --- | --- |
| **PostgreSQL job queue** vs. Kafka/RabbitMQ | Slightly lower ceiling than dedicated brokers; single transactional boundary | Guarantees atomic `order READY + job enqueue`, zero dual-write risk, recoverable leases, and simpler ops at 50k orders/day (~0.6 ord/s avg, bursty peaks). |
| **Redis GEO + `MGET` presence** vs. PostGIS | Ephemeral location store; separate DB/Redis failure domain | High-frequency 5-second rider pings stay off PostgreSQL. Dispatch and acceptance fail closed on Redis outages. |
| **Haversine × road factor** vs. Google Maps/OSRM | Approximate straight-line ETAs and batch routes | Zero external API latency, billing, or rate limits; clearly labeled as approximate in UI and docs. |
| **Single-call Groq tool + deterministic answer** vs. free-form LLM prose | Less conversational phrasing | Eliminates hallucinated order status, rider assignments, or ETA promises while enforcing strict `{"intent": ...}` schema and zero-key deterministic fallback. |
| **Fail-open rate limiter** (Redis Lua fixed-window) | Brief boundary bursts possible; skips throttling during Redis outage | Transient Redis blip cannot block unrelated REST traffic; Postgres invariants remain authoritative. |
| **Process-local `DemoController`** | Single `demo-api` replica required | Keeps live simulator lightweight and isolated; scoped cleanup removes demo riders from Redis on exit without flushing shared keys. |
| **Dual Compose stacks on 1 Azure VM** | Shared 2 vCPU / 4 GiB host | Fits comfortably inside Azure for Students credit (`~₹2,815 INR` over 38 days, `$0` out-of-pocket) with strict network/volume/secret isolation between `eval` and `demo`. |
