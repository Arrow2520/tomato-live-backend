"""Evaluation actor provisioning endpoint (gated by ENABLE_EVAL_ENDPOINTS)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.exceptions import AppError
from app.database import get_db_session
from app.redis_client import get_redis
from app.schemas.common import ErrorResponse
from app.schemas.eval import EvalActorsRequest, EvalActorsResponse
from app.services.eval_service import provision_eval_actors

router = APIRouter(prefix="/api/eval", tags=["Evaluation"])


@router.post(
    "/actors",
    response_model=EvalActorsResponse,
    responses={
        404: {"model": ErrorResponse, "description": "Evaluation endpoints disabled"},
        422: {"model": ErrorResponse, "description": "Validation error"},
        503: {"model": ErrorResponse, "description": "Database or Redis unavailable"},
    },
    summary="Provision temporary evaluation actors",
)
async def create_eval_actors(
    payload: EvalActorsRequest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    redis_client: Annotated[Redis, Depends(get_redis)],
) -> EvalActorsResponse:
    """Create evaluation riders, restaurants, and customers when enabled."""
    settings: Settings = request.app.state.settings
    if not settings.enable_eval_endpoints:
        raise AppError(
            status_code=404,
            code="NOT_FOUND",
            message="Evaluation endpoints are disabled.",
        )

    return await provision_eval_actors(
        session,
        redis_client,
        payload,
        settings,
    )
