"""Tests for liveness, readiness, docs, request ID, and configuration defaults."""

from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.config import Settings


async def test_service_root_returns_links(client: httpx.AsyncClient) -> None:
    response = await client.get("/")

    assert response.status_code == 200
    body = response.json()
    assert body["service"] == "Tomato Live API"
    assert body["status"] == "ok"
    assert body["docs"] == "/docs"
    assert body["redoc"] == "/redoc"
    assert body["openapi"] == "/openapi.json"
    assert body["health"] == "/health"
    assert body["readiness"] == "/health/ready"
    assert "frontend_url" in body
    assert body["github"] == "https://github.com/Arrow2520/tomato-live-backend"


async def test_health_liveness_returns_ok(client: httpx.AsyncClient) -> None:
    response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert "x-request-id" in response.headers
    assert len(response.headers["x-request-id"]) > 0


async def test_health_echoes_incoming_request_id(client: httpx.AsyncClient) -> None:
    response = await client.get("/health", headers={"X-Request-ID": "req-12345"})

    assert response.status_code == 200
    assert response.headers["x-request-id"] == "req-12345"


async def test_docs_and_openapi_available(client: httpx.AsyncClient) -> None:
    docs_response = await client.get("/docs")
    openapi_response = await client.get("/openapi.json")

    assert docs_response.status_code == 200
    assert openapi_response.status_code == 200
    schema = openapi_response.json()
    assert "/health" in schema["paths"]
    assert "/health/ready" in schema["paths"]


async def test_readiness_returns_ready_when_dependencies_ok(client: httpx.AsyncClient) -> None:
    with (
        patch("app.api.health.check_db_health", AsyncMock(return_value=(True, None))),
        patch("app.api.health.check_redis_health", AsyncMock(return_value=(True, None))),
    ):
        response = await client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "checks": {
            "database": {"status": "ok"},
            "redis": {"status": "ok"},
        },
    }


@pytest.mark.parametrize(
    ("db_ok", "redis_ok", "expected_missing"),
    [
        (False, True, ["database"]),
        (True, False, ["redis"]),
        (False, False, ["database", "redis"]),
    ],
)
async def test_readiness_returns_503_when_dependency_unavailable(
    client: httpx.AsyncClient,
    db_ok: bool,
    redis_ok: bool,
    expected_missing: list[str],
) -> None:
    with (
        patch("app.api.health.check_db_health", AsyncMock(return_value=(db_ok, "unreachable"))),
        patch(
            "app.api.health.check_redis_health",
            AsyncMock(return_value=(redis_ok, "unreachable")),
        ),
    ):
        response = await client.get("/health/ready")

    assert response.status_code == 503
    body = response.json()
    assert set(body.keys()) == {"error"}
    assert body["error"]["code"] == "SERVICE_UNAVAILABLE"
    for dependency in expected_missing:
        assert dependency in body["error"]["message"]


def test_settings_defaults() -> None:
    settings = Settings(_env_file=None, GROQ_API_KEY="   ")  # type: ignore[call-arg]

    assert settings.dispatch_radius_km == 5.0
    assert settings.offer_expiry_seconds == 30
    assert settings.rider_offline_timeout_seconds == 60
    assert settings.payment_webhook_tolerance_seconds == 300
    assert settings.enable_eval_endpoints is False
    assert settings.groq_api_key is None
