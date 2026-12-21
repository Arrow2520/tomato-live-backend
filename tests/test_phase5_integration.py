"""Real Uvicorn + PostgreSQL 16 + Redis 7 SSE streaming integration tests for Phase 5.

Enabled only when RUN_INTEGRATION_TESTS=1 is set. Uses a live Uvicorn TCP server and
async streaming HTTPX client (NOT ASGITransport) so true chunked SSE delivery,
disconnect cleanup, Pub/Sub signals, and reconciliation are verified faithfully.
"""

import asyncio
import contextlib
import json
import os
import socket
import subprocess
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass
from uuid import UUID, uuid4

import httpx
import pytest
from redis.asyncio import Redis
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.security import create_access_token
from app.core.webhook import SIGNATURE_HEADER, sign_webhook_payload
from app.models.order import Order, PaymentEvent
from app.models.user import User, UserRole
from app.services.location_service import remove_rider_locations, rider_online_key
from app.services.tracking_pubsub import order_tracking_channel

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("RUN_INTEGRATION_TESTS") != "1",
        reason="Set RUN_INTEGRATION_TESTS=1 with live PostgreSQL and Redis to run.",
    ),
]

_WEBHOOK_SECRET = "whsec_aiopen_r2_test"
_JWT_SECRET = "integration-test-jwt-secret-key-32-chars-min"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@dataclass
class LiveServer:
    base_url: str
    db_url: str
    redis_url: str
    redis: Redis
    created_user_ids: list[UUID]
    created_rider_ids: list[UUID]
    created_order_ids: list[UUID]


@pytest.fixture
async def live_server() -> AsyncIterator[LiveServer]:
    db_url = os.getenv(
        "TEST_DATABASE_URL",
        os.getenv("DATABASE_URL", "postgresql+asyncpg://tomato:tomato@localhost:5432/tomato_live"),
    )
    redis_url = os.getenv("TEST_REDIS_URL", os.getenv("REDIS_URL", "redis://localhost:6379/0"))
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"

    env = os.environ.copy()
    env.update(
        {
            "APP_ENV": "test",
            "DATABASE_URL": db_url,
            "REDIS_URL": redis_url,
            "JWT_SECRET": _JWT_SECRET,
            "PAYMENT_WEBHOOK_SECRET": _WEBHOOK_SECRET,
            "ENABLE_EVAL_ENDPOINTS": "true",
            "TRACKING_RECONCILE_INTERVAL_SECONDS": "0.5",
            "SSE_HEARTBEAT_SECONDS": "1.0",
            "RIDER_OFFLINE_TIMEOUT_SECONDS": "60",
            "OFFER_EXPIRY_SECONDS": "30",
        }
    )

    proc = subprocess.Popen(  # noqa: ASYNC220
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    redis_client = Redis.from_url(redis_url, decode_responses=True)
    created_user_ids: list[UUID] = []
    created_rider_ids: list[UUID] = []
    created_order_ids: list[UUID] = []

    try:
        async with httpx.AsyncClient() as probe:
            for _ in range(40):
                try:
                    if (
                        await probe.get(f"{base_url}/health/ready", timeout=1.0)
                    ).status_code == 200:
                        break
                except Exception:
                    await asyncio.sleep(0.25)
            else:
                raise RuntimeError("Live Uvicorn test server failed to start")

        yield LiveServer(
            base_url=base_url,
            db_url=db_url,
            redis_url=redis_url,
            redis=redis_client,
            created_user_ids=created_user_ids,
            created_rider_ids=created_rider_ids,
            created_order_ids=created_order_ids,
        )
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        if created_rider_ids:
            await remove_rider_locations(redis_client, created_rider_ids)
        eng = create_async_engine(db_url)
        async with eng.begin() as conn:
            if created_order_ids:
                await conn.execute(
                    delete(PaymentEvent).where(PaymentEvent.order_id.in_(created_order_ids))
                )
                await conn.execute(delete(Order).where(Order.id.in_(created_order_ids)))
            if created_user_ids:
                await conn.execute(delete(User).where(User.id.in_(created_user_ids)))
        await eng.dispose()
        await redis_client.aclose()


async def _pump_sse_events(
    response: httpx.Response,
    queue: asyncio.Queue[tuple[str, dict] | None],
) -> None:
    """Read SSE frames continuously into a queue so timeouts never cancel aiter_lines()."""
    event_name = "message"
    data_lines: list[str] = []
    try:
        async for line in response.aiter_lines():
            if line == "":
                if data_lines:
                    await queue.put((event_name, json.loads("\n".join(data_lines))))
                    event_name = "message"
                    data_lines = []
                continue
            if line.startswith(":"):
                continue
            if line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())
    finally:
        await queue.put(None)


async def _next_event(
    queue: asyncio.Queue[tuple[str, dict] | None],
    wait_seconds: float = 5.0,
) -> tuple[str, dict]:
    item = await asyncio.wait_for(queue.get(), timeout=wait_seconds)
    assert item is not None, "SSE stream closed unexpectedly"
    return item


async def _wait_pubsub_event(
    pubsub,
    expected_event: str,
    wait_seconds: float = 2.0,
) -> dict | None:
    """Loop get_message until matching JSON event arrives or deadline passes."""
    deadline = asyncio.get_running_loop().time() + wait_seconds
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return None
        msg = await pubsub.get_message(
            ignore_subscribe_messages=True,
            timeout=min(remaining, 0.2),
        )
        if msg is None:
            continue
        data = msg.get("data")
        if isinstance(data, str):
            parsed = json.loads(data)
            if parsed.get("event") == expected_event:
                return parsed


async def _send_payment(client: httpx.AsyncClient, base: str, order_id: str, amount: int) -> None:
    raw = json.dumps(
        {
            "id": f"evt-{uuid4().hex}",
            "type": "payment.succeeded",
            "data": {"order_id": order_id, "amount": amount},
        },
        separators=(",", ":"),
    ).encode("utf-8")
    sig, _ = sign_webhook_payload(raw, _WEBHOOK_SECRET)
    resp = await client.post(
        f"{base}/api/payments/webhook",
        content=raw,
        headers={"Content-Type": "application/json", SIGNATURE_HEADER: sig},
    )
    assert resp.status_code == 200, resp.text


async def test_sse_tracking_auth_events_eta_offline_reconnect_and_cleanup(
    live_server: LiveServer,
) -> None:
    base = live_server.base_url
    async with httpx.AsyncClient(timeout=15.0) as client:
        ev = (
            await client.post(
                f"{base}/api/eval/actors",
                json={
                    "riders": 1,
                    "restaurants": 1,
                    "customers": 2,
                    "near": {"lat": 22.5726, "lng": 88.3639},
                    "rider_capacity": 2,
                },
            )
        ).json()
        rider = ev["riders"][0]
        rest = ev["restaurants"][0]
        cust_1, cust_2 = ev["customers"]
        for b in ("riders", "restaurants", "customers"):
            for item in ev[b]:
                live_server.created_user_ids.append(UUID(item["id"]))
        live_server.created_rider_ids.append(UUID(rider["id"]))

        # Create admin directly for admin-tracking verification.
        from app.config import Settings

        admin_id = uuid4()
        live_server.created_user_ids.append(admin_id)
        eng = create_async_engine(live_server.db_url)
        async with eng.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO users (id, email, role, is_active) "
                    "VALUES (:id, :email, 'ADMIN', true)"
                ),
                {"id": admin_id, "email": f"admin-{admin_id}@example.com"},
            )
        admin_token = create_access_token(
            user_id=admin_id,
            role=UserRole.ADMIN,
            settings=Settings(_env_file=None, jwt_secret=_JWT_SECRET),  # type: ignore[call-arg]
        )

        # Create order 1 (tracked) and order 2 (same rider) and order 3 (unrelated).
        o1 = (
            await client.post(
                f"{base}/api/orders",
                headers={**_auth(cust_1["token"]), "Idempotency-Key": f"t1-{uuid4().hex}"},
                json={
                    "restaurant_id": rest["id"],
                    "total": 500,
                    "delivery_lat": 22.5926,
                    "delivery_lng": 88.3639,
                },
            )
        ).json()
        o2 = (
            await client.post(
                f"{base}/api/orders",
                headers={**_auth(cust_1["token"]), "Idempotency-Key": f"t2-{uuid4().hex}"},
                json={
                    "restaurant_id": rest["id"],
                    "total": 300,
                    "delivery_lat": 22.5926,
                    "delivery_lng": 88.3639,
                },
            )
        ).json()
        o3 = (
            await client.post(
                f"{base}/api/orders",
                headers={**_auth(cust_2["token"]), "Idempotency-Key": f"t3-{uuid4().hex}"},
                json={
                    "restaurant_id": rest["id"],
                    "total": 200,
                    "delivery_lat": 22.5926,
                    "delivery_lng": 88.3639,
                },
            )
        ).json()
        o1_id, o2_id, o3_id = o1["id"], o2["id"], o3["id"]
        live_server.created_order_ids.extend([UUID(o1_id), UUID(o2_id), UUID(o3_id)])

        # Authorization checks before stream starts.
        assert (await client.get(f"{base}/api/orders/{o1_id}/track")).status_code == 401
        assert (
            await client.get(f"{base}/api/orders/{o1_id}/track", headers=_auth(cust_2["token"]))
        ).status_code == 403
        assert (
            await client.get(f"{base}/api/orders/{uuid4()}/track", headers=_auth(cust_1["token"]))
        ).status_code == 404

        # Open real SSE stream for o1, verify headers & initial PLACED snapshot.
        async with client.stream(
            "GET",
            f"{base}/api/orders/{o1_id}/track",
            headers=_auth(cust_1["token"]),
        ) as stream:
            assert stream.status_code == 200
            assert "text/event-stream" in stream.headers["content-type"]
            assert "no-cache" in stream.headers["cache-control"]
            assert stream.headers.get("x-accel-buffering") == "no"

            gen: asyncio.Queue[tuple[str, dict] | None] = asyncio.Queue()
            pump_task = asyncio.create_task(_pump_sse_events(stream, gen))
            try:
                evt, snap = await _next_event(gen)
                assert evt == "snapshot"
                assert snap["order_id"] == o1_id
                assert snap["status"] == "PLACED"
                assert snap["rider_id"] is None
                assert snap["eta_seconds"] is None

                # Rolled-back transition (ACCEPT before payment) emits NO tracking event!
                bad_accept = await client.post(
                    f"{base}/api/orders/{o1_id}/status",
                    headers=_auth(rest["token"]),
                    json={"status": "ACCEPTED"},
                )
                assert bad_accept.status_code == 409
                with pytest.raises(TimeoutError):
                    await _next_event(gen, wait_seconds=0.6)

                # Payment webhook -> payment_update event.
                await _send_payment(client, base, o1_id, 500)
                evt, snap = await _next_event(gen)
                assert evt == "payment_update"
                assert snap["payment_status"] == "SUCCEEDED"

                # ACCEPTED -> status_update.
                assert (
                    await client.post(
                        f"{base}/api/orders/{o1_id}/status",
                        headers=_auth(rest["token"]),
                        json={"status": "ACCEPTED"},
                    )
                ).status_code == 200
                evt, snap = await _next_event(gen)
                assert evt == "status_update"
                assert snap["status"] == "ACCEPTED"

                # READY -> status_update with AWAITING_RIDER.
                assert (
                    await client.post(
                        f"{base}/api/orders/{o1_id}/status",
                        headers=_auth(rest["token"]),
                        json={"status": "READY"},
                    )
                ).status_code == 200
                evt, snap = await _next_event(gen)
                assert evt == "status_update"
                assert snap["status"] == "READY"
                assert snap["eta_reason"] == "AWAITING_RIDER"

                # Subscribe to o2 (same rider) and o3 (unrelated) channels to test fanout isolation.
                ps_o2 = live_server.redis.pubsub(ignore_subscribe_messages=True)
                ps_o3 = live_server.redis.pubsub(ignore_subscribe_messages=True)
                await ps_o2.subscribe(order_tracking_channel(UUID(o2_id)))
                await ps_o3.subscribe(order_tracking_channel(UUID(o3_id)))

                try:
                    # Pay o2 so DB constraint allows PICKED_UP on both o1 and o2.
                    await _send_payment(client, base, o2_id, 300)
                    # Assign rider to both o1 and o2 in DB + test location pings.
                    async with eng.begin() as conn:
                        await conn.execute(
                            text(
                                "UPDATE orders SET rider_id = :rid, status = 'PICKED_UP', "
                                "assigned_at = now(), picked_up_at = now(), updated_at = now() "
                                "WHERE id IN (:o1, :o2)"
                            ),
                            {"rid": UUID(rider["id"]), "o1": UUID(o1_id), "o2": UUID(o2_id)},
                        )
                    # Reconciliation picks up the missed DB update (no Pub/Sub sent)!
                    evt, snap = await _next_event(gen, wait_seconds=3.0)
                    assert evt == "status_update"
                    assert snap["status"] == "PICKED_UP"
                    assert snap["rider_id"] == rider["id"]

                    # First rider ping far from delivery.
                    assert (
                        await client.post(
                            f"{base}/api/riders/{rider['id']}/location",
                            headers=_auth(rider["token"]),
                            json={"lat": 22.5726, "lng": 88.3639},
                        )
                    ).status_code == 200
                    evt, snap_far = await _next_event(gen)
                    assert evt == "location_update"
                    assert snap_far["eta_seconds"] is not None

                    # Both o1 and o2 received location_update signal; unrelated o3 did NOT!
                    msg_o2 = await _wait_pubsub_event(ps_o2, "location_update", 2.0)
                    assert msg_o2 is not None
                    msg_o3 = await _wait_pubsub_event(ps_o3, "location_update", 0.3)
                    assert msg_o3 is None

                    # Second rider ping closer -> ETA decreases!
                    assert (
                        await client.post(
                            f"{base}/api/riders/{rider['id']}/location",
                            headers=_auth(rider["token"]),
                            json={"lat": 22.5876, "lng": 88.3639},
                        )
                    ).status_code == 200
                    evt, snap_near = await _next_event(gen)
                    assert evt == "location_update"
                    assert snap_near["eta_seconds"] < snap_far["eta_seconds"]

                    # Delete presence key -> reconciliation detects offline rider!
                    await live_server.redis.delete(rider_online_key(UUID(rider["id"])))
                    evt, snap_off = await _next_event(gen, wait_seconds=3.0)
                    assert snap_off["rider_online"] is False
                    assert snap_off["eta_seconds"] is None
                    assert snap_off["eta_reason"] == "RIDER_OFFLINE"
                finally:
                    await ps_o2.aclose()
                    await ps_o3.aclose()
            finally:
                pump_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await pump_task

        # After client disconnects, Redis Pub/Sub subscriber count returns to 0!
        await asyncio.sleep(0.3)
        numsub = await live_server.redis.pubsub_numsub(order_tracking_channel(UUID(o1_id)))
        assert dict(numsub)[order_tracking_channel(UUID(o1_id))] == 0

        # Admin can reconnect and see current state, then DELIVERED closes stream cleanly!
        async with client.stream(
            "GET",
            f"{base}/api/orders/{o1_id}/track",
            headers=_auth(admin_token),
        ) as admin_stream:
            assert admin_stream.status_code == 200
            admin_gen: asyncio.Queue[tuple[str, dict] | None] = asyncio.Queue()
            admin_pump = asyncio.create_task(_pump_sse_events(admin_stream, admin_gen))
            try:
                evt, reconn_snap = await _next_event(admin_gen)
                assert evt == "snapshot"
                assert reconn_snap["status"] == "PICKED_UP"
                assert reconn_snap["rider_online"] is False

                assert (
                    await client.post(
                        f"{base}/api/orders/{o1_id}/status",
                        headers=_auth(rider["token"]),
                        json={"status": "DELIVERED"},
                    )
                ).status_code == 200
                evt, final_snap = await _next_event(admin_gen)
                assert evt == "status_update"
                assert final_snap["status"] == "DELIVERED"
                assert final_snap["eta_seconds"] == 0
                # Stream closes cleanly after final terminal event (sentinel None).
                assert await asyncio.wait_for(admin_gen.get(), timeout=5.0) is None
            finally:
                admin_pump.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await admin_pump

        await eng.dispose()
