"""Real PostgreSQL 16 + Redis 7 integration and concurrency stress tests for Phase 4.

Enabled only when RUN_INTEGRATION_TESTS=1 is set. Never uses SQLite or mocked locks.
Asserts all database invariants directly after concurrent and multi-worker runs.
"""

import asyncio
import json
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.webhook import SIGNATURE_HEADER, sign_webhook_payload
from app.database import close_db, init_db
from app.main import create_app
from app.models.order import (
    DispatchJob,
    DispatchJobStatus,
    Offer,
    OfferStatus,
    Order,
    OrderStatus,
    PaymentEvent,
)
from app.models.user import RiderProfile, User
from app.redis_client import close_redis, init_redis
from app.repositories.dispatch_repository import get_db_clock_now
from app.services.dispatch_service import claim_jobs, process_claimed_job
from app.services.location_service import (
    RIDERS_GEO_KEY,
    find_nearby_online_riders,
    remove_rider_locations,
    rider_online_key,
)
from app.workers.dispatch_worker import run_worker_cycle

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("RUN_INTEGRATION_TESTS") != "1",
        reason="Set RUN_INTEGRATION_TESTS=1 with live PostgreSQL and Redis to run.",
    ),
]

_WEBHOOK_SECRET = "whsec_aiopen_r2_test"
_ANCHOR_LAT = 22.5726
_ANCHOR_LNG = 88.3639


@dataclass
class Phase4Context:
    client: httpx.AsyncClient
    engine: AsyncEngine
    sessionmaker: async_sessionmaker[AsyncSession]
    redis: Redis
    settings: Settings
    created_user_ids: list[UUID]
    created_rider_ids: list[UUID]
    created_order_ids: list[UUID]


def _make_settings(**overrides) -> Settings:
    db_url = os.getenv(
        "TEST_DATABASE_URL",
        os.getenv("DATABASE_URL", "postgresql+asyncpg://tomato:tomato@localhost:5432/tomato_live"),
    )
    redis_url = os.getenv("TEST_REDIS_URL", os.getenv("REDIS_URL", "redis://localhost:6379/0"))
    params = {
        "_env_file": None,
        "app_env": "test",
        "debug": False,
        "database_url": db_url,
        "redis_url": redis_url,
        "jwt_secret": "integration-test-jwt-secret-key-32-chars-min",
        "payment_webhook_secret": _WEBHOOK_SECRET,
        "enable_eval_endpoints": True,
        "dispatch_radius_km": 5.0,
        "offer_expiry_seconds": 3,
        "rider_offline_timeout_seconds": 60,
        "offer_retry_cooldown_seconds": 60,
        "dispatch_worker_concurrency": 8,
        "dispatch_lease_seconds": 10,
        "dispatch_no_rider_retry_seconds": 0.5,
        "dispatch_error_backoff_seconds": 0.5,
    }
    params.update(overrides)
    return Settings(**params)  # type: ignore[arg-type]


@pytest.fixture
async def p4() -> AsyncIterator[Phase4Context]:
    settings = _make_settings()
    app = create_app(settings)
    init_db(app, settings)
    init_redis(app, settings)
    engine: AsyncEngine = app.state.db_engine
    sessionmaker: async_sessionmaker[AsyncSession] = app.state.db_sessionmaker
    redis_client: Redis = app.state.redis_client

    created_user_ids: list[UUID] = []
    created_rider_ids: list[UUID] = []
    created_order_ids: list[UUID] = []

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield Phase4Context(
                client=client,
                engine=engine,
                sessionmaker=sessionmaker,
                redis=redis_client,
                settings=settings,
                created_user_ids=created_user_ids,
                created_rider_ids=created_rider_ids,
                created_order_ids=created_order_ids,
            )
    finally:
        if created_rider_ids:
            await remove_rider_locations(redis_client, created_rider_ids)
        async with sessionmaker() as session:
            if created_order_ids:
                await session.execute(
                    delete(PaymentEvent).where(PaymentEvent.order_id.in_(created_order_ids))
                )
                await session.execute(delete(Order).where(Order.id.in_(created_order_ids)))
            if created_user_ids:
                await session.execute(delete(User).where(User.id.in_(created_user_ids)))
            await session.commit()
        await close_redis(app)
        await close_db(app)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _provision(
    p4: Phase4Context,
    *,
    riders: int = 2,
    restaurants: int = 1,
    customers: int = 1,
    rider_capacity: int = 1,
) -> dict:
    resp = await p4.client.post(
        "/api/eval/actors",
        json={
            "riders": riders,
            "restaurants": restaurants,
            "customers": customers,
            "near": {"lat": _ANCHOR_LAT, "lng": _ANCHOR_LNG},
            "rider_capacity": rider_capacity,
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    for bucket in ("riders", "restaurants", "customers"):
        for item in data[bucket]:
            p4.created_user_ids.append(UUID(item["id"]))
    p4.created_rider_ids.extend(UUID(r["id"]) for r in data["riders"])
    return data


async def _set_rider_loc(
    p4: Phase4Context,
    rider: dict,
    lat: float,
    lng: float,
) -> httpx.Response:
    return await p4.client.post(
        f"/api/riders/{rider['id']}/location",
        headers=_auth(rider["token"]),
        json={"lat": lat, "lng": lng},
    )


async def _create_ready_order(
    p4: Phase4Context,
    *,
    customer: dict,
    restaurant: dict,
    total: int = 500,
) -> UUID:
    create = await p4.client.post(
        "/api/orders",
        headers={**_auth(customer["token"]), "Idempotency-Key": f"p4-{uuid4().hex}"},
        json={
            "restaurant_id": restaurant["id"],
            "total": total,
            "delivery_lat": _ANCHOR_LAT + 0.01,
            "delivery_lng": _ANCHOR_LNG + 0.01,
        },
    )
    assert create.status_code == 201, create.text
    order_id = UUID(create.json()["id"])
    p4.created_order_ids.append(order_id)

    raw = json.dumps(
        {
            "id": f"evt-{uuid4().hex}",
            "type": "payment.succeeded",
            "data": {"order_id": str(order_id), "amount": total},
        },
        separators=(",", ":"),
    ).encode("utf-8")
    sig, _ = sign_webhook_payload(raw, _WEBHOOK_SECRET)
    wh = await p4.client.post(
        "/api/payments/webhook",
        content=raw,
        headers={"Content-Type": "application/json", SIGNATURE_HEADER: sig},
    )
    assert wh.status_code == 200, wh.text

    for target in ("ACCEPTED", "READY"):
        st = await p4.client.post(
            f"/api/orders/{order_id}/status",
            headers=_auth(restaurant["token"]),
            json={"status": target},
        )
        assert st.status_code == 200, st.text
    return order_id


async def _assert_invariants(p4: Phase4Context, order_ids: list[UUID], rider_ids: list[UUID]):
    """Verify all dispatch, offer, assignment, and capacity invariants in PostgreSQL."""
    async with p4.sessionmaker() as session:
        db_now = await get_db_clock_now(session)

        # 1. No order has more than one PENDING offer.
        dup_pending = (
            await session.execute(
                select(Offer.order_id)
                .where(Offer.order_id.in_(order_ids), Offer.status == OfferStatus.PENDING)
                .group_by(Offer.order_id)
                .having(func.count() > 1)
            )
        ).all()
        assert dup_pending == [], f"Multiple pending offers: {dup_pending}"

        # 2. No order has more than one ACCEPTED offer.
        dup_accepted = (
            await session.execute(
                select(Offer.order_id)
                .where(Offer.order_id.in_(order_ids), Offer.status == OfferStatus.ACCEPTED)
                .group_by(Offer.order_id)
                .having(func.count() > 1)
            )
        ).all()
        assert dup_accepted == [], f"Multiple accepted offers: {dup_accepted}"

        # 3. Every active assigned order has a matching ACCEPTED offer for the same rider.
        assigned_orders = (
            (
                await session.execute(
                    select(Order).where(
                        Order.id.in_(order_ids),
                        Order.rider_id.is_not(None),
                        Order.status.in_((OrderStatus.READY, OrderStatus.PICKED_UP)),
                    )
                )
            )
            .scalars()
            .all()
        )
        for order in assigned_orders:
            accepted_offer = (
                await session.execute(
                    select(Offer).where(
                        Offer.order_id == order.id,
                        Offer.status == OfferStatus.ACCEPTED,
                    )
                )
            ).scalar_one_or_none()
            assert accepted_offer is not None, f"Assigned order {order.id} missing ACCEPTED offer"
            assert accepted_offer.rider_id == order.rider_id

        # 4. Active assignments + unexpired pending offers never exceed rider.capacity.
        for rid in rider_ids:
            cap = (
                await session.execute(
                    select(RiderProfile.capacity).where(RiderProfile.user_id == rid)
                )
            ).scalar_one()
            active_count = (
                await session.execute(
                    select(func.count())
                    .select_from(Order)
                    .where(
                        Order.rider_id == rid,
                        Order.status.in_((OrderStatus.READY, OrderStatus.PICKED_UP)),
                    )
                )
            ).scalar_one()
            pending_count = (
                await session.execute(
                    select(func.count())
                    .select_from(Offer)
                    .where(
                        Offer.rider_id == rid,
                        Offer.status == OfferStatus.PENDING,
                        Offer.expires_at > db_now,
                    )
                )
            ).scalar_one()
            assert active_count + pending_count <= cap, (
                f"Rider {rid} capacity violated: {active_count} + {pending_count} > {cap}"
            )

        # 5. Every READY unassigned order has a non-terminal dispatch job.
        unassigned_ready = (
            (
                await session.execute(
                    select(Order.id).where(
                        Order.id.in_(order_ids),
                        Order.status == OrderStatus.READY,
                        Order.rider_id.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        for oid in unassigned_ready:
            job_status = (
                await session.execute(select(DispatchJob.status).where(DispatchJob.order_id == oid))
            ).scalar_one_or_none()
            assert job_status in (DispatchJobStatus.PENDING, DispatchJobStatus.PROCESSING), (
                f"Unassigned READY order {oid} has non-recoverable job status {job_status}"
            )


async def test_location_ingestion_presence_and_radius_filtering(p4: Phase4Context) -> None:
    data = await _provision(p4, riders=3, restaurants=1, customers=1, rider_capacity=1)
    r_near, r_mid, r_far = data["riders"]

    # Identity spoofing rejected with 403.
    spoof = await p4.client.post(
        f"/api/riders/{r_mid['id']}/location",
        headers=_auth(r_near["token"]),
        json={"lat": _ANCHOR_LAT, "lng": _ANCHOR_LNG},
    )
    assert spoof.status_code == 403

    # Invalid coordinates rejected with 422.
    bad = await p4.client.post(
        f"/api/riders/{r_near['id']}/location",
        headers=_auth(r_near["token"]),
        json={"lat": 90.0, "lng": _ANCHOR_LNG},
    )
    assert bad.status_code == 422

    # Position near (~0.0 km), mid (~1.1 km), far (~11 km outside 5 km radius).
    assert (await _set_rider_loc(p4, r_near, _ANCHOR_LAT, _ANCHOR_LNG)).status_code == 200
    assert (await _set_rider_loc(p4, r_mid, _ANCHOR_LAT + 0.01, _ANCHOR_LNG)).status_code == 200
    assert (await _set_rider_loc(p4, r_far, _ANCHOR_LAT + 0.1, _ANCHOR_LNG)).status_code == 200

    # Verify GEO coords stored in (lng, lat) order.
    pos = await p4.redis.geopos(RIDERS_GEO_KEY, r_near["id"])
    assert pos and pos[0] is not None
    assert abs(pos[0][0] - _ANCHOR_LNG) < 1e-4
    assert abs(pos[0][1] - _ANCHOR_LAT) < 1e-4

    nearby = await find_nearby_online_riders(
        p4.redis, lat=_ANCHOR_LAT, lng=_ANCHOR_LNG, radius_km=5.0
    )
    nearby_ids = [rid for rid, _ in nearby]
    assert UUID(r_near["id"]) in nearby_ids
    assert UUID(r_mid["id"]) in nearby_ids
    assert UUID(r_far["id"]) not in nearby_ids
    assert nearby_ids.index(UUID(r_near["id"])) < nearby_ids.index(UUID(r_mid["id"]))

    # Deleting presence key marks closest rider offline (even though still in GEO index).
    await p4.redis.delete(rider_online_key(UUID(r_near["id"])))
    nearby_after = await find_nearby_online_riders(
        p4.redis, lat=_ANCHOR_LAT, lng=_ANCHOR_LNG, radius_km=5.0
    )
    assert UUID(r_near["id"]) not in [rid for rid, _ in nearby_after]
    assert UUID(r_mid["id"]) in [rid for rid, _ in nearby_after]


async def test_offer_acceptance_expiry_reassignment_and_lock_wait(p4: Phase4Context) -> None:
    data = await _provision(p4, riders=2, restaurants=1, customers=1, rider_capacity=1)
    r_close, r_second = data["riders"]
    restaurant = data["restaurants"][0]
    customer = data["customers"][0]

    # Put restaurant at exact anchor so distances are deterministic.
    async with p4.engine.begin() as conn:
        await conn.execute(
            text("UPDATE restaurant_profiles SET lat = :lat, lng = :lng WHERE user_id = :id"),
            {"lat": _ANCHOR_LAT, "lng": _ANCHOR_LNG, "id": UUID(restaurant["id"])},
        )

    await _set_rider_loc(p4, r_close, _ANCHOR_LAT, _ANCHOR_LNG)
    await _set_rider_loc(p4, r_second, _ANCHOR_LAT + 0.01, _ANCHOR_LNG)

    order_id = await _create_ready_order(p4, customer=customer, restaurant=restaurant)
    outcomes = await run_worker_cycle(p4.sessionmaker, p4.redis, p4.settings)
    assert outcomes == ["offer_created"]

    # Nearest rider received the offer; second rider did not.
    r1_offers = await p4.client.get(
        f"/api/riders/{r_close['id']}/offers", headers=_auth(r_close["token"])
    )
    assert r1_offers.status_code == 200
    assert len(r1_offers.json()["offers"]) == 1
    offer_1_id = r1_offers.json()["offers"][0]["offer_id"]
    assert r1_offers.json()["offers"][0]["order_id"] == str(order_id)

    r2_offers = await p4.client.get(
        f"/api/riders/{r_second['id']}/offers", headers=_auth(r_second["token"])
    )
    assert r2_offers.json() == {"offers": []}

    # Wrong rider cannot accept.
    wrong = await p4.client.post(
        f"/api/riders/{r_second['id']}/offers/{offer_1_id}/accept",
        headers=_auth(r_second["token"]),
    )
    assert wrong.status_code == 403

    # Lock-wait past expiry: hold an exclusive lock on the order row until offer expires!
    async with p4.sessionmaker() as locker:
        await locker.execute(select(Order.id).where(Order.id == order_id).with_for_update())
        # Set expires_at to 0.3s in the future so lock wait pushes clock_timestamp() past it.
        await locker.execute(
            text(
                "UPDATE offers SET expires_at = clock_timestamp() + interval '0.3 seconds' "
                "WHERE id = :id"
            ),
            {"id": UUID(offer_1_id)},
        )

        # Start acceptance concurrently (blocks on Order FOR UPDATE lock!).
        accept_task = asyncio.create_task(
            p4.client.post(
                f"/api/riders/{r_close['id']}/offers/{offer_1_id}/accept",
                headers=_auth(r_close["token"]),
            )
        )
        await asyncio.sleep(0.5)
        await locker.commit()
        late_resp = await accept_task

    assert late_resp.status_code == 409
    assert late_resp.json()["error"]["code"] == "OFFER_EXPIRED"

    # GET /offers hides expired offer even before the worker marks it EXPIRED.
    hidden = await p4.client.get(
        f"/api/riders/{r_close['id']}/offers", headers=_auth(r_close["token"])
    )
    assert hidden.json() == {"offers": []}

    # Trigger worker now: expires offer_1 and reassigns to r_second (r_close is on cooldown).
    async with p4.engine.begin() as conn:
        await conn.execute(
            text("UPDATE dispatch_jobs SET run_at = clock_timestamp() WHERE order_id = :oid"),
            {"oid": order_id},
        )
    outcomes2 = await run_worker_cycle(p4.sessionmaker, p4.redis, p4.settings)
    assert outcomes2 == ["offer_created"]

    r2_offers_now = await p4.client.get(
        f"/api/riders/{r_second['id']}/offers", headers=_auth(r_second["token"])
    )
    assert len(r2_offers_now.json()["offers"]) == 1
    offer_2_id = r2_offers_now.json()["offers"][0]["offer_id"]

    # Concurrent duplicate acceptance by r_second -> all 200 idempotently, single assignment!
    dup_accepts = await asyncio.gather(
        *(
            p4.client.post(
                f"/api/riders/{r_second['id']}/offers/{offer_2_id}/accept",
                headers=_auth(r_second["token"]),
            )
            for _ in range(4)
        )
    )
    assert all(r.status_code == 200 for r in dup_accepts)
    assert all(r.json()["rider_id"] == r_second["id"] for r in dup_accepts)
    assert all(r.json()["status"] == "READY" for r in dup_accepts)

    # Old expired offer_1 cannot overwrite r_second's assignment.
    stale_accept = await p4.client.post(
        f"/api/riders/{r_close['id']}/offers/{offer_1_id}/accept",
        headers=_auth(r_close["token"]),
    )
    assert stale_accept.status_code == 409
    assert stale_accept.json()["error"]["code"] == "ORDER_ALREADY_ASSIGNED"

    # Full lifecycle PICKED_UP -> DELIVERED releases r_second's capacity.
    for st in ("PICKED_UP", "DELIVERED"):
        upd = await p4.client.post(
            f"/api/orders/{order_id}/status",
            headers=_auth(r_second["token"]),
            json={"status": st},
        )
        assert upd.status_code == 200

    await _assert_invariants(p4, [order_id], [UUID(r_close["id"]), UUID(r_second["id"])])


async def test_no_riders_recovery_redis_failure_and_stale_lease(p4: Phase4Context) -> None:
    data = await _provision(p4, riders=1, restaurants=1, customers=1, rider_capacity=1)
    rider = data["riders"][0]
    restaurant = data["restaurants"][0]
    customer = data["customers"][0]

    order_id = await _create_ready_order(p4, customer=customer, restaurant=restaurant)

    # POST /api/eval/actors seeds initial rider presence; clear it to simulate zero online riders.
    await remove_rider_locations(p4.redis, [UUID(rider["id"])])

    # No online riders -> rescheduled with diagnostic reason, job preserved!
    out_none = await run_worker_cycle(p4.sessionmaker, p4.redis, p4.settings)
    assert out_none == ["rescheduled:no_online_candidates"]

    # Put rider online, simulate Redis failure -> fails closed, no assignment created!
    await _set_rider_loc(p4, rider, _ANCHOR_LAT, _ANCHOR_LNG)
    async with p4.engine.begin() as conn:
        await conn.execute(
            text("UPDATE dispatch_jobs SET run_at = clock_timestamp() WHERE order_id = :oid"),
            {"oid": order_id},
        )
    broken_redis = AsyncMock()
    broken_redis.geosearch = AsyncMock(side_effect=RedisError("down"))
    out_redis = await run_worker_cycle(p4.sessionmaker, broken_redis, p4.settings)
    assert out_redis == ["rescheduled:redis_unavailable"]

    # Stale lease test: claim job, expire lease in DB, let worker 2 reclaim,
    # then verify worker 1 with the old lease token gets "lease_lost"!
    async with p4.engine.begin() as conn:
        await conn.execute(
            text("UPDATE dispatch_jobs SET run_at = clock_timestamp() WHERE order_id = :oid"),
            {"oid": order_id},
        )
    claims_1 = await claim_jobs(p4.sessionmaker, batch_size=1, lease_seconds=1)
    assert len(claims_1) == 1
    stale_claim = claims_1[0]

    async with p4.engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE dispatch_jobs "
                "SET lease_expires_at = clock_timestamp() - interval '1 second' "
                "WHERE id = :jid"
            ),
            {"jid": stale_claim.job_id},
        )

    # Worker 2 recovers abandoned job.
    claims_2 = await claim_jobs(p4.sessionmaker, batch_size=1, lease_seconds=10)
    assert len(claims_2) == 1
    assert claims_2[0].lease_token != stale_claim.lease_token

    # Stale worker 1 cannot mutate order or create an offer!
    stale_outcome = await process_claimed_job(p4.sessionmaker, p4.redis, stale_claim, p4.settings)
    assert stale_outcome == "lease_lost"

    # Worker 2 succeeds cleanly.
    fresh_outcome = await process_claimed_job(p4.sessionmaker, p4.redis, claims_2[0], p4.settings)
    assert fresh_outcome == "offer_created"

    # Repeated job execution while valid offer exists is idempotent.
    async with p4.engine.begin() as conn:
        await conn.execute(
            text("UPDATE dispatch_jobs SET run_at = clock_timestamp() WHERE order_id = :oid"),
            {"oid": order_id},
        )
    repeat_outcome = await run_worker_cycle(p4.sessionmaker, p4.redis, p4.settings)
    assert repeat_outcome == ["waiting_offer_expiry"]

    # Cancelling READY order with pending offer releases reservation & cancels job/offer.
    cancelled = await p4.client.post(
        f"/api/orders/{order_id}/status",
        headers=_auth(restaurant["token"]),
        json={"status": "CANCELLED"},
    )
    assert cancelled.status_code == 200
    async with p4.engine.connect() as conn:
        offer_status = (
            await conn.execute(select(Offer.status).where(Offer.order_id == order_id))
        ).scalar_one()
        job_status = (
            await conn.execute(select(DispatchJob.status).where(DispatchJob.order_id == order_id))
        ).scalar_one()
    assert offer_status == OfferStatus.CANCELLED
    assert job_status == DispatchJobStatus.CANCELLED

    await _assert_invariants(p4, [order_id], [UUID(rider["id"])])


async def test_nearest_available_rider_skips_closer_full_rider(p4: Phase4Context) -> None:
    data = await _provision(p4, riders=2, restaurants=1, customers=1, rider_capacity=1)
    r_full, r_free = data["riders"]
    restaurant = data["restaurants"][0]
    customer = data["customers"][0]

    async with p4.engine.begin() as conn:
        await conn.execute(
            text("UPDATE restaurant_profiles SET lat = :lat, lng = :lng WHERE user_id = :id"),
            {"lat": _ANCHOR_LAT, "lng": _ANCHOR_LNG, "id": UUID(restaurant["id"])},
        )

    await _set_rider_loc(p4, r_full, _ANCHOR_LAT, _ANCHOR_LNG)
    await _set_rider_loc(p4, r_free, _ANCHOR_LAT + 0.015, _ANCHOR_LNG)

    # First order reserves the closer rider (capacity 1 -> full).
    order_1 = await _create_ready_order(p4, customer=customer, restaurant=restaurant)
    assert await run_worker_cycle(p4.sessionmaker, p4.redis, p4.settings) == ["offer_created"]
    r1_offers = (
        await p4.client.get(f"/api/riders/{r_full['id']}/offers", headers=_auth(r_full["token"]))
    ).json()["offers"]
    assert len(r1_offers) == 1
    assert r1_offers[0]["order_id"] == str(order_1)

    # Second order skips the closer full rider and offers to the farther available rider.
    order_2 = await _create_ready_order(p4, customer=customer, restaurant=restaurant)
    assert await run_worker_cycle(p4.sessionmaker, p4.redis, p4.settings) == ["offer_created"]
    r2_offers = (
        await p4.client.get(f"/api/riders/{r_free['id']}/offers", headers=_auth(r_free["token"]))
    ).json()["offers"]
    assert len(r2_offers) == 1
    assert r2_offers[0]["order_id"] == str(order_2)

    await _assert_invariants(p4, [order_1, order_2], [UUID(r_full["id"]), UUID(r_free["id"])])


async def test_multi_worker_concurrency_stress_and_invariants(p4: Phase4Context) -> None:
    """Stress test: 40 concurrent READY orders competing for 8 riders (capacity 2 = 16 slots)."""
    data = await _provision(p4, riders=8, restaurants=2, customers=5, rider_capacity=2)
    riders = data["riders"]
    restaurants = data["restaurants"]
    customers = data["customers"]
    rider_ids = [UUID(r["id"]) for r in riders]

    # Place riders near anchor.
    await asyncio.gather(
        *(
            _set_rider_loc(p4, rider, _ANCHOR_LAT + (i * 0.001), _ANCHOR_LNG)
            for i, rider in enumerate(riders)
        )
    )

    order_ids = await asyncio.gather(
        *(
            _create_ready_order(
                p4,
                customer=customers[i % len(customers)],
                restaurant=restaurants[i % len(restaurants)],
            )
            for i in range(40)
        )
    )

    # Run 4 competing dispatch workers simultaneously until settled!
    # Use a comfortable offer TTL so offers created during the stress burst do not
    # expire before the acceptance phase verifies all 16 reservations convert cleanly.
    stress_settings = p4.settings.model_copy(update={"offer_expiry_seconds": 30})
    for _ in range(10):
        results = await asyncio.gather(
            *(
                run_worker_cycle(p4.sessionmaker, p4.redis, stress_settings, max_jobs=15)
                for _ in range(4)
            )
        )
        if not any(results):
            break

    # Verify strict database invariants BEFORE acceptance.
    await _assert_invariants(p4, list(order_ids), rider_ids)

    async with p4.engine.connect() as conn:
        pending_total = (
            await conn.execute(
                select(func.count())
                .select_from(Offer)
                .where(Offer.order_id.in_(order_ids), Offer.status == OfferStatus.PENDING)
            )
        ).scalar_one()
    # Total capacity = 8 * 2 = 16; all 16 slots should be reserved cleanly, 0 overflow!
    assert pending_total == 16

    # Have every rider concurrently accept all their pending offers.
    async def _accept_all(rider: dict) -> list[int]:
        resp = await p4.client.get(
            f"/api/riders/{rider['id']}/offers", headers=_auth(rider["token"])
        )
        offers = resp.json()["offers"]
        if not offers:
            return []
        accepts = await asyncio.gather(
            *(
                p4.client.post(
                    f"/api/riders/{rider['id']}/offers/{o['offer_id']}/accept",
                    headers=_auth(rider["token"]),
                )
                for o in offers
            )
        )
        return [r.status_code for r in accepts]

    all_statuses = await asyncio.gather(*(_accept_all(r) for r in riders))
    flat_statuses = [code for sub in all_statuses for code in sub]
    assert len(flat_statuses) == 16
    assert all(code == 200 for code in flat_statuses)

    await _assert_invariants(p4, list(order_ids), rider_ids)

    # Complete all assigned orders (PICKED_UP -> DELIVERED), releasing capacity.
    async with p4.engine.connect() as conn:
        assigned = (
            await conn.execute(
                select(Order.id, Order.rider_id).where(
                    Order.id.in_(order_ids), Order.rider_id.is_not(None)
                )
            )
        ).all()
    token_by_id = {UUID(r["id"]): r["token"] for r in riders}
    for oid, rid in assigned:
        for st in ("PICKED_UP", "DELIVERED"):
            upd = await p4.client.post(
                f"/api/orders/{oid}/status",
                headers=_auth(token_by_id[rid]),
                json={"status": st},
            )
            assert upd.status_code == 200

    # Remaining 24 READY orders can now immediately claim the freed 16 slots!
    async with p4.engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE dispatch_jobs SET run_at = clock_timestamp() "
                "WHERE status = 'PENDING' AND order_id = ANY(:oids)"
            ),
            {"oids": list(order_ids)},
        )
    await asyncio.gather(
        *(
            run_worker_cycle(p4.sessionmaker, p4.redis, stress_settings, max_jobs=15)
            for _ in range(4)
        )
    )

    async with p4.engine.connect() as conn:
        next_pending = (
            await conn.execute(
                select(func.count())
                .select_from(Offer)
                .where(Offer.order_id.in_(order_ids), Offer.status == OfferStatus.PENDING)
            )
        ).scalar_one()
    assert next_pending == 16
    await _assert_invariants(p4, list(order_ids), rider_ids)
