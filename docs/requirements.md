# Tomato Live — Project Requirements (Source of Truth)

This document captures the mandatory hackathon requirements for **Tomato Live** (Accio India AI Open). It serves as the authoritative contract for all implementation phases.

> **Status:** Submission-ready. Mandatory M1–M7, good-to-have G1–G2, all three bonus features, isolated Azure HTTPS deployment, Vercel frontend, isolated `100×300` cloud stress benchmark (`300/300` in `100.08 s`, `0` violations), consecutive demo cleanup, and live Groq tool calling are all implemented and verified.

---

## 1. Functional Requirements

1. **JWT Authentication & RBAC**
   - JWT-based authentication supporting four roles: `customer`, `restaurant`, `rider`, and `admin`.
   - Protected endpoints must enforce role-appropriate authorization.

2. **Idempotent Order Creation**
   - Order creation requires an `Idempotency-Key` header.
   - Replaying the same request with the same key must return the original order without creating duplicates.
   - Order JSON responses must include `id`, `status`, and `total`.

3. **Order State Machine**
   - Primary lifecycle: `PLACED` → `ACCEPTED` → `READY` → `PICKED_UP` → `DELIVERED`.
   - Cancellation rules must be explicitly documented and enforced per state (disallowing invalid transitions once an order has progressed past cancellable states).
   - Transition validation must be concurrency-safe and persisted in PostgreSQL.

4. **Payment-Gated Restaurant Acceptance**
   - A restaurant may only accept an order (`PLACED` → `ACCEPTED`) after payment has succeeded.

5. **Rider Location Ingestion & Presence**
   - Store rider coordinates in **Redis GEO** with expected 5-second location pings.
   - Detect offline riders after a 60-second timeout (`RIDER_OFFLINE_TIMEOUT_SECONDS=60`).

6. **Asynchronous Queue-Driven Dispatch**
   - Dispatch must **never** run inside the HTTP request lifecycle.
   - Dispatch jobs must be enqueued into a durable PostgreSQL-backed job queue using row locking (`SELECT ... FOR UPDATE SKIP LOCKED`) and recoverable job leases.
   - A dedicated asynchronous dispatch worker process (implemented in a later phase) consumes jobs from this queue.

7. **Nearest Rider Selection, Offer Expiry & Reassignment**
   - Select the nearest eligible online rider within `DISPATCH_RADIUS_KM` (default: `5.0` km) who has available capacity.
   - Dispatch offers expire after `OFFER_EXPIRY_SECONDS` (default: `30` seconds).
   - Expired or declined offers trigger automatic reassignment to the next eligible rider.

8. **Concurrency-Safe Assignment & Rider Capacity**
   - Order assignment and rider active capacity tracking must be strictly concurrency-safe using PostgreSQL transactions and locking.
   - **Zero** double assignments and **zero** rider capacity violations are allowed under concurrent load.

9. **Live Order Tracking (SSE)**
   - Stream live order status updates, rider location updates, and continuously updated ETAs via Server-Sent Events (SSE).

10. **Payment Webhook Verification & Replay Protection**
    - Verify webhook requests using HMAC-SHA256.
    - Enforce timestamp tolerance (`PAYMENT_WEBHOOK_TOLERANCE_SECONDS`, default: `300` seconds) and event ID deduplication for replay protection.

11. **AI Support Assistant (Groq LLM)**
    - Use Groq SDK function calling grounded in actual order data fetched from PostgreSQL/Redis.
    - Use deterministic delay classifications rather than ungrounded free-form guesses.

12. **Integration Tests for Dispatch Races**
    - Include automated integration tests covering concurrent order assignment attempts, double-accept races, and rider capacity enforcement.

13. **Load Simulator**
    - Provide a simulator capable of generating **200 orders** and **100 moving riders** to exercise dispatch, tracking, and concurrency guarantees.

---

## 2. Required API Endpoints

All paths below must be preserved **exactly**:

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/api/orders` | Create an order (requires `Idempotency-Key` header) |
| `POST` | `/api/orders/{id}/status` | Advance/update order status according to the state machine |
| `POST` | `/api/riders/{id}/location` | Ingest rider location ping |
| `POST` | `/api/riders/{id}/offers/{offerId}/accept` | Accept a dispatch offer |
| `GET` | `/api/orders/{id}` | Retrieve order details (includes `id`, `status`, `total`) |
| `GET` | `/api/orders/{id}/track` | SSE live order tracking and ETA stream |
| `GET` | `/api/riders/{id}/offers` | List active offers for a rider |
| `POST` | `/api/payments/webhook` | Receive signed payment lifecycle webhooks |
| `POST` | `/api/support/ask` | Grounded AI customer support endpoint |
| `POST` | `/api/eval/actors` | Provision evaluation actors (gated by `ENABLE_EVAL_ENDPOINTS`) |
| `GET` | `/docs` | OpenAPI interactive documentation |

Operational endpoints (implemented in Phase 1):

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Application liveness probe |
| `GET` | `/health/ready` | Readiness probe verifying PostgreSQL and Redis connectivity |

Bonus endpoints / capabilities implemented:

- **Phase 7:** Atomic Redis-backed distributed rate limiting on auth, order creation, rider location updates, and AI support endpoints (exempting health checks, OpenAPI docs, payment webhooks, eval actor provisioning, and rider offer polling).
- **Phase 8 (opt-in, default `false`):**
  - Route-compatible two-order batching (`ENABLE_ROUTE_BATCHING`) using Haversine + road-distance approximation, conservative same-restaurant/READY-only pairing, optimal stop sequencing, route-aware second-stop ETA (`ESTIMATED_BATCHED`), and deadlock-free offer-time/accept-time revalidation.
  - Surge-aware dispatch priority (`ENABLE_SURGE_AWARE_DISPATCH`) using bounded grid-cell demand-to-supply ratios and starvation-free wait-time aging (operational priority only; no customer fees or price changes).

---

## 3. Exact API Contracts

### 3.1 Consistent Error Envelope

All error responses must use:

```json
{
  "error": {
    "code": "ERROR_CODE",
    "message": "Human-readable error message"
  }
}
```

### 3.2 Order Response Minimum Fields

Every order JSON response must include at least:

- `id`
- `status`
- `total`

### 3.3 Evaluation Actors (`POST /api/eval/actors`)

Disabled by default (`ENABLE_EVAL_ENDPOINTS=false`).

**Request:**

```json
{
  "riders": 10,
  "restaurants": 5,
  "customers": 20,
  "near": {
    "lat": 22.5726,
    "lng": 88.3639
  },
  "rider_capacity": 2
}
```

**Response:**

```json
{
  "riders": [
    {"id": "...", "token": "...", "capacity": 2}
  ],
  "restaurants": [
    {"id": "...", "token": "..."}
  ],
  "customers": [
    {"id": "...", "token": "..."}
  ]
}
```

### 3.4 Rider Offers (`GET /api/riders/{id}/offers`)

**Response:**

```json
{
  "offers": [
    {"offer_id": "...", "order_id": "..."}
  ]
}
```

### 3.5 Payment Webhook (`POST /api/payments/webhook`)

**Request Body:**

```json
{
  "id": "...",
  "type": "payment.succeeded",
  "data": {
    "order_id": "...",
    "amount": 500
  }
}
```

**Signature Header:**

- Header name: `X-Signature`
- Format: `t=UNIX_TIMESTAMP,v1=HEX_SIGNATURE`
- Computation: `HMAC-SHA256(secret, f"{timestamp}.{raw_request_body}")` encoded as lowercase hexadecimal, where `raw_request_body` is the exact unmodified request body bytes.
- Timestamp must fall within `PAYMENT_WEBHOOK_TOLERANCE_SECONDS` (default: `300` seconds).
- **Evaluation Deployment Webhook Secret:** `whsec_aiopen_r2_test` (supplied via the `PAYMENT_WEBHOOK_SECRET` environment variable in evaluation deployment only; never hardcoded in source code or committed in `.env`).

---

## 4. Architectural & Evaluation Constraints

- **Authoritative Store:** PostgreSQL 16 is the authoritative store for orders, rider capacity, payments, assignments, and the durable dispatch job queue.
- **Ephemeral Store:** Redis 7 is used for ephemeral rider locations (GEO), presence tracking, and real-time pub/sub or tracking data.
- **No Correctness-Critical In-Memory State:** Multi-worker/restart safety must not rely on process memory.
- **Repository Visibility:** The repository must be **public**.
- **Automated Evaluation Load:** **100 riders** and **300 orders within 2 minutes**, expecting **zero double assignments** and **zero rider capacity violations**.
