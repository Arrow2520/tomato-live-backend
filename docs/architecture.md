# Tomato Live — Architecture Decisions

This document captures key architectural and security decisions made across implementation phases.

---

## Phase 1 — Foundation

- **Modular monolith + separate async worker:** HTTP API routes live in `app/api/`, business logic in `app/services/`, data access in `app/repositories/`, and ORM models in `app/models/`. The asynchronous dispatch worker will live under `app/workers/` as a separate process in a later phase.
- **Pure ASGI request ID middleware:** `RequestIDMiddleware` avoids Starlette's `BaseHTTPMiddleware` buffering so future SSE live tracking endpoints stream incrementally without interference.
- **Consistent error envelope:** All error responses (`AppError`, `RequestValidationError`, `StarletteHTTPException`, and unexpected `500` errors) emit `{"error": {"code": "...", "message": "..."}}`.
- **PostgreSQL authoritative, Redis ephemeral:** Orders, payments, assignments, rider capacity, and durable dispatch jobs live in PostgreSQL. Rider coordinates, online presence, and real-time tracking state live in Redis.

## Phase 2 — Identity, Auth, RBAC & Evaluation Actors

### Shared Primary Keys for Actor Profiles

`restaurant_profiles`, `rider_profiles`, and `customer_profiles` use `user_id` as both primary key and foreign key to `users.id` (`ON DELETE CASCADE`).

- An actor's `users.id` UUID is simultaneously their public customer, restaurant, or rider ID.
- Eliminates ID-translation mismatches between JWT `sub` claims, RBAC ownership checks, and evaluation contracts (`POST /api/eval/actors`).

### Canonical Role Representation

`UserRole` uses uppercase string values across PostgreSQL enum (`user_role`), JWT `role` claims, and JSON API responses:

- `CUSTOMER`
- `RESTAURANT`
- `RIDER`
- `ADMIN`

### No Persistent Rider Capacity Counter or Live Coordinates in PostgreSQL

- `rider_profiles` stores only immutable/configured `capacity` (positive integer).
- Active load / remaining capacity will be computed authoritatively from active assignment and pending offer rows inside PostgreSQL transactions during the dispatch phase—never from a mutable counter that can drift under concurrency.
- Live rider coordinates and online presence are never written repeatedly to PostgreSQL; they live in Redis.

### Password Hashing & JWT Verification

- Passwords are hashed with **Argon2id** via `argon2-cffi`, executed off the asyncio event loop (`anyio.to_thread.run_sync`).
- Access tokens use **PyJWT** with explicit algorithm restriction (`HS256` only), required claims (`sub`, `role`, `iat`, `exp`), and signature/expiry verification.
- `get_current_user` always re-checks the authoritative PostgreSQL `users` record to confirm existence, `is_active = true`, and role agreement with the token claim.
- Production mode (`APP_ENV=production`) fails fast on startup if `JWT_SECRET` is a known placeholder or shorter than 32 characters, or if `PAYMENT_WEBHOOK_SECRET` is a default placeholder.

### Environment Variable Precedence

1. Explicit `Settings(...)` kwargs (used in isolated tests)
2. Process environment variables
3. Local gitignored `.env` file
4. Defaults in `app/config.py`

In `docker-compose.yml`, the `api` service intentionally loads application settings from `.env` via `env_file` (with `required: false`) and only overrides `DATABASE_URL` and `REDIS_URL` for container-network DNS (`postgres`, `redis`). This avoids silently overriding `.env` secrets with stale ambient host shell variables such as `JWT_SECRET`.

### Evaluation Actor Provisioning & Non-Atomicity Across Stores

- `POST /api/eval/actors` is gated behind `ENABLE_EVAL_ENDPOINTS=true` and returns HTTP `404` when disabled.
- When enabled, it requires no pre-existing token (intentional exception for automated evaluation), never creates `ADMIN` accounts, and stores `password_hash = NULL` so evaluation accounts cannot use password login.
- PostgreSQL and Redis do **not** share a distributed atomic transaction. Provisioning flushes actors inside a PostgreSQL transaction, batch-seeds Redis rider locations via a `MULTI`/`EXEC` pipeline, and then commits PostgreSQL. If Redis seeding fails, PostgreSQL rolls back cleanly. If PostgreSQL commit fails afterward, seeded Redis keys are cleaned up on a best-effort basis.

### Redis Location Key Conventions

| Key Pattern | Type | Order / Fields | TTL / Retention |
| --- | --- | --- | --- |
| `riders:geo` | Sorted Set (GEO) | `(longitude, latitude, rider_uuid)` | Persistent index (updated/pruned by location/dispatch services) |
| `rider:{id}:online` | String | `"1"` | `RIDER_OFFLINE_TIMEOUT_SECONDS` (default `60s`) |
| `rider:{id}:location` | Hash | `lat`, `lng`, `last_seen` (UTC ISO-8601) | `86400s` (24 hours for diagnostics/recovery) |
