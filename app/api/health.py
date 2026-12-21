"""Liveness and readiness probe endpoints."""

import asyncio

from fastapi import APIRouter, Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.exceptions import AppError
from app.database import check_db_health
from app.redis_client import check_redis_health
from app.schemas.common import DependencyStatus, ErrorResponse, HealthResponse, ReadinessResponse

router = APIRouter(tags=["Health"])


@router.get(
    "/health",
    response_model=HealthResponse,
    summary="Liveness check",
)
async def health_check() -> HealthResponse:
    """Confirm the API process is running."""
    return HealthResponse(status="ok")


@router.get(
    "/health/ready",
    response_model=ReadinessResponse,
    responses={503: {"model": ErrorResponse, "description": "Required dependency unavailable"}},
    summary="Readiness check",
)
async def readiness_check(request: Request) -> ReadinessResponse:
    """Verify PostgreSQL and Redis connectivity."""
    engine: AsyncEngine = request.app.state.db_engine
    redis_client: Redis = request.app.state.redis_client

    (db_ok, _), (redis_ok, _) = await asyncio.gather(
        check_db_health(engine),
        check_redis_health(redis_client),
    )

    unavailable: list[str] = []
    if not db_ok:
        unavailable.append("database")
    if not redis_ok:
        unavailable.append("redis")

    if unavailable:
        deps = ", ".join(unavailable)
        raise AppError(
            status_code=503,
            code="SERVICE_UNAVAILABLE",
            message=f"Required dependencies unavailable: {deps}.",
        )

    return ReadinessResponse(
        status="ready",
        checks={
            "database": DependencyStatus(status="ok"),
            "redis": DependencyStatus(status="ok"),
        },
    )
