"""Asynchronous Groq SDK client lifecycle management."""

import logging

from fastapi import FastAPI
from groq import AsyncGroq

from app.config import Settings

logger = logging.getLogger(__name__)


def init_groq(app: FastAPI, settings: Settings) -> None:
    """Initialize AsyncGroq on app.state when GROQ_API_KEY is configured."""
    if not settings.groq_api_key:
        app.state.groq_client = None
        return

    app.state.groq_client = AsyncGroq(
        api_key=settings.groq_api_key,
        timeout=settings.groq_timeout_seconds,
        max_retries=settings.groq_max_retries,
    )
    logger.info(
        "Initialized Groq async client",
        extra={
            "model": settings.groq_model,
            "timeout_seconds": settings.groq_timeout_seconds,
            "max_retries": settings.groq_max_retries,
        },
    )


async def close_groq(app: FastAPI) -> None:
    """Close the AsyncGroq HTTP client cleanly during application shutdown."""
    client: AsyncGroq | None = getattr(app.state, "groq_client", None)
    if client is not None:
        await client.close()
        app.state.groq_client = None
