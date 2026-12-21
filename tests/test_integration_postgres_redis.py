"""Real PostgreSQL 16 + Redis 7 integration tests for Phase 2.

Enabled only when RUN_INTEGRATION_TESTS=1 is set, using TEST_DATABASE_URL /
DATABASE_URL and TEST_REDIS_URL / REDIS_URL. SQLite is never substituted.
"""

import asyncio
import os
from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import httpx
import pytest
from redis.asyncio import Redis
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.config import Settings
from app.core.security import decode_access_token
from app.database import close_db, init_db
from app.main import create_app
from app.models.user import CustomerProfile, RiderProfile, User, UserRole
from app.redis_client import close_redis, init_redis
from app.services.location_service import (
    RIDERS_GEO_KEY,
    remove_rider_locations,
    rider_location_key,
    rider_online_key,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("RUN_INTEGRATION_TESTS") != "1",
        reason="Set RUN_INTEGRATION_TESTS=1 with live PostgreSQL and Redis to run.",
    ),
]


@pytest.fixture
def integration_settings() -> Settings:
    db_url = os.getenv(
        "TEST_DATABASE_URL",
        os.getenv("DATABASE_URL", "postgresql+asyncpg://tomato:tomato@localhost:5432/tomato_live"),
    )
    redis_url = os.getenv(
        "TEST_REDIS_URL",
        os.getenv("REDIS_URL", "redis://localhost:6379/0"),
    )
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        app_env="test",
        debug=False,
        database_url=db_url,
        redis_url=redis_url,
        jwt_secret="integration-test-jwt-secret-key-32-chars-min",
        enable_eval_endpoints=True,
        rider_offline_timeout_seconds=60,
    )


@pytest.fixture
async def live_app(
    integration_settings: Settings,
) -> AsyncIterator[tuple[httpx.AsyncClient, AsyncEngine, Redis, list[UUID], list[UUID]]]:
    app = create_app(integration_settings)
    app.state.settings = integration_settings
    init_db(app, integration_settings)
    init_redis(app, integration_settings)

    created_user_ids: list[UUID] = []
    created_rider_ids: list[UUID] = []
    engine: AsyncEngine = app.state.db_engine
    redis_client: Redis = app.state.redis_client

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, engine, redis_client, created_user_ids, created_rider_ids
    finally:
        if created_rider_ids:
            await remove_rider_locations(redis_client, created_rider_ids)
        if created_user_ids:
            async with app.state.db_sessionmaker() as session:
                await session.execute(delete(User).where(User.id.in_(created_user_ids)))
                await session.commit()
        await close_redis(app)
        await close_db(app)


async def test_register_login_me_and_duplicate_handling(
    live_app: tuple[httpx.AsyncClient, AsyncEngine, Redis, list[UUID], list[UUID]],
) -> None:
    client, engine, _redis, created_user_ids, _created_rider_ids = live_app
    email = f"cust-{uuid4().hex}@example.com"
    password = "StrongPassword123!"

    reg = await client.post(
        "/api/auth/register",
        json={"email": f"  {email.upper()}  ", "password": password},
    )
    assert reg.status_code == 201
    user_data = reg.json()
    user_id = UUID(user_data["id"])
    created_user_ids.append(user_id)

    assert user_data["email"] == email
    assert user_data["role"] == "CUSTOMER"
    assert user_data["is_active"] is True
    assert "password_hash" not in user_data

    # Verify Argon2id hash and CustomerProfile persisted in PostgreSQL.
    async with engine.connect() as conn:
        row = (
            await conn.execute(select(User.password_hash, User.role).where(User.id == user_id))
        ).one()
        assert row.password_hash is not None
        assert row.password_hash.startswith("$argon2id$")
        assert row.role == UserRole.CUSTOMER

        profile = (
            await conn.execute(
                select(CustomerProfile.user_id).where(CustomerProfile.user_id == user_id)
            )
        ).scalar_one_or_none()
        assert profile == user_id

    # Duplicate email returns 409.
    dup = await client.post("/api/auth/register", json={"email": email, "password": password})
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "EMAIL_ALREADY_EXISTS"

    # Login succeeds and returns bearer token.
    login_ok = await client.post("/api/auth/login", json={"email": email, "password": password})
    assert login_ok.status_code == 200
    token_data = login_ok.json()
    assert token_data["token_type"] == "bearer"
    token = token_data["access_token"]

    # Wrong password returns 401.
    login_bad = await client.post("/api/auth/login", json={"email": email, "password": "wrong"})
    assert login_bad.status_code == 401
    assert login_bad.headers.get("www-authenticate") == "Bearer"

    # Authenticated /api/auth/me works.
    me = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["id"] == str(user_id)

    # Deactivating user immediately blocks /api/auth/me.
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE users SET is_active = false WHERE id = :id"),
            {"id": user_id},
        )
    blocked = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert blocked.status_code == 401
    assert blocked.json()["error"]["code"] == "USER_INACTIVE"


async def test_concurrent_duplicate_registration(
    live_app: tuple[httpx.AsyncClient, AsyncEngine, Redis, list[UUID], list[UUID]],
) -> None:
    client, _engine, _redis, created_user_ids, _created_rider_ids = live_app
    email = f"race-{uuid4().hex}@example.com"
    payload = {"email": email, "password": "StrongPassword123!"}

    responses = await asyncio.gather(
        *(client.post("/api/auth/register", json=payload) for _ in range(5))
    )
    statuses = sorted(r.status_code for r in responses)
    assert statuses == [201, 409, 409, 409, 409]
    for r in responses:
        if r.status_code == 201:
            created_user_ids.append(UUID(r.json()["id"]))


async def test_eval_actors_provisions_postgres_redis_and_valid_tokens(
    live_app: tuple[httpx.AsyncClient, AsyncEngine, Redis, list[UUID], list[UUID]],
    integration_settings: Settings,
) -> None:
    client, engine, redis_client, created_user_ids, created_rider_ids = live_app
    anchor_lat, anchor_lng = 22.5726, 88.3639

    req_body = {
        "riders": 4,
        "restaurants": 2,
        "customers": 3,
        "near": {"lat": anchor_lat, "lng": anchor_lng},
        "rider_capacity": 3,
    }
    first = await client.post("/api/eval/actors", json=req_body)
    assert first.status_code == 200
    data = first.json()

    # Exact response keys, no wrapper object.
    assert set(data.keys()) == {"riders", "restaurants", "customers"}
    assert len(data["riders"]) == 4
    assert len(data["restaurants"]) == 2
    assert len(data["customers"]) == 3

    # Register all returned IDs for cleanup before asserting per-item details.
    created_user_ids.extend(
        UUID(item["id"]) for item in (*data["riders"], *data["restaurants"], *data["customers"])
    )
    created_rider_ids.extend(UUID(item["id"]) for item in data["riders"])

    for rider in data["riders"]:
        assert set(rider.keys()) == {"id", "token", "capacity"}
        rider_id = UUID(rider["id"])
        assert rider["capacity"] == 3

        claims = decode_access_token(rider["token"], integration_settings)
        assert claims.subject == rider_id
        assert claims.role == UserRole.RIDER

        # Token accepted by authenticated endpoint.
        me = await client.get(
            "/api/auth/me",
            headers={"Authorization": f"Bearer {rider['token']}"},
        )
        assert me.status_code == 200
        assert me.json()["role"] == "RIDER"

        # Redis GEO position exists near anchor coordinate in (lng, lat) order.
        pos = await redis_client.geopos(RIDERS_GEO_KEY, str(rider_id))
        assert pos and pos[0] is not None
        stored_lng, stored_lat = pos[0]
        assert abs(stored_lat - anchor_lat) < 0.05
        assert abs(stored_lng - anchor_lng) < 0.05

        # Online presence key exists with bounded TTL.
        ttl = await redis_client.ttl(rider_online_key(rider_id))
        assert 0 < ttl <= integration_settings.rider_offline_timeout_seconds

        # Latest location hash exists with lat, lng, last_seen and TTL.
        loc = await redis_client.hgetall(rider_location_key(rider_id))
        assert set(loc.keys()) == {"lat", "lng", "last_seen"}
        assert await redis_client.ttl(rider_location_key(rider_id)) > 0

        # Eval actor password_hash is NULL in PostgreSQL and cannot password-login.
        async with engine.connect() as conn:
            pw_hash = (
                await conn.execute(select(User.password_hash).where(User.id == rider_id))
            ).scalar_one()
            cap = (
                await conn.execute(
                    select(RiderProfile.capacity).where(RiderProfile.user_id == rider_id)
                )
            ).scalar_one()
        assert pw_hash is None
        assert cap == 3

        bad_login = await client.post(
            "/api/auth/login",
            json={"email": me.json()["email"], "password": "any-password"},
        )
        assert bad_login.status_code == 401

    for actor in [*data["restaurants"], *data["customers"]]:
        assert set(actor.keys()) == {"id", "token"}

    # Second call creates independent actors without removing the first batch.
    second = await client.post(
        "/api/eval/actors",
        json={
            "riders": 1,
            "restaurants": 1,
            "customers": 1,
            "near": {"lat": anchor_lat, "lng": anchor_lng},
            "rider_capacity": 2,
        },
    )
    assert second.status_code == 200
    second_data = second.json()
    new_rider_id = UUID(second_data["riders"][0]["id"])
    created_user_ids.extend(
        [
            new_rider_id,
            UUID(second_data["restaurants"][0]["id"]),
            UUID(second_data["customers"][0]["id"]),
        ]
    )
    created_rider_ids.append(new_rider_id)
    assert new_rider_id not in {UUID(r["id"]) for r in data["riders"]}

    # First rider still exists in DB.
    first_rider_id = UUID(data["riders"][0]["id"])
    async with engine.connect() as conn:
        still_there = (
            await conn.execute(select(User.id).where(User.id == first_rider_id))
        ).scalar_one_or_none()
    assert still_there == first_rider_id
