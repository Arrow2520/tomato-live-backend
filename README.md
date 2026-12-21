# Tomato Live Backend

Production-oriented food delivery dispatch and live tracking backend for the Accio India AI Open hackathon.

- Mandatory hackathon requirements: [docs/requirements.md](docs/requirements.md)
- Architecture decisions: [docs/architecture.md](docs/architecture.md)

## Current Status — Phase 2 (Database, Auth, RBAC & Evaluation Actors)

Implemented:

- **Phase 1 foundation:** FastAPI app factory with lifespan, structured JSON logging with `X-Request-ID` correlation, pure ASGI middleware, centralized error envelope (`{"error": {"code", "message"}}`), pooled async SQLAlchemy 2.0, async Redis client, `/health`, `/health/ready`, `/docs`, non-root `Dockerfile`, and `docker-compose.yml` (`api`, `postgres`, `redis`).
- **Database schema & Alembic migration:** `users`, `restaurant_profiles`, `rider_profiles`, and `customer_profiles` with UUID primary keys, shared profile PKs (`user_id -> users.id`), coordinate/capacity/email check constraints, and initial async Alembic migration.
- **JWT authentication & Argon2id:** `POST /api/auth/register` (`CUSTOMER` only), `POST /api/auth/login`, and `GET /api/auth/me` with `HS256` JWTs (`sub`, `role`, `iat`, `exp`), authoritative DB user/active/role checks, and `WWW-Authenticate: Bearer` headers on `401` errors.
- **Reusable RBAC & ownership helpers:** `get_current_user`, `require_roles`, and `ensure_resource_owner` supporting `CUSTOMER`, `RESTAURANT`, `RIDER`, and `ADMIN` with Swagger `BearerAuth`.
- **Evaluation actor provisioning:** `POST /api/eval/actors` (disabled by default; returns `404` unless `ENABLE_EVAL_ENDPOINTS=true`) creating bulk actors with `password_hash=NULL`, valid JWTs, and seeded Redis GEO rider locations/presence.
- **Redis location service foundation:** Pipelined seeding and key conventions (`riders:geo`, `rider:{id}:online`, `rider:{id}:location`).

Not yet implemented (scheduled for subsequent phases):

- Order management, idempotency, and state machine
- Payment webhook verification and replay protection
- Public rider location ingestion endpoint (`POST /api/riders/{id}/location`)
- Durable PostgreSQL dispatch queue and separate async dispatch worker
- Offer acceptance, expiry, and reassignment
- SSE live tracking and ETA updates
- Groq LLM support endpoint
- Load simulator and dispatch race integration tests

## Prerequisites

- **Python 3.11+** for local development (**Python 3.12** inside Docker)
- **Docker & Docker Compose** (PostgreSQL 16, Redis 7, and API stack)

## Configuration & Environment Precedence

Copy `.env.example` to `.env` (gitignored) and replace placeholder secrets:

```bash
cp .env.example .env
```

Generate a strong local JWT secret without printing it or committing it:

```bash
python -c "import secrets, pathlib; p = pathlib.Path('.env'); s = p.read_text(); p.write_text(s.replace('change-me-in-production-use-a-long-random-secret', secrets.token_urlsafe(48)))"
```

**Precedence rules (highest → lowest):**

1. Explicit `Settings(...)` keyword arguments (used in tests)
2. Process environment variables (e.g., an ambient shell `JWT_SECRET` overrides `.env` when running locally with `uvicorn` or `pytest`)
3. Local gitignored `.env` file
4. Defaults in `app/config.py`

In `docker-compose.yml`, the `api` container reads application settings from `.env` via `env_file` (`required: false`) and only overrides `DATABASE_URL` and `REDIS_URL` for container networking. This prevents stale host shell variables (like an exported `JWT_SECRET`) from silently overriding `.env` inside Docker.

> When `APP_ENV=production`, startup validation rejects default/short (`< 32` chars) `JWT_SECRET` values and default `PAYMENT_WEBHOOK_SECRET` values.

Validate Compose config **without printing interpolated secrets**:

```bash
docker compose config --quiet
```

## Running with Docker Compose

```bash
docker compose up --build -d
docker compose ps
```

Check health and OpenAPI docs:

```bash
curl http://localhost:8000/health
curl http://localhost:8000/health/ready
```

Swagger UI is available at `http://localhost:8000/docs` (click **Authorize** to use a Bearer JWT).

## Database Migrations (Alembic)

Run migrations inside the running API container (recommended when host port `5432` has another PostgreSQL instance):

```bash
docker compose exec api alembic upgrade head
docker compose exec api alembic current
```

Or locally when PostgreSQL 16 is reachable at `DATABASE_URL`:

```bash
alembic upgrade head
alembic revision --autogenerate -m "describe change"
```

## Authentication Endpoints

Role values are uppercase strings across database enums, JWT claims, and JSON responses: `CUSTOMER`, `RESTAURANT`, `RIDER`, `ADMIN`.

### Register customer (`POST /api/auth/register`)

```bash
curl -X POST http://localhost:8000/api/auth/register \
  -H "Content-Type: application/json" \
  -d '{"email": "customer@example.com", "password": "StrongPassword123!"}'
```

Extra fields such as `"role": "ADMIN"` are rejected with HTTP `422`.

### Login (`POST /api/auth/login`)

```bash
curl -X POST http://localhost:8000/api/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email": "customer@example.com", "password": "StrongPassword123!"}'
```

Response:

```json
{
  "access_token": "...",
  "token_type": "bearer"
}
```

### Current user (`GET /api/auth/me`)

```bash
curl http://localhost:8000/api/auth/me \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

## Evaluation Actors Endpoint (`POST /api/eval/actors`)

> **SECURITY WARNING:** `POST /api/eval/actors` requires no pre-existing auth token when enabled. Leave `ENABLE_EVAL_ENDPOINTS=false` everywhere except controlled automated evaluation deployments. Never enable it on public production environments.

Sample request (when `ENABLE_EVAL_ENDPOINTS=true`):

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

Returns exact JSON with `riders` (`id`, `token`, `capacity`), `restaurants` (`id`, `token`), and `customers` (`id`, `token`). Evaluation accounts have `password_hash = NULL` (cannot log in with a password) and `ADMIN` actors can never be created through this endpoint.

## Redis Location Key Conventions

| Key | Type | Contents | TTL |
| --- | --- | --- | --- |
| `riders:geo` | GEO sorted set | `(lng, lat, rider_uuid)` | Persistent |
| `rider:{id}:online` | String | `"1"` | `RIDER_OFFLINE_TIMEOUT_SECONDS` (default `60s`) |
| `rider:{id}:location` | Hash | `lat`, `lng`, `last_seen` (UTC ISO-8601) | `86400s` (24 hours) |

## Local Development, Testing & Linting

```bash
python -m venv .venv
.venv\Scripts\Activate.ps1   # macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"

# Unit & mock-backed API tests
pytest

# Real PostgreSQL 16 + Redis 7 integration tests (never uses SQLite)
RUN_INTEGRATION_TESTS=1 pytest -m integration

# Lint & formatting
ruff check .
ruff format --check .
```
