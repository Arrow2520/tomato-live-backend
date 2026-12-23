"""FastAPI application factory and lifespan management."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.auth import router as auth_router
from app.api.demo import router as demo_router
from app.api.eval import router as eval_router
from app.api.health import router as health_router
from app.api.orders import router as orders_router
from app.api.payments import router as payments_router
from app.api.riders import router as riders_router
from app.api.support import router as support_router
from app.api.tracking import router as tracking_router
from app.config import Settings, get_settings
from app.core.exceptions import register_exception_handlers
from app.core.logging import configure_logging
from app.core.middleware import RequestIDMiddleware
from app.database import close_db, init_db
from app.groq_client import close_groq, init_groq
from app.redis_client import close_redis, init_redis
from app.services.demo_service import close_demo_controller, init_demo_controller

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the FastAPI application instance."""
    resolved_settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(debug=resolved_settings.debug)
        app.state.settings = resolved_settings
        logger.info(
            "Starting Tomato Live API",
            extra={
                "app_env": resolved_settings.app_env,
                "version": resolved_settings.app_version,
                "eval_endpoints_enabled": resolved_settings.enable_eval_endpoints,
            },
        )
        init_db(app, resolved_settings)
        init_redis(app, resolved_settings)
        init_groq(app, resolved_settings)
        init_demo_controller(app)
        try:
            yield
        finally:
            logger.info("Shutting down Tomato Live API")
            await close_demo_controller(app)
            await close_groq(app)
            await close_redis(app)
            await close_db(app)

    application = FastAPI(
        title=resolved_settings.app_name,
        description="Production-oriented food delivery dispatch and live tracking backend.",
        version=resolved_settings.app_version,
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        lifespan=lifespan,
    )

    application.state.settings = resolved_settings
    cors_origins = resolved_settings.parsed_cors_origins()
    if cors_origins:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=False,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=[
                "Authorization",
                "Content-Type",
                "Idempotency-Key",
                "X-Request-ID",
                "X-Demo-Run-Token",
            ],
            expose_headers=[
                "X-Request-ID",
                "Retry-After",
                "X-RateLimit-Limit",
                "X-RateLimit-Remaining",
                "X-RateLimit-Reset",
            ],
        )
    application.add_middleware(RequestIDMiddleware)
    register_exception_handlers(application)
    application.include_router(health_router)
    application.include_router(auth_router)
    application.include_router(eval_router)
    application.include_router(orders_router)
    application.include_router(payments_router)
    application.include_router(riders_router)
    application.include_router(tracking_router)
    application.include_router(support_router)
    application.include_router(demo_router)

    return application


app = create_app()
