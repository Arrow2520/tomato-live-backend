"""Payment webhook API endpoint."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.webhook import SIGNATURE_HEADER
from app.database import get_db_session
from app.redis_client import get_redis
from app.schemas.common import ErrorResponse
from app.schemas.payments import PaymentWebhookResponse
from app.services.payment_service import process_payment_webhook

router = APIRouter(prefix="/api/payments", tags=["Payments"])


@router.post(
    "/webhook",
    response_model=PaymentWebhookResponse,
    responses={
        400: {"model": ErrorResponse, "description": "Unsupported event or amount mismatch"},
        401: {"model": ErrorResponse, "description": "Missing, invalid, or expired signature"},
        404: {"model": ErrorResponse, "description": "Referenced order not found"},
        409: {"model": ErrorResponse, "description": "Replay, already paid, or cancelled order"},
        422: {"model": ErrorResponse, "description": "Invalid webhook JSON payload"},
    },
    summary="Process signed payment webhook",
)
async def payment_webhook_endpoint(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    redis_client: Annotated[Redis, Depends(get_redis)],
    x_signature: Annotated[str | None, Header(alias=SIGNATURE_HEADER)] = None,
) -> PaymentWebhookResponse:
    """Verify HMAC-SHA256 signature on raw bytes and record successful order payment."""
    raw_body = await request.body()
    settings: Settings = request.app.state.settings
    return await process_payment_webhook(
        session,
        raw_body=raw_body,
        signature_header=x_signature,
        settings=settings,
        redis_client=redis_client,
    )
