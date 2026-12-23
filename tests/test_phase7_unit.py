"""Unit tests for Phase 7 simulator helpers, rate limiting, and OpenAPI responses."""

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from pydantic import ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError

from app.config import Settings
from app.core.exceptions import AppError
from app.core.rate_limit import (
    RATE_LIMIT_KEY_PREFIX,
    enforce_rate_limit,
    get_client_ip,
    rate_limit_key,
)
from app.core.webhook import verify_webhook_signature
from app.main import create_app

_SCRIPTS_DIR = str(Path(__file__).resolve().parents[1] / "scripts")
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from simulator import (  # noqa: E402
    LatencySummary,
    SimulationConfig,
    SimulationEngine,
    sign_webhook_bytes,
)


def test_rate_limit_config_defaults_and_validation() -> None:
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert s.enable_rate_limiting is True
    assert s.auth_requests_per_minute == 60
    assert s.order_creation_requests_per_minute == 120
    assert s.rider_location_requests_per_minute == 120
    assert s.support_requests_per_minute == 30

    with pytest.raises(ValidationError):
        Settings(_env_file=None, auth_requests_per_minute=0)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        Settings(_env_file=None, order_creation_requests_per_minute=-5)  # type: ignore[call-arg]


def test_rate_limit_keys_are_isolated_from_geo_and_tracking() -> None:
    key = rate_limit_key("location", "user:123")
    assert key.startswith(f"{RATE_LIMIT_KEY_PREFIX}:")
    assert not key.startswith("riders:")
    assert not key.startswith("rider:")
    assert not key.startswith("order:")


def test_get_client_ip_ignores_spoofable_forwarded_headers() -> None:
    req = MagicMock()
    req.client = MagicMock(host="203.0.113.10")
    req.headers = {"x-forwarded-for": "1.2.3.4", "x-real-ip": "5.6.7.8"}
    assert get_client_ip(req) == "203.0.113.10"

    req_no_client = MagicMock()
    req_no_client.client = None
    assert get_client_ip(req_no_client) == "unknown"


async def test_enforce_rate_limit_allows_throttles_and_fails_open() -> None:
    redis_mock = AsyncMock()
    response_headers: dict[str, str] = {}
    fake_response = MagicMock(headers=response_headers)

    # Disabled: never calls Redis.
    await enforce_rate_limit(
        redis_mock,
        enabled=False,
        scope="orders",
        identifier="user:1",
        limit=1,
        response=fake_response,
    )
    redis_mock.eval.assert_not_awaited()

    # Allowed request within limit.
    redis_mock.eval.return_value = [1, 59_500]
    await enforce_rate_limit(
        redis_mock,
        enabled=True,
        scope="orders",
        identifier="user:1",
        limit=2,
        response=fake_response,
    )
    assert response_headers["X-RateLimit-Limit"] == "2"
    assert response_headers["X-RateLimit-Remaining"] == "1"

    # Over limit raises HTTP 429 with Retry-After and standard error code.
    redis_mock.eval.return_value = [3, 42_100]
    with pytest.raises(AppError) as exc_info:
        await enforce_rate_limit(
            redis_mock,
            enabled=True,
            scope="orders",
            identifier="user:1",
            limit=2,
        )
    assert exc_info.value.status_code == 429
    assert exc_info.value.code == "RATE_LIMITED"
    assert exc_info.value.headers is not None
    assert exc_info.value.headers["Retry-After"] == "43"

    # Redis outage fails open cleanly without blocking traffic.
    redis_mock.eval.side_effect = RedisConnectionError("redis down")
    await enforce_rate_limit(
        redis_mock,
        enabled=True,
        scope="orders",
        identifier="user:1",
        limit=2,
    )


def test_simulator_webhook_signature_matches_backend_verifier() -> None:
    secret = "whsec_aiopen_r2_test"
    payload = {
        "id": "evt-unit-1",
        "type": "payment.succeeded",
        "data": {"order_id": "00000000-0000-0000-0000-000000000001", "amount": 500},
    }
    raw_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    sig_header = sign_webhook_bytes(raw_body, secret, timestamp=1_700_000_000)

    verified_ts = verify_webhook_signature(
        raw_body,
        sig_header,
        secret=secret,
        tolerance_seconds=300,
        now=1_700_000_010,
    )
    assert verified_ts == 1_700_000_000


def test_latency_summary_percentiles() -> None:
    empty = LatencySummary.from_samples([])
    assert empty.count == 0
    assert empty.p50_ms is None

    summary = LatencySummary.from_samples([100.0, 200.0, 300.0, 400.0, 500.0])
    assert summary.count == 5
    assert summary.min_ms == 100.0
    assert summary.p50_ms == 300.0
    assert summary.max_ms == 500.0
    assert summary.mean_ms == 300.0


async def test_simulator_engine_emits_events_and_supports_cancellation() -> None:
    events: list[str] = []

    def _on_event(ev) -> None:
        events.append(ev.event_type)

    async def _mock_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/eval/actors":
            return httpx.Response(
                200,
                json={
                    "riders": [{"id": "r1", "token": "t-r1", "capacity": 2}],
                    "restaurants": [{"id": "rest1", "token": "t-rest1"}],
                    "customers": [{"id": "c1", "token": "t-c1"}],
                },
            )
        if request.url.path.endswith("/location"):
            return httpx.Response(200, json={"rider_id": "r1"})
        if request.url.path.endswith("/offers"):
            return httpx.Response(200, json={"offers": []})
        return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "not found"}})

    cfg = SimulationConfig(
        base_url="http://mock.local",
        riders=1,
        orders=1,
        restaurants=1,
        customers=1,
        rider_capacity=2,
        arrival_window_seconds=10.0,
        timeout_seconds=10.0,
        ping_interval_seconds=5.0,
        offer_poll_interval_seconds=1.0,
    )
    engine = SimulationEngine(cfg, progress_callback=_on_event)
    cancel_event = asyncio.Event()

    async def _cancel_soon() -> None:
        await asyncio.sleep(0.35)
        cancel_event.set()

    # Patch AsyncClient transport solely for this unit test.
    orig_client = httpx.AsyncClient

    def _patched_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(_mock_handler)
        return orig_client(*args, **kwargs)

    import simulator as sim_mod

    sim_mod.httpx.AsyncClient = _patched_client  # type: ignore[misc]
    try:
        cancel_task = asyncio.create_task(_cancel_soon())
        result = await engine.run(cancel_event=cancel_event)
        await cancel_task
    finally:
        sim_mod.httpx.AsyncClient = orig_client  # type: ignore[misc]

    assert result.cancelled is True
    assert result.passed is False
    assert "started" in events
    assert "actors_provisioned" in events
    assert "completed" in events


def test_openapi_documents_429_on_rate_limited_routes() -> None:
    app = create_app(Settings(_env_file=None))  # type: ignore[call-arg]
    paths = app.openapi()["paths"]
    for path in (
        "/api/auth/register",
        "/api/auth/login",
        "/api/orders",
        "/api/riders/{rider_id}/location",
        "/api/support/ask",
    ):
        assert "429" in paths[path]["post"]["responses"]
