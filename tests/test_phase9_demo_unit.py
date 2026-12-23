"""Unit tests for Phase 9 demo controller gating, security, CORS, and schemas."""

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from app.config import Settings
from app.core.exceptions import AppError
from app.main import create_app
from app.redis_client import get_redis
from app.schemas.demo import DemoRunCreateRequest
from app.services.demo_service import DemoController, init_demo_controller


def test_phase9_config_defaults_and_cors_parsing() -> None:
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert s.enable_demo_endpoints is False
    assert s.demo_max_concurrent_runs == 1
    assert s.demo_max_riders == 100
    assert s.demo_max_orders == 300
    assert "http://localhost:5173" in s.parsed_cors_origins()

    # Wildcard '*' is stripped from explicit CORS allowlist.
    s_wild = Settings(
        _env_file=None,  # type: ignore[call-arg]
        cors_allow_origins="*, http://localhost:5173/, https://tomato.vercel.app/",
    )
    assert s_wild.parsed_cors_origins() == ["http://localhost:5173", "https://tomato.vercel.app"]


def test_demo_create_request_forbids_arbitrary_fields() -> None:
    ok = DemoRunCreateRequest(preset="quick", seed=7)
    assert ok.preset == "quick"

    with pytest.raises(ValidationError):
        DemoRunCreateRequest.model_validate({"preset": "quick", "base_url": "http://evil.internal"})
    with pytest.raises(ValidationError):
        DemoRunCreateRequest.model_validate({"preset": "quick", "webhook_secret": "stolen"})
    with pytest.raises(ValidationError):
        DemoRunCreateRequest.model_validate({"preset": "unlimited"})


async def test_demo_endpoints_return_404_when_disabled(
    app: FastAPI,
    client: httpx.AsyncClient,
) -> None:
    init_demo_controller(app)
    assert (await client.get("/api/demo/config")).status_code == 404
    assert (await client.post("/api/demo/runs", json={"preset": "quick"})).status_code == 404
    assert (await client.get("/api/demo/runs/abc")).status_code == 404
    assert (await client.post("/api/demo/runs/abc/stop")).status_code == 404


async def test_demo_controller_requires_eval_and_enforces_presets_and_tokens() -> None:
    ctrl = DemoController()

    # Requires ENABLE_EVAL_ENDPOINTS=true even when demo endpoints are enabled.
    settings_no_eval = Settings(
        _env_file=None,  # type: ignore[call-arg]
        enable_demo_endpoints=True,
        enable_eval_endpoints=False,
    )
    with pytest.raises(AppError) as exc_info:
        await ctrl.launch_run(preset_name="quick", seed=1, settings=settings_no_eval)
    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "DEMO_PREREQUISITE_DISABLED"

    # Rejects preset excluded by DEMO_ALLOWED_PRESETS.
    settings_quick_only = Settings(
        _env_file=None,  # type: ignore[call-arg]
        enable_demo_endpoints=True,
        enable_eval_endpoints=True,
        demo_allowed_presets="quick",
    )
    with pytest.raises(AppError) as exc_preset:
        await ctrl.launch_run(preset_name="stress", seed=1, settings=settings_quick_only)
    assert exc_preset.value.status_code == 403
    assert exc_preset.value.code == "DEMO_PRESET_NOT_ALLOWED"

    # Unknown run_id returns 404.
    with pytest.raises(AppError) as exc_missing:
        ctrl.authorize_run("nonexistent", "bad-token")
    assert exc_missing.value.status_code == 404


async def test_demo_api_cors_and_token_isolation() -> None:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        enable_demo_endpoints=True,
        enable_eval_endpoints=True,
        enable_rate_limiting=False,
        demo_allowed_presets="quick,standard",
        cors_allow_origins="http://localhost:5173",
    )
    app = create_app(settings)
    app.state.settings = settings
    init_demo_controller(app)
    redis_mock = AsyncMock()
    app.dependency_overrides[get_redis] = lambda: redis_mock
    app.state.redis_client = redis_mock
    app.state.db_engine = MagicMock()

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        cfg = await client.get(
            "/api/demo/config",
            headers={"Origin": "http://localhost:5173"},
        )
        assert cfg.status_code == 200
        assert cfg.headers.get("access-control-allow-origin") == "http://localhost:5173"
        assert cfg.headers.get("access-control-allow-credentials") != "true"
        body = cfg.json()
        assert body["enabled"] is True
        assert [p["name"] for p in body["presets"]] == ["quick", "standard"]

        # Disallowed origin does not receive ACAO header.
        evil = await client.get(
            "/api/demo/config",
            headers={"Origin": "https://attacker.example"},
        )
        assert evil.headers.get("access-control-allow-origin") is None

        # OpenAPI exposes demo routes cleanly.
        paths = (await client.get("/openapi.json")).json()["paths"]
        assert "/api/demo/runs" in paths
        assert "/api/demo/runs/{run_id}" in paths
        assert "/api/demo/runs/{run_id}/events" in paths
        assert "/api/demo/runs/{run_id}/stop" in paths
