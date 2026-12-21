"""Authenticated Server-Sent Events (SSE) live order tracking endpoint."""

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.auth import bearer_scheme
from app.redis_client import get_redis
from app.schemas.common import ErrorResponse
from app.services.tracking_pubsub import (
    format_sse_event,
    format_sse_heartbeat,
    order_tracking_channel,
)
from app.services.tracking_service import (
    TERMINAL_TRACKING_STATUSES,
    authorize_tracking_stream,
    build_tracking_snapshot,
    classify_snapshot_change,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/orders", tags=["Tracking"])

_SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}
_POLL_SLICE_SECONDS = 1.0


async def _safe_close_pubsub(pubsub, channel: str) -> None:
    if pubsub is None:
        return
    with contextlib.suppress(Exception):
        await pubsub.unsubscribe(channel)
    with contextlib.suppress(Exception):
        await pubsub.aclose()


@router.get(
    "/{order_id}/track",
    response_class=StreamingResponse,
    responses={
        200: {
            "content": {"text/event-stream": {}},
            "description": "Live order tracking Server-Sent Events stream",
        },
        401: {"model": ErrorResponse, "description": "Authentication required"},
        403: {"model": ErrorResponse, "description": "Not permitted to track this order"},
        404: {"model": ErrorResponse, "description": "Order not found"},
    },
    summary="Stream live order tracking updates via SSE",
)
async def track_order_endpoint(
    order_id: UUID,
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    redis_client: Annotated[Redis, Depends(get_redis)],
) -> StreamingResponse:
    """Authenticate before streaming and emit trusted real-time order snapshots.

    Intentionally does NOT depend on `get_db_session` or `get_current_user` so no
    PostgreSQL connection remains checked out for the lifetime of the SSE stream.
    """
    settings: Settings = request.app.state.settings
    sessionmaker: async_sessionmaker[AsyncSession] = request.app.state.db_sessionmaker
    raw_token = (
        credentials.credentials
        if credentials is not None and credentials.scheme.lower() == "bearer"
        else None
    )

    # Short-lived auth/authz check; DB connection returns to the pool before streaming starts.
    _user_id, token_expires_at = await authorize_tracking_stream(
        sessionmaker,
        order_id=order_id,
        raw_token=raw_token,
        settings=settings,
    )

    channel = order_tracking_channel(order_id)

    async def event_stream() -> AsyncIterator[str]:
        pubsub = None
        last_snapshot = None
        now_mono = time.monotonic()
        next_reconcile = now_mono + settings.tracking_reconcile_interval_seconds
        next_heartbeat = now_mono + settings.sse_heartbeat_seconds
        next_resubscribe = now_mono

        async def _try_subscribe() -> object | None:
            ps = redis_client.pubsub(ignore_subscribe_messages=True)
            try:
                await ps.subscribe(channel)
                return ps
            except (RedisError, OSError) as exc:
                logger.warning(
                    "Redis Pub/Sub subscribe failed; falling back to periodic reconciliation",
                    extra={"order_id": str(order_id), "error": type(exc).__name__},
                )
                await _safe_close_pubsub(ps, channel)
                return None

        try:
            # Subscribe BEFORE reading the initial snapshot to eliminate snapshot->subscribe race.
            pubsub = await _try_subscribe()
            if pubsub is None:
                next_resubscribe = time.monotonic() + settings.tracking_reconcile_interval_seconds

            try:
                initial = await build_tracking_snapshot(
                    sessionmaker,
                    redis_client,
                    order_id=order_id,
                    settings=settings,
                )
            except (SQLAlchemyError, OSError):
                err_json = json.dumps(
                    {
                        "error": {
                            "code": "TRACKING_UNAVAILABLE",
                            "message": "Tracking data is temporarily unavailable.",
                        }
                    }
                )
                yield format_sse_event("tracking_unavailable", err_json)
                return

            if initial is None:
                err_json = json.dumps(
                    {
                        "error": {
                            "code": "ORDER_NOT_FOUND",
                            "message": "Order not found.",
                        }
                    }
                )
                yield format_sse_event("tracking_unavailable", err_json)
                return

            last_snapshot = initial
            yield format_sse_event("snapshot", initial.model_dump_json())

            if initial.status in TERMINAL_TRACKING_STATUSES:
                return

            while True:
                if await request.is_disconnected():
                    return

                if datetime.now(tz=UTC) >= token_expires_at:
                    err_json = json.dumps(
                        {
                            "error": {
                                "code": "TOKEN_EXPIRED",
                                "message": "Authentication token has expired.",
                            }
                        }
                    )
                    yield format_sse_event("auth_expired", err_json)
                    return

                now_mono = time.monotonic()
                if pubsub is None and now_mono >= next_resubscribe:
                    pubsub = await _try_subscribe()
                    next_resubscribe = now_mono + settings.tracking_reconcile_interval_seconds

                wait_timeout = min(
                    _POLL_SLICE_SECONDS,
                    max(0.05, next_reconcile - now_mono),
                    max(0.05, next_heartbeat - now_mono),
                )

                got_signal = False
                if pubsub is not None:
                    try:
                        message = await pubsub.get_message(
                            ignore_subscribe_messages=True,
                            timeout=wait_timeout,
                        )
                        got_signal = message is not None
                    except (RedisError, OSError) as exc:
                        logger.warning(
                            "Redis Pub/Sub read failed; will retry subscription",
                            extra={"order_id": str(order_id), "error": type(exc).__name__},
                        )
                        await _safe_close_pubsub(pubsub, channel)
                        pubsub = None
                        next_resubscribe = time.monotonic() + (
                            settings.tracking_reconcile_interval_seconds
                        )
                        await asyncio.sleep(wait_timeout)
                else:
                    await asyncio.sleep(wait_timeout)

                now_mono = time.monotonic()
                should_refresh = got_signal or now_mono >= next_reconcile

                if should_refresh:
                    next_reconcile = now_mono + settings.tracking_reconcile_interval_seconds
                    try:
                        current = await build_tracking_snapshot(
                            sessionmaker,
                            redis_client,
                            order_id=order_id,
                            settings=settings,
                        )
                    except (SQLAlchemyError, OSError):
                        err_json = json.dumps(
                            {
                                "error": {
                                    "code": "TRACKING_UNAVAILABLE",
                                    "message": "Tracking data is temporarily unavailable.",
                                }
                            }
                        )
                        yield format_sse_event("tracking_unavailable", err_json)
                        return

                    if current is None:
                        return

                    event_name = classify_snapshot_change(last_snapshot, current)
                    if event_name is not None:
                        last_snapshot = current
                        next_heartbeat = now_mono + settings.sse_heartbeat_seconds
                        yield format_sse_event(event_name, current.model_dump_json())
                        if current.status in TERMINAL_TRACKING_STATUSES:
                            return

                if now_mono >= next_heartbeat:
                    next_heartbeat = now_mono + settings.sse_heartbeat_seconds
                    yield format_sse_heartbeat()
        finally:
            await _safe_close_pubsub(pubsub, channel)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )
