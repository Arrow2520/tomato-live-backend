"""Standalone asynchronous dispatch worker (`python -m app.workers.dispatch_worker`)."""

import asyncio
import contextlib
import logging
import signal

from redis.asyncio import Redis
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, get_settings
from app.core.logging import configure_logging
from app.database import create_engine_and_sessionmaker
from app.redis_client import create_redis_resources
from app.services.dispatch_service import claim_jobs, process_claimed_job

logger = logging.getLogger("app.workers.dispatch")


async def run_worker_cycle(
    sessionmaker: async_sessionmaker[AsyncSession],
    redis_client: Redis,
    settings: Settings,
    *,
    max_jobs: int | None = None,
) -> list[str]:
    """Claim and process up to `max_jobs` due dispatch jobs concurrently."""
    batch_size = max_jobs if max_jobs is not None else settings.dispatch_worker_concurrency
    claims = await claim_jobs(
        sessionmaker,
        batch_size=batch_size,
        lease_seconds=settings.dispatch_lease_seconds,
        redis_client=redis_client,
        settings=settings,
    )
    if not claims:
        return []

    semaphore = asyncio.Semaphore(settings.dispatch_worker_concurrency)

    async def _run_one(claim) -> str:
        async with semaphore:
            return await process_claimed_job(sessionmaker, redis_client, claim, settings)

    return await asyncio.gather(*(_run_one(claim) for claim in claims))


async def run_dispatch_worker(settings: Settings | None = None) -> None:
    """Run the continuous polling dispatch worker with graceful signal shutdown."""
    resolved = settings or get_settings()
    configure_logging(debug=resolved.debug)

    engine, sessionmaker = create_engine_and_sessionmaker(resolved.database_url, echo=False)
    redis_pool, redis_client = create_redis_resources(resolved.redis_url)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            # Windows event loops do not support add_signal_handler for SIGTERM.
            signal.signal(sig, lambda *_args: loop.call_soon_threadsafe(stop_event.set))

    logger.info(
        "Starting Tomato Live dispatch worker",
        extra={
            "concurrency": resolved.dispatch_worker_concurrency,
            "poll_interval_seconds": resolved.dispatch_poll_interval_seconds,
            "lease_seconds": resolved.dispatch_lease_seconds,
            "offer_expiry_seconds": resolved.offer_expiry_seconds,
            "dispatch_radius_km": resolved.dispatch_radius_km,
            "offer_retry_cooldown_seconds": resolved.offer_retry_cooldown_seconds,
        },
    )

    try:
        while not stop_event.is_set():
            try:
                outcomes = await run_worker_cycle(sessionmaker, redis_client, resolved)
                if outcomes:
                    logger.info(
                        "Processed dispatch batch",
                        extra={"count": len(outcomes), "outcomes": outcomes},
                    )
                    continue
            except (SQLAlchemyError, OSError) as exc:
                logger.warning(
                    "Dispatch worker poll cycle failed",
                    extra={"error": type(exc).__name__},
                )
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        stop_event.wait(),
                        timeout=resolved.dispatch_error_backoff_seconds,
                    )
                continue

            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    stop_event.wait(),
                    timeout=resolved.dispatch_poll_interval_seconds,
                )
    finally:
        logger.info("Shutting down Tomato Live dispatch worker")
        await redis_client.aclose()
        await redis_pool.disconnect()
        await engine.dispose()


def main() -> None:
    """CLI entrypoint for `python -m app.workers.dispatch_worker`."""
    asyncio.run(run_dispatch_worker())


if __name__ == "__main__":
    main()
