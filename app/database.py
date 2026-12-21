"""Asynchronous SQLAlchemy 2.0 engine and session management."""

import asyncio
import logging
from collections.abc import AsyncIterator

from fastapi import FastAPI, Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import Settings

logger = logging.getLogger(__name__)

HEALTHCHECK_TIMEOUT_SECONDS = 3.0


def create_engine_and_sessionmaker(
    database_url: str,
    *,
    echo: bool = False,
) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    """Create a pooled async SQLAlchemy engine and matching sessionmaker."""
    engine = create_async_engine(
        database_url,
        echo=echo,
        pool_pre_ping=True,
        pool_size=10,
        max_overflow=20,
        pool_recycle=1800,
    )
    sessionmaker = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    return engine, sessionmaker


def init_db(app: FastAPI, settings: Settings) -> None:
    """Attach the async SQLAlchemy engine and sessionmaker to application state."""
    engine, sessionmaker = create_engine_and_sessionmaker(
        settings.database_url,
        echo=settings.debug,
    )
    app.state.db_engine = engine
    app.state.db_sessionmaker = sessionmaker


async def close_db(app: FastAPI) -> None:
    """Dispose the async SQLAlchemy engine cleanly during shutdown."""
    engine: AsyncEngine | None = getattr(app.state, "db_engine", None)
    if engine is not None:
        await engine.dispose()


async def get_db_session(request: Request) -> AsyncIterator[AsyncSession]:
    """Yield a request-scoped async SQLAlchemy session."""
    sessionmaker: async_sessionmaker[AsyncSession] = request.app.state.db_sessionmaker
    async with sessionmaker() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


async def check_db_health(engine: AsyncEngine) -> tuple[bool, str | None]:
    """Verify PostgreSQL connectivity with a bounded SELECT 1 probe."""

    async def _probe() -> None:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

    try:
        await asyncio.wait_for(_probe(), timeout=HEALTHCHECK_TIMEOUT_SECONDS)
        return True, None
    except Exception as exc:
        logger.warning("Database readiness check failed", extra={"error": type(exc).__name__})
        return False, "unreachable"
