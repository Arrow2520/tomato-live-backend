# Tomato Live Backend

Production-oriented food delivery dispatch and live tracking backend for the Accio India AI Open hackathon.

See [docs/requirements.md](docs/requirements.md) for the mandatory hackathon requirements and exact API contracts.

## Current Status — Phase 1 (Foundation Only)

Implemented in Phase 1:

- Modular monolith project layout with async SQLAlchemy 2.0 (`asyncpg`), Redis 7 (`redis-py`), Alembic (async), FastAPI, Pydantic v2 / `pydantic-settings`, Groq SDK dependency, Pytest, and Ruff.
- FastAPI application factory with lifespan startup/shutdown hooks and OpenAPI docs at `/docs`.
- Environment-based configuration via `app/config.py` and safe `.env.example`.
- Structured JSON logging with `X-Request-ID` correlation via pure ASGI middleware.
- Centralized exception handling returning a consistent error envelope (`{"error": {"code", "message"}}`).
- Liveness (`GET /health`) and readiness (`GET /health/ready`) endpoints checking PostgreSQL and Redis connectivity.
- Async Alembic configuration connected to `app.models.Base.metadata`.
- Multi-stage non-root `Dockerfile` and `docker-compose.yml` (`api`, `postgres`, `redis`).
- Automated unit tests for health probes, request ID propagation, and error handling.

Not yet implemented (scheduled for subsequent phases):

- Database domain models and migrations
- JWT authentication and RBAC
- Order creation, idempotency, and state machine
- Payment webhook verification and replay protection
- Rider location ingestion (Redis GEO) and presence detection
- Durable PostgreSQL dispatch queue and separate async dispatch worker
- Offer acceptance, expiry, and reassignment
- SSE live tracking and ETA updates
- Groq LLM support endpoint
- Evaluation actor provisioning endpoint
- Load simulator and dispatch race integration tests

## Project Structure

```text
app/
  api/            # HTTP route handlers (health.py)
  core/           # Logging, request ID middleware, exception handlers
  models/         # SQLAlchemy DeclarativeBase (domain models added later)
  schemas/        # Shared Pydantic schemas
  repositories/   # Placeholder for future data access repositories
  services/       # Placeholder for future domain services
  workers/        # Placeholder for future async dispatch worker
  config.py       # Pydantic Settings environment configuration
  database.py     # Pooled async SQLAlchemy engine & session lifecycle
  redis_client.py # Reusable async Redis client lifecycle
  main.py         # FastAPI app factory & lifespan management
alembic/          # Async Alembic environment and migrations
docs/             # requirements.md (source of truth)
scripts/          # Placeholder for future scripts/simulator
tests/            # Pytest suite (health, request ID, error handling)
Dockerfile
docker-compose.yml
pyproject.toml
alembic.ini
.env.example
```

## Prerequisites

- **Target runtime:** Python 3.12 (used in Docker)
- **Docker & Docker Compose** (for running PostgreSQL 16, Redis 7, and the API stack)

## Configuration

Copy the example environment file before customizing values for local development:

```bash
cp .env.example .env
```

Key environment variables (see [.env.example](.env.example) for the complete list):

| Variable | Default | Description |
| --- | --- | --- |
| `APP_ENV` | `development` | Runtime environment (`development`, `staging`, `production`, `test`) |
| `DEBUG` | `false` | Enables debug logging and SQL echo |
| `DATABASE_URL` | `postgresql+asyncpg://tomato:tomato@localhost:5432/tomato_live` | Async PostgreSQL URL |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis URL |
| `JWT_SECRET` | dev placeholder | JWT signing secret (must be replaced outside local dev) |
| `JWT_ACCESS_TOKEN_EXPIRE_MINUTES` | `60` | Access token TTL in minutes |
| `ENABLE_EVAL_ENDPOINTS` | `false` | Must stay `false` outside controlled evaluation |
| `PAYMENT_WEBHOOK_SECRET` | dev placeholder | HMAC-SHA256 webhook secret |
| `PAYMENT_WEBHOOK_TOLERANCE_SECONDS` | `300` | Webhook replay timestamp tolerance |
| `DISPATCH_RADIUS_KM` | `5.0` | Rider search radius in kilometers |
| `OFFER_EXPIRY_SECONDS` | `30` | Dispatch offer timeout in seconds |
| `RIDER_OFFLINE_TIMEOUT_SECONDS` | `60` | Rider offline threshold in seconds |
| `GROQ_API_KEY` | empty (optional) | Groq API key for future AI support phase |
| `GROQ_MODEL` | `llama-3.3-70b-versatile` | Groq model name |

Never commit `.env` files, real API keys, passwords, or production secrets.

## Running with Docker Compose

Validate the Compose configuration:

```bash
docker compose config
```

Build and start API, PostgreSQL 16, and Redis 7:

```bash
docker compose up --build -d
```

Check running services and health:

```bash
docker compose ps
curl http://localhost:8000/health
curl http://localhost:8000/health/ready
```

OpenAPI documentation is available at `http://localhost:8000/docs`.

Stop services (keeping volumes):

```bash
docker compose down
```

## Running Locally (Development)

Create a virtual environment and install dependencies:

```bash
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# macOS/Linux:
source .venv/bin/activate

pip install -e ".[dev]"
```

Run the API server (requires PostgreSQL and Redis running for `/health/ready`):

```bash
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

## Alembic Migrations

Once models are added in future phases:

```bash
alembic revision --autogenerate -m "describe change"
alembic upgrade head
```

## Testing & Linting

```bash
pytest
ruff check .
ruff format --check .
```
