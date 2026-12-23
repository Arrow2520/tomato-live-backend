"""Real PostgreSQL 16 + Redis 7 integration tests for Phase 7.

Covers:
  - Atomic Redis-backed distributed rate limiting (concurrent burst, 429 envelope,
    Retry-After, independent per-user limits, reset after TTL, exempt routes,
    5s rider ping compatibility, mocked-Groq support endpoint limit).
  - Read-only PostgreSQL invariant auditor against live schema.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from redis.asyncio import Redis
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine

from app.config import Settings
from app.core.rate_limit import enforce_rate_limit, rate_limit_key
from app.core.webhook import sign_webhook_payload
from app.database import close_db, init_db
from app.main import create_app
from app.models.order import Order, PaymentEvent
from app.models.user import User
from app.redis_client import close_redis, init_redis
from app.services.location_service import remove_rider_locations

_SCRIPTS_DIR = str(Path(__file__).resolve().parents[1] / "scripts")
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from invariant_auditor import run_audit  # noqa: E402

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("RUN_INTEGRATION_TESTS") != "1",
        reason="Set RUN_INTEGRATION_TESTS=1 with live PostgreSQL and Redis to run.",
    ),
]

_WEBHOOK_SECRET = "whsec_aiopen_r2_test"


@pytest.fixture
def phase7_settings() -> Settings:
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
        jwt_secret="phase7-integration-jwt-secret-key-32-chars-min",
        enable_eval_endpoints=True,
        payment_webhook_secret=_WEBHOOK_SECRET,
        enable_rate_limiting=True,
        auth_requests_per_minute=4,
        order_creation_requests_per_minute=3,
        rider_location_requests_per_minute=3,
        support_requests_per_minute=2,
        groq_api_key=None,
    )


@pytest.fixture
async def rl_env(
    phase7_settings: Settings,
) -> AsyncIterator[tuple[httpx.AsyncClient, AsyncEngine, Redis, list[UUID], list[UUID], list[str]]]:
    app = create_app(phase7_settings)
    app.state.settings = phase7_settings
    app.state.groq_client = None
    init_db(app, phase7_settings)
    init_redis(app, phase7_settings)

    user_ids: list[UUID] = []
    rider_ids: list[UUID] = []
    rl_keys: list[str] = []
    engine: AsyncEngine = app.state.db_engine
    redis_client: Redis = app.state.redis_client

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, engine, redis_client, user_ids, rider_ids, rl_keys
    finally:
        if rl_keys:
            await redis_client.delete(*rl_keys)
        if rider_ids:
            await remove_rider_locations(redis_client, rider_ids)
        if user_ids:
            async with app.state.db_sessionmaker() as session:
                order_ids_sub = (
                    await session.execute(
                        Order.__table__.select().where(Order.customer_id.in_(user_ids))
                    )
                ).fetchall()
                order_ids = [row.id for row in order_ids_sub]
                if order_ids:
                    await session.execute(
                        delete(PaymentEvent).where(PaymentEvent.order_id.in_(order_ids))
                    )
                    await session.execute(delete(Order).where(Order.id.in_(order_ids)))
                await session.execute(delete(User).where(User.id.in_(user_ids)))
                await session.commit()
        await close_redis(app)
        await close_db(app)


async def test_distributed_rate_limiting_per_user_isolation_and_exemptions(
    rl_env: tuple[httpx.AsyncClient, AsyncEngine, Redis, list[UUID], list[UUID], list[str]],
    phase7_settings: Settings,
) -> None:
    client, _engine, redis_client, user_ids, rider_ids, rl_keys = rl_env

    # Provision actors (eval endpoint is exempt from rate limiting).
    eval_resp = await client.post(
        "/api/eval/actors",
        json={
            "riders": 2,
            "restaurants": 1,
            "customers": 2,
            "near": {"lat": 22.5726, "lng": 88.3639},
            "rider_capacity": 2,
        },
    )
    assert eval_resp.status_code == 200
    actors = eval_resp.json()
    cust1, cust2 = actors["customers"]
    rest = actors["restaurants"][0]
    rider1, rider2 = actors["riders"]

    user_ids.extend(
        UUID(a["id"]) for a in (*actors["riders"], *actors["restaurants"], *actors["customers"])
    )
    rider_ids.extend(UUID(r["id"]) for r in actors["riders"])
    rl_keys.extend(
        [
            rate_limit_key("orders", f"user:{cust1['id']}"),
            rate_limit_key("orders", f"user:{cust2['id']}"),
            rate_limit_key("location", f"user:{rider1['id']}"),
            rate_limit_key("location", f"user:{rider2['id']}"),
            rate_limit_key("support", f"user:{cust1['id']}"),
            rate_limit_key("auth", "ip:127.0.0.1"),
        ]
    )

    # Ensure clean slate for keys touched by this test.
    await redis_client.delete(*rl_keys)

    # 1. Concurrent order creation exceeding cust1's limit (3/min).
    async def _create_order(token: str, key: str) -> httpx.Response:
        return await client.post(
            "/api/orders",
            json={
                "restaurant_id": rest["id"],
                "total": 250,
                "delivery_lat": 22.58,
                "delivery_lng": 88.37,
            },
            headers={"Authorization": f"Bearer {token}", "Idempotency-Key": key},
        )

    burst = await asyncio.gather(
        *(_create_order(cust1["token"], f"rl-{uuid4().hex}-{i}") for i in range(6))
    )
    codes = sorted(r.status_code for r in burst)
    assert codes.count(201) == 3
    assert codes.count(429) == 3
    throttled = next(r for r in burst if r.status_code == 429)
    assert throttled.json()["error"]["code"] == "RATE_LIMITED"
    assert int(throttled.headers["retry-after"]) >= 1
    assert throttled.headers["x-ratelimit-limit"] == "3"
    assert throttled.headers["x-ratelimit-remaining"] == "0"

    # cust2 from the SAME IP is completely unaffected!
    c2_order = await _create_order(cust2["token"], f"rl-c2-{uuid4().hex}")
    assert c2_order.status_code == 201
    order_id = c2_order.json()["id"]

    # 2. Exempt endpoints are never throttled: health, docs, webhook, rider offers.
    for _ in range(5):
        assert (await client.get("/health")).status_code == 200
        assert (await client.get("/docs")).status_code == 200
        assert (
            await client.get(
                f"/api/riders/{rider1['id']}/offers",
                headers={"Authorization": f"Bearer {rider1['token']}"},
            )
        ).status_code == 200

    raw_wh = json.dumps(
        {
            "id": f"evt-rl-{uuid4().hex}",
            "type": "payment.succeeded",
            "data": {"order_id": order_id, "amount": 250},
        },
        separators=(",", ":"),
    ).encode("utf-8")
    sig, _ts = sign_webhook_payload(raw_wh, _WEBHOOK_SECRET)
    wh_resp = await client.post(
        "/api/payments/webhook",
        content=raw_wh,
        headers={"Content-Type": "application/json", "X-Signature": sig},
    )
    assert wh_resp.status_code == 200

    # 3. Rider location limits are independent per rider.
    for _ in range(3):
        r = await client.post(
            f"/api/riders/{rider1['id']}/location",
            json={"lat": 22.573, "lng": 88.364},
            headers={"Authorization": f"Bearer {rider1['token']}"},
        )
        assert r.status_code == 200
    r1_429 = await client.post(
        f"/api/riders/{rider1['id']}/location",
        json={"lat": 22.573, "lng": 88.364},
        headers={"Authorization": f"Bearer {rider1['token']}"},
    )
    assert r1_429.status_code == 429
    assert int(r1_429.headers["retry-after"]) >= 1

    r2_ok = await client.post(
        f"/api/riders/{rider2['id']}/location",
        json={"lat": 22.573, "lng": 88.364},
        headers={"Authorization": f"Bearer {rider2['token']}"},
    )
    assert r2_ok.status_code == 200

    # 4. Support endpoint limits per user (no live Groq call — groq_client=None).
    for _ in range(2):
        s_resp = await client.post(
            "/api/support/ask",
            json={"order_id": order_id, "question": "Where is my order?"},
            headers={"Authorization": f"Bearer {cust2['token']}"},
        )
        assert s_resp.status_code == 200
        assert s_resp.json()["ai_used"] is False
    s_429 = await client.post(
        "/api/support/ask",
        json={"order_id": order_id, "question": "Where is my order?"},
        headers={"Authorization": f"Bearer {cust2['token']}"},
    )
    assert s_429.status_code == 429
    rl_keys.append(rate_limit_key("support", f"user:{cust2['id']}"))

    # 5. Window reset verification using a 1-second window.
    reset_scope = f"resettest-{uuid4().hex[:8]}"
    rl_keys.append(rate_limit_key(reset_scope, "user:abc"))
    await enforce_rate_limit(
        redis_client,
        enabled=True,
        scope=reset_scope,
        identifier="user:abc",
        limit=1,
        window_seconds=1,
    )
    with pytest.raises(Exception) as exc_info:
        await enforce_rate_limit(
            redis_client,
            enabled=True,
            scope=reset_scope,
            identifier="user:abc",
            limit=1,
            window_seconds=1,
        )
    assert getattr(exc_info.value, "status_code", None) == 429
    await asyncio.sleep(1.15)
    await enforce_rate_limit(
        redis_client,
        enabled=True,
        scope=reset_scope,
        identifier="user:abc",
        limit=1,
        window_seconds=1,
    )

    # 6. Auth endpoint IP limit (4/min configured in phase7_settings).
    for _ in range(4):
        login_resp = await client.post(
            "/api/auth/login",
            json={"email": "nonexistent@example.com", "password": "wrong-password-123"},
        )
        assert login_resp.status_code == 401
    login_429 = await client.post(
        "/api/auth/login",
        json={"email": "nonexistent@example.com", "password": "wrong-password-123"},
    )
    assert login_429.status_code == 429
    assert login_429.json()["error"]["code"] == "RATE_LIMITED"
    assert int(login_429.headers["retry-after"]) >= 1

    # 7. Read-only invariant auditor runs cleanly against live PostgreSQL.
    report = await run_audit(
        phase7_settings.database_url,
        customer_ids=[UUID(cust1["id"]), UUID(cust2["id"])],
        rider_ids=[UUID(rider1["id"]), UUID(rider2["id"])],
    )
    assert report.ok is True
    assert report.total_violations == 0
    assert report.scoped is True
    assert len(report.checks) == 10
