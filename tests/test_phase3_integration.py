"""Real PostgreSQL 16 + Redis 7 integration tests for Phase 3.

Enabled only when RUN_INTEGRATION_TESTS=1 is set. Exercises actual PostgreSQL
row locking (SELECT ... FOR UPDATE), unique constraints, ON CONFLICT handling,
DECIMAL payment verification, and transactional dispatch job creation.
"""

import asyncio
import json
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from uuid import UUID, uuid4

import httpx
import pytest
from redis.asyncio import Redis
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.config import Settings
from app.core.webhook import SIGNATURE_HEADER, sign_webhook_payload
from app.database import close_db, init_db
from app.main import create_app
from app.models.order import (
    DispatchJob,
    DispatchJobStatus,
    Order,
    OrderStatus,
    OrderStatusHistory,
    PaymentEvent,
    PaymentStatus,
)
from app.models.user import User
from app.redis_client import close_redis, init_redis
from app.services.location_service import remove_rider_locations

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("RUN_INTEGRATION_TESTS") != "1",
        reason="Set RUN_INTEGRATION_TESTS=1 with live PostgreSQL and Redis to run.",
    ),
]

_WEBHOOK_SECRET = "whsec_aiopen_r2_test"


@dataclass
class Actors:
    customer_1_id: UUID
    customer_1_token: str
    customer_2_id: UUID
    customer_2_token: str
    restaurant_1_id: UUID
    restaurant_1_token: str
    restaurant_2_id: UUID
    restaurant_2_token: str
    rider_1_id: UUID
    rider_1_token: str
    rider_2_id: UUID
    rider_2_token: str
    admin_id: UUID
    admin_token: str


@dataclass
class LiveContext:
    client: httpx.AsyncClient
    engine: AsyncEngine
    redis: Redis
    settings: Settings
    actors: Actors
    created_order_ids: list[UUID]


@pytest.fixture
async def ctx() -> AsyncIterator[LiveContext]:
    db_url = os.getenv(
        "TEST_DATABASE_URL",
        os.getenv("DATABASE_URL", "postgresql+asyncpg://tomato:tomato@localhost:5432/tomato_live"),
    )
    redis_url = os.getenv("TEST_REDIS_URL", os.getenv("REDIS_URL", "redis://localhost:6379/0"))
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        app_env="test",
        debug=False,
        database_url=db_url,
        redis_url=redis_url,
        jwt_secret="integration-test-jwt-secret-key-32-chars-min",
        payment_webhook_secret=_WEBHOOK_SECRET,
        payment_webhook_tolerance_seconds=300,
        enable_eval_endpoints=True,
    )
    app = create_app(settings)
    init_db(app, settings)
    init_redis(app, settings)
    engine: AsyncEngine = app.state.db_engine
    redis_client: Redis = app.state.redis_client

    created_user_ids: list[UUID] = []
    created_rider_ids: list[UUID] = []
    created_order_ids: list[UUID] = []

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            eval_resp = await client.post(
                "/api/eval/actors",
                json={
                    "riders": 2,
                    "restaurants": 2,
                    "customers": 2,
                    "near": {"lat": 22.5726, "lng": 88.3639},
                    "rider_capacity": 2,
                },
            )
            assert eval_resp.status_code == 200
            edata = eval_resp.json()
            for bucket in ("riders", "restaurants", "customers"):
                for item in edata[bucket]:
                    created_user_ids.append(UUID(item["id"]))
            created_rider_ids.extend(UUID(r["id"]) for r in edata["riders"])

            # Create an ADMIN directly in PostgreSQL for admin authorization tests.
            from app.core.security import create_access_token
            from app.models.user import UserRole

            admin_id = uuid4()
            created_user_ids.append(admin_id)
            async with app.state.db_sessionmaker() as session:
                session.add(
                    User(
                        id=admin_id,
                        email=f"admin-{admin_id}@example.com",
                        password_hash=None,
                        role=UserRole.ADMIN,
                        is_active=True,
                    )
                )
                await session.commit()
            admin_token = create_access_token(
                user_id=admin_id,
                role=UserRole.ADMIN,
                settings=settings,
            )

            actors = Actors(
                customer_1_id=UUID(edata["customers"][0]["id"]),
                customer_1_token=edata["customers"][0]["token"],
                customer_2_id=UUID(edata["customers"][1]["id"]),
                customer_2_token=edata["customers"][1]["token"],
                restaurant_1_id=UUID(edata["restaurants"][0]["id"]),
                restaurant_1_token=edata["restaurants"][0]["token"],
                restaurant_2_id=UUID(edata["restaurants"][1]["id"]),
                restaurant_2_token=edata["restaurants"][1]["token"],
                rider_1_id=UUID(edata["riders"][0]["id"]),
                rider_1_token=edata["riders"][0]["token"],
                rider_2_id=UUID(edata["riders"][1]["id"]),
                rider_2_token=edata["riders"][1]["token"],
                admin_id=admin_id,
                admin_token=admin_token,
            )
            yield LiveContext(
                client=client,
                engine=engine,
                redis=redis_client,
                settings=settings,
                actors=actors,
                created_order_ids=created_order_ids,
            )
    finally:
        if created_rider_ids:
            await remove_rider_locations(redis_client, created_rider_ids)
        async with app.state.db_sessionmaker() as session:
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


async def _send_signed_webhook(
    ctx: LiveContext,
    *,
    event_id: str,
    order_id: UUID,
    amount: int | float | str,
    event_type: str = "payment.succeeded",
    timestamp: int | None = None,
    secret: str = _WEBHOOK_SECRET,
) -> httpx.Response:
    raw = json.dumps(
        {
            "id": event_id,
            "type": event_type,
            "data": {"order_id": str(order_id), "amount": amount},
        },
        separators=(",", ":"),
    ).encode("utf-8")
    sig_header, _ = sign_webhook_payload(raw, secret, timestamp=timestamp)
    return await ctx.client.post(
        "/api/payments/webhook",
        content=raw,
        headers={"Content-Type": "application/json", SIGNATURE_HEADER: sig_header},
    )


async def test_order_creation_validation_and_idempotency_race(ctx: LiveContext) -> None:
    a = ctx.actors

    # Missing Idempotency-Key -> 400.
    missing_key = await ctx.client.post(
        "/api/orders",
        headers=_auth(a.customer_1_token),
        json={
            "restaurant_id": str(a.restaurant_1_id),
            "total": 500,
            "delivery_lat": 22.58,
            "delivery_lng": 88.35,
        },
    )
    assert missing_key.status_code == 400
    assert missing_key.json()["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    # Spoofed customer_id -> 403.
    spoofed = await ctx.client.post(
        "/api/orders",
        headers={**_auth(a.customer_1_token), "Idempotency-Key": f"spoof-{uuid4().hex}"},
        json={
            "customer_id": str(a.customer_2_id),
            "restaurant_id": str(a.restaurant_1_id),
            "total": 500,
            "delivery_lat": 22.58,
            "delivery_lng": 88.35,
        },
    )
    assert spoofed.status_code == 403

    # Missing restaurant -> 404.
    missing_rest = await ctx.client.post(
        "/api/orders",
        headers={**_auth(a.customer_1_token), "Idempotency-Key": f"nr-{uuid4().hex}"},
        json={
            "restaurant_id": str(uuid4()),
            "total": 500,
            "delivery_lat": 22.58,
            "delivery_lng": 88.35,
        },
    )
    assert missing_rest.status_code == 404

    # Omitted delivery coords fall back to customer default location.
    omitted_coords = await ctx.client.post(
        "/api/orders",
        headers={**_auth(a.customer_1_token), "Idempotency-Key": f"def-{uuid4().hex}"},
        json={"restaurant_id": str(a.restaurant_1_id), "total": 250.5},
    )
    assert omitted_coords.status_code == 201
    omitted_data = omitted_coords.json()
    ctx.created_order_ids.append(UUID(omitted_data["id"]))
    assert omitted_data["total"] == 250.5
    assert "request_hash" not in omitted_data

    # 20 concurrent identical creation requests -> exactly one 201, nineteen 200s,
    # one order row, and one initial status history record.
    race_key = f"race-{uuid4().hex}"
    race_headers = {**_auth(a.customer_1_token), "Idempotency-Key": race_key}
    race_body = {
        "restaurant_id": str(a.restaurant_1_id),
        "total": 500.00,
        "delivery_lat": 22.583,
        "delivery_lng": 88.35,
    }
    responses = await asyncio.gather(
        *(ctx.client.post("/api/orders", headers=race_headers, json=race_body) for _ in range(20))
    )
    statuses = sorted(r.status_code for r in responses)
    assert statuses.count(201) == 1
    assert statuses.count(200) == 19
    order_ids = {UUID(r.json()["id"]) for r in responses}
    assert len(order_ids) == 1
    race_order_id = next(iter(order_ids))
    ctx.created_order_ids.append(race_order_id)
    assert responses[0].json()["total"] == 500
    assert isinstance(responses[0].json()["total"], int)

    async with ctx.engine.connect() as conn:
        history_count = (
            await conn.execute(
                select(func.count())
                .select_from(OrderStatusHistory)
                .where(OrderStatusHistory.order_id == race_order_id)
            )
        ).scalar_one()
    assert history_count == 1

    # Equivalent representation (nested coords + string decimal) replays with 200.
    nested_replay = await ctx.client.post(
        "/api/orders",
        headers=race_headers,
        json={
            "restaurant_id": str(a.restaurant_1_id),
            "total": "500.00",
            "delivery_location": {"lat": 22.583, "lng": 88.35},
        },
    )
    assert nested_replay.status_code == 200
    assert UUID(nested_replay.json()["id"]) == race_order_id

    # Same key with different payload -> 409 IDEMPOTENCY_KEY_CONFLICT.
    conflict = await ctx.client.post(
        "/api/orders",
        headers=race_headers,
        json={
            "restaurant_id": str(a.restaurant_1_id),
            "total": 600,
            "delivery_lat": 22.583,
            "delivery_lng": 88.35,
        },
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"

    # Different customer can independently reuse the exact same Idempotency-Key.
    other_customer = await ctx.client.post(
        "/api/orders",
        headers={**_auth(a.customer_2_token), "Idempotency-Key": race_key},
        json=race_body,
    )
    assert other_customer.status_code == 201
    other_order_id = UUID(other_customer.json()["id"])
    ctx.created_order_ids.append(other_order_id)
    assert other_order_id != race_order_id


async def test_payments_replay_concurrency_and_state_machine(ctx: LiveContext) -> None:
    a = ctx.actors

    create_resp = await ctx.client.post(
        "/api/orders",
        headers={**_auth(a.customer_1_token), "Idempotency-Key": f"sm-{uuid4().hex}"},
        json={
            "restaurant_id": str(a.restaurant_1_id),
            "total": 500,
            "delivery_lat": 22.583,
            "delivery_lng": 88.35,
        },
    )
    assert create_resp.status_code == 201
    order_id = UUID(create_resp.json()["id"])
    ctx.created_order_ids.append(order_id)

    # Unpaid order cannot be ACCEPTED -> 409 PAYMENT_REQUIRED.
    unpaid_accept = await ctx.client.post(
        f"/api/orders/{order_id}/status",
        headers=_auth(a.restaurant_1_token),
        json={"status": "ACCEPTED"},
    )
    assert unpaid_accept.status_code == 409
    assert unpaid_accept.json()["error"]["code"] == "PAYMENT_REQUIRED"

    # Illegal status skipping PLACED -> READY -> 409.
    skip = await ctx.client.post(
        f"/api/orders/{order_id}/status",
        headers=_auth(a.restaurant_1_token),
        json={"status": "READY"},
    )
    assert skip.status_code == 409

    # Bad signature and mismatched amount fail cleanly.
    bad_sig = await _send_signed_webhook(
        ctx, event_id=f"evt-{uuid4().hex}", order_id=order_id, amount=500, secret="wrong-secret"
    )
    assert bad_sig.status_code == 401

    mismatch = await _send_signed_webhook(
        ctx, event_id=f"evt-{uuid4().hex}", order_id=order_id, amount=499.99
    )
    assert mismatch.status_code == 400
    assert mismatch.json()["error"]["code"] == "PAYMENT_AMOUNT_MISMATCH"

    unknown_order = await _send_signed_webhook(
        ctx, event_id=f"evt-{uuid4().hex}", order_id=uuid4(), amount=500
    )
    assert unknown_order.status_code == 404

    unsupported = await _send_signed_webhook(
        ctx,
        event_id=f"evt-{uuid4().hex}",
        order_id=order_id,
        amount=500,
        event_type="payment.failed",
    )
    assert unsupported.status_code == 400

    # 10 concurrent deliveries of the same valid webhook -> exactly one 200, nine 409s.
    evt_id = f"evt-{uuid4().hex}"
    wh_responses = await asyncio.gather(
        *(
            _send_signed_webhook(ctx, event_id=evt_id, order_id=order_id, amount=500)
            for _ in range(10)
        )
    )
    wh_statuses = sorted(r.status_code for r in wh_responses)
    assert wh_statuses.count(200) == 1
    assert wh_statuses.count(409) == 9

    # Different event ID targeting an already-paid order -> 409 ORDER_ALREADY_PAID.
    second_evt = await _send_signed_webhook(
        ctx, event_id=f"evt-{uuid4().hex}", order_id=order_id, amount=500
    )
    assert second_evt.status_code == 409
    assert second_evt.json()["error"]["code"] == "ORDER_ALREADY_PAID"

    # Webhook did not auto-transition order to ACCEPTED.
    fetched = await ctx.client.get(f"/api/orders/{order_id}", headers=_auth(a.customer_1_token))
    assert fetched.status_code == 200
    assert fetched.json()["status"] == "PLACED"
    assert fetched.json()["payment_status"] == "SUCCEEDED"

    # Exactly one PaymentEvent persisted.
    async with ctx.engine.connect() as conn:
        pe_count = (
            await conn.execute(
                select(func.count())
                .select_from(PaymentEvent)
                .where(PaymentEvent.order_id == order_id)
            )
        ).scalar_one()
    assert pe_count == 1

    # Access rules on GET /api/orders/{id}.
    assert (
        await ctx.client.get(f"/api/orders/{order_id}", headers=_auth(a.customer_2_token))
    ).status_code == 403
    assert (
        await ctx.client.get(f"/api/orders/{order_id}", headers=_auth(a.restaurant_2_token))
    ).status_code == 403
    assert (
        await ctx.client.get(f"/api/orders/{order_id}", headers=_auth(a.rider_1_token))
    ).status_code == 403
    assert (
        await ctx.client.get(f"/api/orders/{order_id}", headers=_auth(a.admin_token))
    ).status_code == 200

    # Unauthorized restaurant/customer cannot ACCEPT.
    assert (
        await ctx.client.post(
            f"/api/orders/{order_id}/status",
            headers=_auth(a.customer_1_token),
            json={"status": "ACCEPTED"},
        )
    ).status_code == 403
    assert (
        await ctx.client.post(
            f"/api/orders/{order_id}/status",
            headers=_auth(a.restaurant_2_token),
            json={"status": "ACCEPTED"},
        )
    ).status_code == 403

    # Owning restaurant accepts paid order.
    accepted = await ctx.client.post(
        f"/api/orders/{order_id}/status",
        headers=_auth(a.restaurant_1_token),
        json={"status": "ACCEPTED"},
    )
    assert accepted.status_code == 200
    assert accepted.json()["status"] == "ACCEPTED"

    # Customer cannot cancel ACCEPTED order.
    cust_cancel = await ctx.client.post(
        f"/api/orders/{order_id}/status",
        headers=_auth(a.customer_1_token),
        json={"status": "CANCELLED"},
    )
    assert cust_cancel.status_code == 409

    # 5 concurrent READY transitions -> exactly one 200, four 409s, one DispatchJob.
    ready_responses = await asyncio.gather(
        *(
            ctx.client.post(
                f"/api/orders/{order_id}/status",
                headers=_auth(a.restaurant_1_token),
                json={"status": "READY"},
            )
            for _ in range(5)
        )
    )
    ready_statuses = sorted(r.status_code for r in ready_responses)
    assert ready_statuses == [200, 409, 409, 409, 409]

    async with ctx.engine.connect() as conn:
        jobs = (
            await conn.execute(
                select(DispatchJob.id, DispatchJob.status).where(DispatchJob.order_id == order_id)
            )
        ).all()
    assert len(jobs) == 1
    assert jobs[0].status == DispatchJobStatus.PENDING

    # PICKED_UP requires an assigned rider.
    unassigned_pickup = await ctx.client.post(
        f"/api/orders/{order_id}/status",
        headers=_auth(a.rider_1_token),
        json={"status": "PICKED_UP"},
    )
    assert unassigned_pickup.status_code == 409
    assert unassigned_pickup.json()["error"]["code"] == "RIDER_NOT_ASSIGNED"

    # Rider cannot cancel order.
    rider_cancel = await ctx.client.post(
        f"/api/orders/{order_id}/status",
        headers=_auth(a.rider_1_token),
        json={"status": "CANCELLED"},
    )
    assert rider_cancel.status_code == 403

    # Assign rider_1 directly in PostgreSQL to test pickup/delivery (Phase 4 assigns via worker).
    async with ctx.engine.begin() as conn:
        await conn.execute(
            text("UPDATE orders SET rider_id = :rid, assigned_at = now() WHERE id = :oid"),
            {"rid": a.rider_1_id, "oid": order_id},
        )

    # Assigned rider can view; unassigned rider still cannot.
    assert (
        await ctx.client.get(f"/api/orders/{order_id}", headers=_auth(a.rider_1_token))
    ).status_code == 200
    assert (
        await ctx.client.get(f"/api/orders/{order_id}", headers=_auth(a.rider_2_token))
    ).status_code == 403

    # Unassigned rider cannot pick up.
    assert (
        await ctx.client.post(
            f"/api/orders/{order_id}/status",
            headers=_auth(a.rider_2_token),
            json={"status": "PICKED_UP"},
        )
    ).status_code == 403

    picked_up = await ctx.client.post(
        f"/api/orders/{order_id}/status",
        headers=_auth(a.rider_1_token),
        json={"status": "PICKED_UP"},
    )
    assert picked_up.status_code == 200
    assert picked_up.json()["status"] == "PICKED_UP"

    # Picked-up order cannot be cancelled even by admin.
    assert (
        await ctx.client.post(
            f"/api/orders/{order_id}/status",
            headers=_auth(a.admin_token),
            json={"status": "CANCELLED"},
        )
    ).status_code == 409

    delivered = await ctx.client.post(
        f"/api/orders/{order_id}/status",
        headers=_auth(a.rider_1_token),
        json={"status": "DELIVERED"},
    )
    assert delivered.status_code == 200
    assert delivered.json()["status"] == "DELIVERED"

    # Terminal DELIVERED cannot be changed.
    assert (
        await ctx.client.post(
            f"/api/orders/{order_id}/status",
            headers=_auth(a.admin_token),
            json={"status": "CANCELLED"},
        )
    ).status_code == 409

    # Verify full status history sequence.
    async with ctx.engine.connect() as conn:
        history = (
            (
                await conn.execute(
                    select(OrderStatusHistory.new_status)
                    .where(OrderStatusHistory.order_id == order_id)
                    .order_by(OrderStatusHistory.created_at.asc())
                )
            )
            .scalars()
            .all()
        )
    assert history == [
        OrderStatus.PLACED,
        OrderStatus.ACCEPTED,
        OrderStatus.READY,
        OrderStatus.PICKED_UP,
        OrderStatus.DELIVERED,
    ]


async def test_cancellation_cancels_dispatch_job_and_blocks_payment(ctx: LiveContext) -> None:
    a = ctx.actors

    # Customer cancels own PLACED order; subsequent payment webhook rejected.
    o1_resp = await ctx.client.post(
        "/api/orders",
        headers={**_auth(a.customer_1_token), "Idempotency-Key": f"c1-{uuid4().hex}"},
        json={
            "restaurant_id": str(a.restaurant_1_id),
            "total": 120,
            "delivery_lat": 22.58,
            "delivery_lng": 88.35,
        },
    )
    assert o1_resp.status_code == 201
    o1_id = UUID(o1_resp.json()["id"])
    ctx.created_order_ids.append(o1_id)

    c1 = await ctx.client.post(
        f"/api/orders/{o1_id}/status",
        headers=_auth(a.customer_1_token),
        json={"status": "CANCELLED", "reason": "Changed mind"},
    )
    assert c1.status_code == 200
    assert c1.json()["status"] == "CANCELLED"

    pay_cancelled = await _send_signed_webhook(
        ctx, event_id=f"evt-{uuid4().hex}", order_id=o1_id, amount=120
    )
    assert pay_cancelled.status_code == 409
    assert pay_cancelled.json()["error"]["code"] == "ORDER_CANCELLED"

    # Restaurant cancels READY order -> associated DispatchJob becomes CANCELLED.
    o2_resp = await ctx.client.post(
        "/api/orders",
        headers={**_auth(a.customer_1_token), "Idempotency-Key": f"c2-{uuid4().hex}"},
        json={
            "restaurant_id": str(a.restaurant_1_id),
            "total": 300,
            "delivery_lat": 22.58,
            "delivery_lng": 88.35,
        },
    )
    assert o2_resp.status_code == 201
    o2_id = UUID(o2_resp.json()["id"])
    ctx.created_order_ids.append(o2_id)

    assert (
        await _send_signed_webhook(ctx, event_id=f"evt-{uuid4().hex}", order_id=o2_id, amount=300)
    ).status_code == 200
    assert (
        await ctx.client.post(
            f"/api/orders/{o2_id}/status",
            headers=_auth(a.restaurant_1_token),
            json={"status": "ACCEPTED"},
        )
    ).status_code == 200
    assert (
        await ctx.client.post(
            f"/api/orders/{o2_id}/status",
            headers=_auth(a.restaurant_1_token),
            json={"status": "READY"},
        )
    ).status_code == 200
    assert (
        await ctx.client.post(
            f"/api/orders/{o2_id}/status",
            headers=_auth(a.restaurant_1_token),
            json={"status": "CANCELLED"},
        )
    ).status_code == 200

    async with ctx.engine.connect() as conn:
        job_status = (
            await conn.execute(select(DispatchJob.status).where(DispatchJob.order_id == o2_id))
        ).scalar_one()
        payment_status = (
            await conn.execute(select(Order.payment_status).where(Order.id == o2_id))
        ).scalar_one()
    assert job_status == DispatchJobStatus.CANCELLED
    # Paid cancelled order retains SUCCEEDED payment record (refunds out of mock scope).
    assert payment_status == PaymentStatus.SUCCEEDED
