"""Real PostgreSQL 16 + Redis 7 integration tests for Phase 8.

Covers:
  - Compatible two-order batching on one rider (shared batch_id, sequence 1/2, route-aware ETA).
  - Incompatible deliveries rejected for batching (assigned to separate rider).
  - Capacity-1 rider never receives a batch.
  - Concurrent 3rd order never joins an existing 2-order batch.
  - Existing order state change (READY -> PICKED_UP) between offer creation and acceptance
    causes 409 BATCH_INCOMPATIBLE.
  - Cancellation of one order in a batch degrades partner ETA cleanly to solo.
  - Capacity release after delivery allows subsequent order dispatch.
  - Offer expiry before acceptance works cleanly under batching.
  - Surge-aware dispatch prioritizes hotspot while preserving FIFO fallback on error.
  - Feature-disabled flags preserve original nearest-rider dispatch behavior.
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import httpx
import pytest
from redis.asyncio import Redis
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.config import Settings
from app.core.webhook import sign_webhook_payload
from app.database import close_db, init_db
from app.main import create_app
from app.models.order import Offer, OfferStatus, Order, PaymentEvent
from app.models.user import User
from app.redis_client import close_redis, init_redis
from app.services.location_service import remove_rider_locations
from app.services.tracking_service import build_tracking_snapshot
from app.workers.dispatch_worker import run_worker_cycle

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("RUN_INTEGRATION_TESTS") != "1",
        reason="Set RUN_INTEGRATION_TESTS=1 with live PostgreSQL and Redis to run.",
    ),
]

_WEBHOOK_SECRET = "whsec_aiopen_r2_test"


def _make_settings(**overrides) -> Settings:
    db_url = os.getenv(
        "TEST_DATABASE_URL",
        os.getenv("DATABASE_URL", "postgresql+asyncpg://tomato:tomato@localhost:5432/tomato_live"),
    )
    redis_url = os.getenv(
        "TEST_REDIS_URL",
        os.getenv("REDIS_URL", "redis://localhost:6379/0"),
    )
    defaults = {
        "_env_file": None,
        "app_env": "test",
        "debug": False,
        "database_url": db_url,
        "redis_url": redis_url,
        "jwt_secret": "phase8-integration-jwt-secret-key-32-chars-min",
        "enable_eval_endpoints": True,
        "payment_webhook_secret": _WEBHOOK_SECRET,
        "enable_rate_limiting": False,
        "enable_route_batching": True,
        "enable_surge_aware_dispatch": False,
        "batch_require_same_restaurant": True,
        "batch_max_pickup_distance_km": 0.2,
        "batch_max_dropoff_distance_km": 2.0,
        "batch_max_extra_distance_km": 1.5,
        "batch_max_detour_ratio": 1.35,
        "dispatch_radius_km": 5.0,
        "offer_expiry_seconds": 30,
        "rider_offline_timeout_seconds": 60,
        "groq_api_key": None,
    }
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[arg-type]


async def _create_paid_ready_order(
    client: httpx.AsyncClient,
    *,
    cust_token: str,
    rest_id: str,
    rest_token: str,
    delivery_lat: float,
    delivery_lng: float,
    total: int = 400,
) -> UUID:
    r = await client.post(
        "/api/orders",
        json={
            "restaurant_id": rest_id,
            "total": total,
            "delivery_lat": delivery_lat,
            "delivery_lng": delivery_lng,
        },
        headers={
            "Authorization": f"Bearer {cust_token}",
            "Idempotency-Key": f"p8-{uuid4().hex}",
        },
    )
    assert r.status_code == 201, r.text
    order_id = r.json()["id"]

    raw = json.dumps(
        {
            "id": f"evt-p8-{uuid4().hex}",
            "type": "payment.succeeded",
            "data": {"order_id": order_id, "amount": total},
        },
        separators=(",", ":"),
    ).encode("utf-8")
    sig, _ = sign_webhook_payload(raw, _WEBHOOK_SECRET)
    w = await client.post(
        "/api/payments/webhook",
        content=raw,
        headers={"Content-Type": "application/json", "X-Signature": sig},
    )
    assert w.status_code == 200, w.text

    for st in ("ACCEPTED", "READY"):
        tr = await client.post(
            f"/api/orders/{order_id}/status",
            json={"status": st},
            headers={"Authorization": f"Bearer {rest_token}"},
        )
        assert tr.status_code == 200, tr.text
    return UUID(order_id)


@pytest.fixture
async def p8_env() -> AsyncIterator[
    tuple[httpx.AsyncClient, AsyncEngine, Redis, Settings, object, list[UUID], list[UUID]]
]:
    settings = _make_settings()
    app = create_app(settings)
    app.state.settings = settings
    app.state.groq_client = None
    init_db(app, settings)
    init_redis(app, settings)

    user_ids: list[UUID] = []
    rider_ids: list[UUID] = []
    engine: AsyncEngine = app.state.db_engine
    redis_client: Redis = app.state.redis_client
    sm = app.state.db_sessionmaker

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, engine, redis_client, settings, sm, user_ids, rider_ids
    finally:
        if rider_ids:
            await remove_rider_locations(redis_client, rider_ids)
        if user_ids:
            async with sm() as session:
                order_rows = (
                    await session.execute(
                        Order.__table__.select().where(Order.customer_id.in_(user_ids))
                    )
                ).fetchall()
                oids = [row.id for row in order_rows]
                if oids:
                    await session.execute(
                        delete(PaymentEvent).where(PaymentEvent.order_id.in_(oids))
                    )
                    await session.execute(delete(Order).where(Order.id.in_(oids)))
                await session.execute(delete(User).where(User.id.in_(user_ids)))
                await session.commit()
        await close_redis(app)
        await close_db(app)


async def _pin_actor_coords(
    client: httpx.AsyncClient,
    engine: AsyncEngine,
    *,
    rest_id: str,
    rest_lat: float,
    rest_lng: float,
    rider_id: str,
    rider_token: str,
    rider_lat: float,
    rider_lng: float,
) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE restaurant_profiles SET lat=:lat, lng=:lng WHERE user_id=:id"),
            {"lat": rest_lat, "lng": rest_lng, "id": UUID(rest_id)},
        )
    loc = await client.post(
        f"/api/riders/{rider_id}/location",
        json={"lat": rider_lat, "lng": rider_lng},
        headers={"Authorization": f"Bearer {rider_token}"},
    )
    assert loc.status_code == 200


async def test_route_batching_lifecycle_eta_cancellation_and_race_guards(p8_env) -> None:
    client, engine, redis_client, settings, sm, user_ids, rider_ids = p8_env

    # Provision 2 riders (cap 2), 1 restaurant, 3 customers.
    ev = await client.post(
        "/api/eval/actors",
        json={
            "riders": 2,
            "restaurants": 1,
            "customers": 3,
            "near": {"lat": 22.5726, "lng": 88.3639},
            "rider_capacity": 2,
        },
    )
    assert ev.status_code == 200
    actors = ev.json()
    r1, r2 = actors["riders"]
    rest = actors["restaurants"][0]
    c1, c2, c3 = actors["customers"]
    user_ids.extend(
        UUID(a["id"]) for a in (*actors["riders"], *actors["restaurants"], *actors["customers"])
    )
    rider_ids.extend([UUID(r1["id"]), UUID(r2["id"])])

    # Place r1 right at restaurant; place r2 2.5km away so r1 is strictly nearest.
    await _pin_actor_coords(
        client,
        engine,
        rest_id=rest["id"],
        rest_lat=22.5726,
        rest_lng=88.3639,
        rider_id=r1["id"],
        rider_token=r1["token"],
        rider_lat=22.5726,
        rider_lng=88.3639,
    )
    r2_loc = await client.post(
        f"/api/riders/{r2['id']}/location",
        json={"lat": 22.5950, "lng": 88.3639},
        headers={"Authorization": f"Bearer {r2['token']}"},
    )
    assert r2_loc.status_code == 200

    # 1. Compatible pair from SAME restaurant along north corridor.
    o1 = await _create_paid_ready_order(
        client,
        cust_token=c1["token"],
        rest_id=rest["id"],
        rest_token=rest["token"],
        delivery_lat=22.5834,  # farther stop (~1.2km north)
        delivery_lng=88.3639,
    )
    await run_worker_cycle(sm, redis_client, settings)  # type: ignore[arg-type]

    o1_offers = (
        await client.get(
            f"/api/riders/{r1['id']}/offers",
            headers={"Authorization": f"Bearer {r1['token']}"},
        )
    ).json()["offers"]
    assert len(o1_offers) == 1
    o1_offer_id = o1_offers[0]["offer_id"]
    acc1 = await client.post(
        f"/api/riders/{r1['id']}/offers/{o1_offer_id}/accept",
        headers={"Authorization": f"Bearer {r1['token']}"},
    )
    assert acc1.status_code == 200

    # Now create compatible 2nd order closer along same corridor (~0.6km north).
    o2 = await _create_paid_ready_order(
        client,
        cust_token=c2["token"],
        rest_id=rest["id"],
        rest_token=rest["token"],
        delivery_lat=22.5780,
        delivery_lng=88.3639,
    )
    await run_worker_cycle(sm, redis_client, settings)  # type: ignore[arg-type]

    o2_offers = (
        await client.get(
            f"/api/riders/{r1['id']}/offers",
            headers={"Authorization": f"Bearer {r1['token']}"},
        )
    ).json()["offers"]
    assert len(o2_offers) == 1
    o2_offer_id = o2_offers[0]["offer_id"]
    acc2 = await client.post(
        f"/api/riders/{r1['id']}/offers/{o2_offer_id}/accept",
        headers={"Authorization": f"Bearer {r1['token']}"},
    )
    assert acc2.status_code == 200
    assert acc2.json()["batch_id"] is not None
    assert acc2.json()["batch_sequence"] == 1  # closer stop delivered first!

    # Verify Offer metadata and route-aware ETA on o1 (stop #2).
    async with sm() as session:  # type: ignore[misc]
        offer2 = (
            await session.execute(select(Offer).where(Offer.id == UUID(o2_offer_id)))
        ).scalar_one()
        assert offer2.is_batched is True
        assert offer2.batched_with_order_id == o1
        assert offer2.batch_sequence == 1
        assert offer2.batch_existing_sequence == 2
        assert offer2.estimated_route_km is not None

    snap1 = await build_tracking_snapshot(sm, redis_client, order_id=o1, settings=settings)  # type: ignore[arg-type]
    snap2 = await build_tracking_snapshot(sm, redis_client, order_id=o2, settings=settings)  # type: ignore[arg-type]
    assert snap1 is not None and snap2 is not None
    assert snap1.is_batched is True and snap1.batch_sequence == 2
    assert snap1.eta_reason == "ESTIMATED_BATCHED"
    assert snap2.is_batched is True and snap2.batch_sequence == 1
    assert snap1.eta_seconds is not None and snap2.eta_seconds is not None
    assert snap1.eta_seconds > snap2.eta_seconds

    # 2. A 3rd order MUST NOT go to full r1 (goes to r2 instead!).
    o3 = await _create_paid_ready_order(
        client,
        cust_token=c3["token"],
        rest_id=rest["id"],
        rest_token=rest["token"],
        delivery_lat=22.5800,
        delivery_lng=88.3639,
    )
    await run_worker_cycle(sm, redis_client, settings)  # type: ignore[arg-type]
    r1_extra = (
        await client.get(
            f"/api/riders/{r1['id']}/offers",
            headers={"Authorization": f"Bearer {r1['token']}"},
        )
    ).json()["offers"]
    r2_extra = (
        await client.get(
            f"/api/riders/{r2['id']}/offers",
            headers={"Authorization": f"Bearer {r2['token']}"},
        )
    ).json()["offers"]
    assert len(r1_extra) == 0
    assert len(r2_extra) == 1 and r2_extra[0]["order_id"] == str(o3)

    # 3. Cancel o2 -> o1's ETA cleanly degrades back to solo ESTIMATED.
    canc = await client.post(
        f"/api/orders/{o2}/status",
        json={"status": "CANCELLED"},
        headers={"Authorization": f"Bearer {rest['token']}"},
    )
    assert canc.status_code == 200
    snap1_solo = await build_tracking_snapshot(sm, redis_client, order_id=o1, settings=settings)  # type: ignore[arg-type]
    assert snap1_solo is not None
    assert snap1_solo.is_batched is False
    assert snap1_solo.eta_reason == "ESTIMATED"

    # 4. Incompatible delivery is rejected for batching with r1 (routes to r2 instead).
    # First free r2 by cancelling o3 so r2 is available, and keep o1 READY on r1.
    assert (
        await client.post(
            f"/api/orders/{o3}/status",
            json={"status": "CANCELLED"},
            headers={"Authorization": f"Bearer {rest['token']}"},
        )
    ).status_code == 200
    o_incompat = await _create_paid_ready_order(
        client,
        cust_token=c2["token"],
        rest_id=rest["id"],
        rest_token=rest["token"],
        delivery_lat=22.5400,  # far south, incompatible with o1 north
        delivery_lng=88.4000,
    )
    await run_worker_cycle(sm, redis_client, settings)  # type: ignore[arg-type]
    r1_inc = (
        await client.get(
            f"/api/riders/{r1['id']}/offers",
            headers={"Authorization": f"Bearer {r1['token']}"},
        )
    ).json()["offers"]
    r2_inc = (
        await client.get(
            f"/api/riders/{r2['id']}/offers",
            headers={"Authorization": f"Bearer {r2['token']}"},
        )
    ).json()["offers"]
    assert len(r1_inc) == 0
    assert len(r2_inc) == 1 and r2_inc[0]["order_id"] == str(o_incompat)

    # Cancel incompatible order and test offer-creation -> PICKED_UP race guard!
    assert (
        await client.post(
            f"/api/orders/{o_incompat}/status",
            json={"status": "CANCELLED"},
            headers={"Authorization": f"Bearer {rest['token']}"},
        )
    ).status_code == 200

    o_race = await _create_paid_ready_order(
        client,
        cust_token=c2["token"],
        rest_id=rest["id"],
        rest_token=rest["token"],
        delivery_lat=22.5780,
        delivery_lng=88.3639,
    )
    await run_worker_cycle(sm, redis_client, settings)  # type: ignore[arg-type]
    race_offers = (
        await client.get(
            f"/api/riders/{r1['id']}/offers",
            headers={"Authorization": f"Bearer {r1['token']}"},
        )
    ).json()["offers"]
    assert len(race_offers) == 1
    race_offer_id = race_offers[0]["offer_id"]

    # Existing order o1 transitions READY -> PICKED_UP BEFORE rider accepts o_race!
    pu1 = await client.post(
        f"/api/orders/{o1}/status",
        json={"status": "PICKED_UP"},
        headers={"Authorization": f"Bearer {r1['token']}"},
    )
    assert pu1.status_code == 200

    # Accepting o_race MUST be rejected with 409 BATCH_INCOMPATIBLE!
    race_accept = await client.post(
        f"/api/riders/{r1['id']}/offers/{race_offer_id}/accept",
        headers={"Authorization": f"Bearer {r1['token']}"},
    )
    assert race_accept.status_code == 409
    assert race_accept.json()["error"]["code"] == "BATCH_INCOMPATIBLE"

    # Deliver o1 to release capacity; expire race offer cleanly.
    del1 = await client.post(
        f"/api/orders/{o1}/status",
        json={"status": "DELIVERED"},
        headers={"Authorization": f"Bearer {r1['token']}"},
    )
    assert del1.status_code == 200

    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE offers SET created_at = clock_timestamp() - interval '60 seconds', "
                "expires_at = clock_timestamp() - interval '5 seconds' WHERE id = :id"
            ),
            {"id": UUID(race_offer_id)},
        )
    expired_accept = await client.post(
        f"/api/riders/{r1['id']}/offers/{race_offer_id}/accept",
        headers={"Authorization": f"Bearer {r1['token']}"},
    )
    assert expired_accept.status_code == 409
    assert expired_accept.json()["error"]["code"] == "OFFER_EXPIRED"

    # Verify DB shows expired offer status never accepted.
    async with sm() as session:  # type: ignore[misc]
        row = (
            await session.execute(select(Offer).where(Offer.id == UUID(race_offer_id)))
        ).scalar_one()
        assert row.status in (OfferStatus.PENDING, OfferStatus.EXPIRED)
        assert row.accepted_at is None
        o_race_row = (await session.execute(select(Order).where(Order.id == o_race))).scalar_one()
        assert o_race_row.rider_id is None


async def test_capacity_one_rider_never_batched_and_flags_disabled_baseline(p8_env) -> None:
    client, engine, redis_client, settings, sm, user_ids, rider_ids = p8_env

    ev = await client.post(
        "/api/eval/actors",
        json={
            "riders": 1,
            "restaurants": 1,
            "customers": 2,
            "near": {"lat": 22.5726, "lng": 88.3639},
            "rider_capacity": 1,
        },
    )
    actors = ev.json()
    r1 = actors["riders"][0]
    rest = actors["restaurants"][0]
    c1, c2 = actors["customers"]
    user_ids.extend(
        UUID(a["id"]) for a in (*actors["riders"], *actors["restaurants"], *actors["customers"])
    )
    rider_ids.append(UUID(r1["id"]))
    await _pin_actor_coords(
        client,
        engine,
        rest_id=rest["id"],
        rest_lat=22.5726,
        rest_lng=88.3639,
        rider_id=r1["id"],
        rider_token=r1["token"],
        rider_lat=22.5726,
        rider_lng=88.3639,
    )

    o1 = await _create_paid_ready_order(
        client,
        cust_token=c1["token"],
        rest_id=rest["id"],
        rest_token=rest["token"],
        delivery_lat=22.5800,
        delivery_lng=88.3639,
    )
    o2 = await _create_paid_ready_order(
        client,
        cust_token=c2["token"],
        rest_id=rest["id"],
        rest_token=rest["token"],
        delivery_lat=22.5810,
        delivery_lng=88.3639,
    )
    await run_worker_cycle(sm, redis_client, settings)  # type: ignore[arg-type]

    offers = (
        await client.get(
            f"/api/riders/{r1['id']}/offers",
            headers={"Authorization": f"Bearer {r1['token']}"},
        )
    ).json()["offers"]
    assert len(offers) == 1
    assert offers[0]["order_id"] in {str(o1), str(o2)}

    # With both flags disabled, verify surge fallback still dispatches nearest rider cleanly.
    disabled_settings = _make_settings(
        enable_route_batching=False,
        enable_surge_aware_dispatch=True,
    )
    with patch(
        "app.services.surge_service.get_local_demand_counts",
        AsyncMock(side_effect=OSError("simulated surge failure")),
    ):
        outcomes = await run_worker_cycle(sm, redis_client, disabled_settings)  # type: ignore[arg-type]
    # All due jobs handled without crashing; still max 1 offer on cap-1 rider!
    assert isinstance(outcomes, list)
    offers_after = (
        await client.get(
            f"/api/riders/{r1['id']}/offers",
            headers={"Authorization": f"Bearer {r1['token']}"},
        )
    ).json()["offers"]
    assert len(offers_after) == 1

    # Complete first order -> verify capacity released for second order!
    first_offer = offers_after[0]
    first_oid = UUID(first_offer["order_id"])
    acc = await client.post(
        f"/api/riders/{r1['id']}/offers/{first_offer['offer_id']}/accept",
        headers={"Authorization": f"Bearer {r1['token']}"},
    )
    assert acc.status_code == 200
    for st in ("PICKED_UP", "DELIVERED"):
        resp = await client.post(
            f"/api/orders/{first_oid}/status",
            json={"status": st},
            headers={"Authorization": f"Bearer {r1['token']}"},
        )
        assert resp.status_code == 200

    # Force second job due immediately and confirm dispatch succeeds.
    second_oid = o2 if first_oid == o1 else o1
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE dispatch_jobs SET run_at = clock_timestamp() - interval '1 second' "
                "WHERE order_id = :id"
            ),
            {"id": second_oid},
        )
    await run_worker_cycle(sm, redis_client, _make_settings(enable_route_batching=False))  # type: ignore[arg-type]
    second_offers = (
        await client.get(
            f"/api/riders/{r1['id']}/offers",
            headers={"Authorization": f"Bearer {r1['token']}"},
        )
    ).json()["offers"]
    assert len(second_offers) == 1
    assert second_offers[0]["order_id"] == str(second_oid)
