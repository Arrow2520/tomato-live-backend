"""Unit tests for Phase 9 demo controller gating, security, CORS, and schemas."""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from app.config import Settings
from app.core.exceptions import AppError
from app.main import create_app
from app.redis_client import get_redis
from app.schemas.demo import DemoRiderSummary, DemoRunCreateRequest
from app.services.demo_service import (
    DemoController,
    DemoRunState,
    _cleanup_demo_run_resources,
    init_demo_controller,
)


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


async def test_cleanup_removes_only_run_riders_and_cancels_orphaned_jobs() -> None:
    """Verify post-run cleanup is strictly scoped to the finished run's riders and orders."""
    from datetime import UTC, datetime

    rider_1 = str(uuid4())
    rider_2 = str(uuid4())
    cust_1 = str(uuid4())

    state = DemoRunState(
        run_id="run-cleanup-1",
        run_token="tok",
        preset="quick",
        status="cancelled",
        created_at=datetime.now(tz=UTC),
        started_mono=0.0,
        riders_target=2,
        orders_target=1,
        restaurants_target=1,
        customers_target=1,
        rider_capacity=2,
        customer_ids=[cust_1],
        riders={
            rider_1: DemoRiderSummary(rider_id=rider_1, lat=22.57, lng=88.36, capacity=2),
            rider_2: DemoRiderSummary(rider_id=rider_2, lat=22.58, lng=88.37, capacity=2),
        },
    )

    redis_mock = MagicMock()
    exec_result = MagicMock()
    exec_result.rowcount = 1
    session = AsyncMock()
    session.execute = AsyncMock(return_value=exec_result)
    session.commit = AsyncMock()

    cm = AsyncMock()
    cm.__aenter__.return_value = session
    cm.__aexit__.return_value = None
    sessionmaker = MagicMock(return_value=cm)

    with patch(
        "app.services.demo_service.remove_rider_locations",
        new_callable=AsyncMock,
    ) as mock_remove:
        await _cleanup_demo_run_resources(
            state=state,
            redis_client=redis_mock,
            sessionmaker=sessionmaker,
        )

    mock_remove.assert_awaited_once()
    removed_ids = {str(uid) for uid in mock_remove.await_args.args[1]}
    assert removed_ids == {rider_1, rider_2}
    assert all(not r.online for r in state.riders.values())
    # Cancels orphaned pending offers + pending/processing dispatch jobs inside one tx.
    assert session.execute.await_count == 2
    session.commit.assert_awaited_once()


async def test_two_consecutive_demo_runs_clean_up_between_runs() -> None:
    """Verify two back-to-back demo runs leave no stale rider presence across runs."""
    import asyncio
    from types import SimpleNamespace

    ctrl = DemoController()
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        enable_demo_endpoints=True,
        enable_eval_endpoints=True,
        demo_allowed_presets="quick",
        demo_max_concurrent_runs=1,
    )

    run_rider_sets = [[str(uuid4()), str(uuid4())], [str(uuid4()), str(uuid4())]]
    active_redis_riders: set[str] = set()
    stale_seen_on_run2: list[str] = []

    call_idx = {"n": 0}

    class _FakeEngine:
        def __init__(self, config, progress_callback=None, audit_hook=None):  # type: ignore[no-untyped-def]
            self._idx = call_idx["n"]
            call_idx["n"] += 1
            self._rids = run_rider_sets[self._idx]
            self._cids = [str(uuid4())]

        def get_rider_ids(self) -> list[str]:
            return list(self._rids)

        def get_customer_ids(self) -> list[str]:
            return list(self._cids)

        async def run(self, cancel_event=None):  # type: ignore[no-untyped-def]
            if self._idx == 1:
                stale_seen_on_run2.extend(sorted(active_redis_riders))
            active_redis_riders.update(self._rids)
            await asyncio.sleep(0.01)
            return SimpleNamespace(
                duration_seconds=0.05,
                cancelled=False,
                unexpected_errors=0,
                orders_delivered=20,
                failure_reasons=[],
                final_audit={"ok": True, "total_violations": 0, "checks": []},
                to_dict=lambda: {"orders_delivered": 20, "duration_seconds": 0.05},
            )

    async def _fake_remove(_redis, rider_uuids):  # type: ignore[no-untyped-def]
        for uid in rider_uuids:
            active_redis_riders.discard(str(uid))

    with (
        patch("app.services.demo_service.SimulationEngine", _FakeEngine),
        patch("app.services.demo_service.remove_rider_locations", side_effect=_fake_remove),
    ):
        r1 = await ctrl.launch_run(
            preset_name="quick", seed=1, settings=settings, redis_client=MagicMock()
        )
        assert r1.task is not None
        await r1.task
        assert r1.status == "completed"
        assert active_redis_riders == set()

        # Immediately launch run 2 — zero stale riders from run 1 remain.
        r2 = await ctrl.launch_run(
            preset_name="quick", seed=2, settings=settings, redis_client=MagicMock()
        )
        assert r2.task is not None
        await r2.task
        assert r2.status == "completed"
        assert stale_seen_on_run2 == []
        assert active_redis_riders == set()
        assert r1.run_id != r2.run_id
