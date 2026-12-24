"""Gated interactive demo simulation controller endpoints (`/api/demo/*`).

All endpoints return HTTP 404 when `ENABLE_DEMO_ENDPOINTS=false` (default).
Run-scoped endpoints require the `X-Demo-Run-Token` header returned on launch.
Tokens are never accepted via URL query parameters and never logged.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Annotated
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, Header, Request, Response, status
from fastapi.responses import JSONResponse, StreamingResponse
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.exceptions import AppError
from app.core.rate_limit import enforce_rate_limit, get_client_ip
from app.redis_client import get_redis
from app.schemas.common import ErrorResponse
from app.schemas.demo import (
    DemoConfigResponse,
    DemoRunCreateRequest,
    DemoRunCreateResponse,
    DemoRunStatusResponse,
    DemoStopResponse,
    DemoSupportRequest,
)
from app.services.demo_service import DemoController

router = APIRouter(prefix="/api/demo", tags=["Demo"])

_SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}


def _require_demo_enabled(request: Request) -> tuple[Settings, DemoController]:
    settings: Settings = request.app.state.settings
    if not settings.enable_demo_endpoints:
        raise AppError(
            status_code=404,
            code="NOT_FOUND",
            message="Demo endpoints are disabled.",
        )
    controller: DemoController | None = getattr(request.app.state, "demo_controller", None)
    if controller is None:
        raise AppError(
            status_code=503,
            code="DEMO_UNAVAILABLE",
            message="Demo controller is not initialized.",
        )
    return settings, controller


@router.get(
    "/config",
    response_model=DemoConfigResponse,
    responses={404: {"model": ErrorResponse, "description": "Demo endpoints disabled"}},
    summary="Inspect allowed demo simulation presets (non-secret)",
)
async def get_demo_config(request: Request) -> DemoConfigResponse:
    settings, controller = _require_demo_enabled(request)
    presets = controller.allowed_presets(settings)
    default_preset = presets[0].name if presets else "quick"
    return DemoConfigResponse(
        enabled=True,
        default_preset=default_preset,
        max_concurrent_runs=settings.demo_max_concurrent_runs,
        presets=presets,
    )


@router.post(
    "/runs",
    response_model=DemoRunCreateResponse,
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        403: {"model": ErrorResponse, "description": "Preset not allowed"},
        404: {"model": ErrorResponse, "description": "Demo endpoints disabled"},
        409: {"model": ErrorResponse, "description": "Concurrent run limit reached"},
        429: {"model": ErrorResponse, "description": "Launch rate limit exceeded"},
        503: {"model": ErrorResponse, "description": "Prerequisite unavailable"},
    },
    summary="Launch an isolated synthetic simulation run",
)
async def create_demo_run(
    payload: DemoRunCreateRequest,
    request: Request,
    response: Response,
    redis_client: Annotated[Redis, Depends(get_redis)],
) -> DemoRunCreateResponse:
    settings, controller = _require_demo_enabled(request)
    await enforce_rate_limit(
        redis_client,
        enabled=settings.enable_rate_limiting,
        scope="demo_launch",
        identifier=f"ip:{get_client_ip(request)}",
        limit=settings.demo_launch_requests_per_minute,
        response=response,
    )
    sessionmaker: async_sessionmaker[AsyncSession] | None = getattr(
        request.app.state, "db_sessionmaker", None
    )
    run = await controller.launch_run(
        preset_name=payload.preset,
        seed=payload.seed,
        settings=settings,
        sessionmaker=sessionmaker,
        redis_client=redis_client,
    )
    return DemoRunCreateResponse(
        run_id=run.run_id,
        run_token=run.run_token,
        preset=run.preset,
        status=run.status,
        created_at=run.created_at,
        riders=run.riders_target,
        orders=run.orders_target,
        restaurants=run.restaurants_target,
        customers=run.customers_target,
        rider_capacity=run.rider_capacity,
    )


@router.get(
    "/runs/{run_id}",
    response_model=DemoRunStatusResponse,
    responses={
        401: {"model": ErrorResponse, "description": "Missing or invalid X-Demo-Run-Token"},
        404: {"model": ErrorResponse, "description": "Demo endpoints disabled or run not found"},
    },
    summary="Get live status and metrics for a simulation run",
)
async def get_demo_run(
    run_id: str,
    request: Request,
    x_demo_run_token: Annotated[str | None, Header(alias="X-Demo-Run-Token")] = None,
) -> DemoRunStatusResponse:
    _settings, controller = _require_demo_enabled(request)
    run = controller.authorize_run(run_id, x_demo_run_token)
    sessionmaker: async_sessionmaker[AsyncSession] | None = getattr(
        request.app.state, "db_sessionmaker", None
    )
    return await controller.build_status_response(run, sessionmaker)


@router.get(
    "/runs/{run_id}/events",
    response_class=StreamingResponse,
    responses={
        200: {"content": {"text/event-stream": {}}},
        401: {"model": ErrorResponse, "description": "Missing or invalid X-Demo-Run-Token"},
        404: {"model": ErrorResponse, "description": "Demo endpoints disabled or run not found"},
    },
    summary="Stream aggregate simulation progress events via SSE",
)
async def stream_demo_run_events(
    run_id: str,
    request: Request,
    x_demo_run_token: Annotated[str | None, Header(alias="X-Demo-Run-Token")] = None,
) -> StreamingResponse:
    _settings, controller = _require_demo_enabled(request)
    run = controller.authorize_run(run_id, x_demo_run_token)

    async def event_stream() -> AsyncIterator[str]:
        queue: asyncio.Queue[dict | None] = asyncio.Queue(maxsize=200)
        run.subscribers.add(queue)
        try:
            # Replay bounded recent non-location history first so reconnecting clients catch up.
            for hist_event in list(run.events)[-50:]:
                yield f"event: {hist_event['event_type']}\ndata: {json.dumps(hist_event)}\n\n"

            if run.status in ("completed", "failed", "cancelled"):
                return

            while True:
                if await request.is_disconnected():
                    return
                try:
                    ev = await asyncio.wait_for(queue.get(), timeout=15.0)
                except TimeoutError:
                    yield ": heartbeat\n\n"
                    continue
                if ev is None:
                    return
                yield f"event: {ev['event_type']}\ndata: {json.dumps(ev)}\n\n"
        finally:
            run.subscribers.discard(queue)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


@router.post(
    "/runs/{run_id}/stop",
    response_model=DemoStopResponse,
    responses={
        401: {"model": ErrorResponse, "description": "Missing or invalid X-Demo-Run-Token"},
        404: {"model": ErrorResponse, "description": "Demo endpoints disabled or run not found"},
    },
    summary="Request graceful cancellation of a running simulation",
)
async def stop_demo_run(
    run_id: str,
    request: Request,
    x_demo_run_token: Annotated[str | None, Header(alias="X-Demo-Run-Token")] = None,
) -> DemoStopResponse:
    _settings, controller = _require_demo_enabled(request)
    run = controller.authorize_run(run_id, x_demo_run_token)
    updated = await controller.stop_run(run)
    return DemoStopResponse(run_id=updated.run_id, status=updated.status)


@router.get(
    "/runs/{run_id}/orders/{order_id}/track",
    response_class=StreamingResponse,
    responses={
        200: {"content": {"text/event-stream": {}}},
        401: {"model": ErrorResponse, "description": "Missing or invalid X-Demo-Run-Token"},
        404: {"model": ErrorResponse, "description": "Run or order not found"},
    },
    summary="Proxy live SSE tracking for one order belonging to the demo run",
)
async def proxy_demo_order_tracking(
    run_id: str,
    order_id: UUID,
    request: Request,
    x_demo_run_token: Annotated[str | None, Header(alias="X-Demo-Run-Token")] = None,
) -> StreamingResponse:
    settings, controller = _require_demo_enabled(request)
    run = controller.authorize_run(run_id, x_demo_run_token)
    oid_str = str(order_id)
    if oid_str not in run.orders or run.engine is None:
        raise AppError(
            status_code=404,
            code="ORDER_NOT_FOUND",
            message="Order does not belong to this simulation run.",
        )
    cust_token = run.engine.get_order_customer_token(oid_str)
    if not cust_token:
        raise AppError(
            status_code=404,
            code="ORDER_NOT_FOUND",
            message="Order tracking identity is unavailable.",
        )

    target_url = f"{settings.demo_target_base_url.rstrip('/')}/api/orders/{oid_str}/track"

    async def upstream_sse() -> AsyncIterator[bytes]:
        async with (
            httpx.AsyncClient(timeout=httpx.Timeout(None, connect=10.0)) as client,
            client.stream(
                "GET",
                target_url,
                headers={"Authorization": f"Bearer {cust_token}"},
            ) as upstream,
        ):
            if upstream.status_code != 200:
                payload = json.dumps(
                    {
                        "error": {
                            "code": "TRACKING_UNAVAILABLE",
                            "message": f"Upstream tracking returned HTTP {upstream.status_code}.",
                        }
                    }
                )
                yield f"event: tracking_unavailable\ndata: {payload}\n\n".encode()
                return
            async for chunk in upstream.aiter_bytes():
                if await request.is_disconnected():
                    return
                if chunk:
                    yield chunk

    return StreamingResponse(
        upstream_sse(),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


@router.post(
    "/runs/{run_id}/orders/{order_id}/support",
    responses={
        401: {"model": ErrorResponse, "description": "Missing or invalid X-Demo-Run-Token"},
        404: {"model": ErrorResponse, "description": "Run or order not found"},
    },
    summary="Proxy grounded AI support question for one order belonging to the demo run",
)
async def proxy_demo_order_support(
    run_id: str,
    order_id: UUID,
    payload: DemoSupportRequest,
    request: Request,
    x_demo_run_token: Annotated[str | None, Header(alias="X-Demo-Run-Token")] = None,
) -> JSONResponse:
    settings, controller = _require_demo_enabled(request)
    run = controller.authorize_run(run_id, x_demo_run_token)
    oid_str = str(order_id)
    if oid_str not in run.orders or run.engine is None:
        raise AppError(
            status_code=404,
            code="ORDER_NOT_FOUND",
            message="Order does not belong to this simulation run.",
        )
    cust_token = run.engine.get_order_customer_token(oid_str)
    if not cust_token:
        raise AppError(
            status_code=404,
            code="ORDER_NOT_FOUND",
            message="Order support identity is unavailable.",
        )

    target_url = f"{settings.demo_target_base_url.rstrip('/')}/api/support/ask"
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            upstream = await client.post(
                target_url,
                json={"order_id": oid_str, "question": payload.question},
                headers={"Authorization": f"Bearer {cust_token}"},
            )
    except httpx.HTTPError as exc:
        raise AppError(
            status_code=503,
            code="SUPPORT_UNAVAILABLE",
            message="Support service is temporarily unavailable.",
        ) from exc

    return JSONResponse(status_code=upstream.status_code, content=upstream.json())
