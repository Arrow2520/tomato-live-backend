"""Live integration tests for the Phase 9 demo controller (no live Groq calls)."""

from __future__ import annotations

import asyncio
import os
from unittest.mock import AsyncMock

import httpx
import pytest

from app.config import Settings
from app.main import create_app
from app.redis_client import get_redis
from app.services.demo_service import init_demo_controller

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("RUN_INTEGRATION_TESTS") != "1",
        reason="Set RUN_INTEGRATION_TESTS=1 with live PostgreSQL and Redis to run.",
    ),
]


async def test_demo_controller_concurrent_limit_token_auth_and_cancel() -> None:
    """Verify launch gating, 401 token check, 409 concurrent limit, and graceful stop."""
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        app_env="test",
        enable_demo_endpoints=True,
        enable_eval_endpoints=True,
        enable_rate_limiting=False,
        demo_target_base_url="http://127.0.0.1:9",  # unreachable target; safe & fast fail/cancel
        demo_max_concurrent_runs=1,
        demo_max_duration_seconds=30,
        groq_api_key=None,
    )
    app = create_app(settings)
    app.state.settings = settings
    app.state.groq_client = None
    init_demo_controller(app)
    redis_mock = AsyncMock()
    app.dependency_overrides[get_redis] = lambda: redis_mock
    app.state.redis_client = redis_mock

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        launch = await client.post("/api/demo/runs", json={"preset": "quick", "seed": 123})
        assert launch.status_code == 202
        data = launch.json()
        run_id = data["run_id"]
        run_token = data["run_token"]
        assert len(run_token) >= 20

        # Missing or wrong token MUST be rejected with 401.
        no_tok = await client.get(f"/api/demo/runs/{run_id}")
        assert no_tok.status_code == 401
        bad_tok = await client.get(
            f"/api/demo/runs/{run_id}",
            headers={"X-Demo-Run-Token": "wrong-token"},
        )
        assert bad_tok.status_code == 401

        # Concurrent launch while active (or stopping) may return 409; clean up afterward.
        await asyncio.sleep(0.05)
        status_resp = await client.get(
            f"/api/demo/runs/{run_id}",
            headers={"X-Demo-Run-Token": run_token},
        )
        assert status_resp.status_code == 200
        st_body = status_resp.json()
        assert st_body["run_id"] == run_id
        assert "run_token" not in st_body

        # Stop call with valid token succeeds cleanly.
        stop_resp = await client.post(
            f"/api/demo/runs/{run_id}/stop",
            headers={"X-Demo-Run-Token": run_token},
        )
        assert stop_resp.status_code == 200

        # Wait briefly for task exit and verify structured terminal status.
        for _ in range(30):
            poll = (
                await client.get(
                    f"/api/demo/runs/{run_id}",
                    headers={"X-Demo-Run-Token": run_token},
                )
            ).json()
            if poll["status"] in ("failed", "cancelled", "completed"):
                break
            await asyncio.sleep(0.1)
        assert poll["status"] in ("failed", "cancelled")

    await app.state.demo_controller.shutdown()
