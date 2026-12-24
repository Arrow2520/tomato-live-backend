"""Process-local asynchronous demo simulation controller.

Architecture & safety notes:
  - **Single-instance state:** Active and recent run records are held in process
    memory. Deploy the demo controller as a single API replica (never claim
    multi-replica state sharing).
  - **Zero duplicated simulation logic:** Reuses `scripts/simulator.py::SimulationEngine`
    directly, exercising the real HTTP APIs, HMAC-signed webhooks, Redis GEO pings,
    dispatch worker, and PostgreSQL state machine.
  - **Strict run isolation:** Every run receives a cryptographically random
    `run_token` checked in constant time (`hmac.compare_digest`) via the
    `X-Demo-Run-Token` header. Tokens are never logged or placed in URLs.
  - **Zero leaked credentials:** Synthetic actor JWTs, webhook secrets, JWT
    signing secrets, and Groq keys are never returned to clients.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import secrets
import sys
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from fastapi import FastAPI
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.exceptions import AppError
from app.models.order import (
    DispatchJob,
    DispatchJobStatus,
    Offer,
    OfferStatus,
    Order,
)
from app.schemas.demo import (
    DemoBatchSurgeStats,
    DemoOrderSummary,
    DemoPresetInfo,
    DemoPresetName,
    DemoRiderSummary,
    DemoRunStatus,
    DemoRunStatusResponse,
)
from app.services.location_service import remove_rider_locations

logger = logging.getLogger(__name__)

_SCRIPTS_DIR = str(Path(__file__).resolve().parents[2] / "scripts")
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from invariant_auditor import run_audit  # type: ignore[import-not-found]  # noqa: E402
from simulator import (  # type: ignore[import-not-found]  # noqa: E402
    SimulationConfig,
    SimulationEngine,
    SimulationEvent,
    SimulationResult,
)

_MAX_EVENTS_PER_RUN = 400
_MAX_RETAINED_RUNS = 5

PRESET_DEFINITIONS: dict[DemoPresetName, DemoPresetInfo] = {
    "quick": DemoPresetInfo(
        name="quick",
        label="Quick Demo",
        description="10 moving riders, 20 orders, accelerated delivery progression.",
        riders=10,
        orders=20,
        restaurants=4,
        customers=15,
        rider_capacity=2,
        arrival_window_seconds=6.0,
        ping_interval_seconds=5.0,
        timeout_seconds=90.0,
        sla_window_seconds=120.0,
    ),
    "standard": DemoPresetInfo(
        name="standard",
        label="Standard Simulation",
        description="100 moving riders, 200 orders, 5-second location pings.",
        riders=100,
        orders=200,
        restaurants=10,
        customers=200,
        rider_capacity=2,
        arrival_window_seconds=60.0,
        ping_interval_seconds=5.0,
        timeout_seconds=180.0,
        sla_window_seconds=120.0,
    ),
    "stress": DemoPresetInfo(
        name="stress",
        label="Evaluator Stress Test",
        description="100 riders, 300 orders targeting the 120-second evaluation window.",
        riders=100,
        orders=300,
        restaurants=10,
        customers=200,
        rider_capacity=2,
        arrival_window_seconds=90.0,
        ping_interval_seconds=5.0,
        timeout_seconds=240.0,
        sla_window_seconds=120.0,
    ),
}

_ACTIVE_STATUSES = frozenset({"starting", "running", "stopping"})


@dataclass(slots=True)
class DemoRunState:
    """Bounded process-local state for one isolated demo simulation run."""

    run_id: str
    run_token: str
    preset: DemoPresetName
    status: DemoRunStatus
    created_at: datetime
    started_mono: float
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration_seconds: float | None = None
    riders_target: int = 0
    orders_target: int = 0
    restaurants_target: int = 0
    customers_target: int = 0
    rider_capacity: int = 2
    orders: dict[str, DemoOrderSummary] = field(default_factory=dict)
    riders: dict[str, DemoRiderSummary] = field(default_factory=dict)
    customer_ids: list[str] = field(default_factory=list)
    events: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=_MAX_EVENTS_PER_RUN))
    event_seq: int = 0
    subscribers: set[asyncio.Queue[dict[str, Any] | None]] = field(default_factory=set)
    audit_latest: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    error_message: str | None = None
    counters: dict[str, Any] = field(default_factory=dict)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    engine: SimulationEngine | None = None
    task: asyncio.Task[None] | None = None

    def push_event(self, event_type: str, data: dict[str, Any]) -> None:
        self.event_seq += 1
        envelope = {
            "seq": self.event_seq,
            "event_type": event_type,
            "timestamp": datetime.now(tz=UTC).isoformat(),
            "run_id": self.run_id,
            "data": data,
        }
        self.events.append(envelope)
        for q in list(self.subscribers):
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(envelope)

    def notify_subscribers_done(self) -> None:
        for q in list(self.subscribers):
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(None)

    def recompute_counters(self) -> dict[str, Any]:
        counts = {
            "orders_target": self.orders_target,
            "orders_created": len(self.orders),
            "orders_paid": 0,
            "orders_awaiting_prep": 0,
            "orders_ready_awaiting_rider": 0,
            "orders_assigned": 0,
            "orders_picked_up": 0,
            "orders_delivered": 0,
            "online_riders": sum(1 for r in self.riders.values() if r.online),
            "total_riders": len(self.riders) or self.riders_target,
            "active_rider_slots": sum(r.active_order_count for r in self.riders.values()),
            "total_rider_capacity": sum(r.capacity for r in self.riders.values()),
        }
        latencies: list[float] = []
        for o in self.orders.values():
            if o.payment_status == "SUCCEEDED":
                counts["orders_paid"] += 1
            if o.status in ("PLACED", "ACCEPTED"):
                counts["orders_awaiting_prep"] += 1
            elif o.status == "READY" and o.rider_id is None:
                counts["orders_ready_awaiting_rider"] += 1
            elif o.status == "READY" and o.rider_id is not None:
                counts["orders_assigned"] += 1
            elif o.status == "PICKED_UP":
                counts["orders_picked_up"] += 1
                counts["orders_assigned"] += 1
            elif o.status == "DELIVERED":
                counts["orders_delivered"] += 1
                counts["orders_assigned"] += 1
            if o.ready_to_assign_ms is not None:
                latencies.append(o.ready_to_assign_ms)

        elapsed = (
            self.duration_seconds
            if self.duration_seconds is not None
            else max(0.001, time.monotonic() - self.started_mono)
        )
        counts["orders_per_second"] = round(counts["orders_delivered"] / elapsed, 2)
        if latencies:
            ordered = sorted(latencies)
            counts["observed_assign_latency_p50_ms"] = round(ordered[len(ordered) // 2], 1)
            counts["observed_assign_latency_p95_ms"] = round(
                ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))], 1
            )
        else:
            counts["observed_assign_latency_p50_ms"] = None
            counts["observed_assign_latency_p95_ms"] = None
        self.counters = counts
        return counts


class DemoController:
    """Manages bounded, isolated simulation runs inside a single API process."""

    def __init__(self) -> None:
        self._runs: dict[str, DemoRunState] = {}
        self._lock = asyncio.Lock()

    def allowed_presets(self, settings: Settings) -> list[DemoPresetInfo]:
        allowed = set(settings.parsed_demo_presets())
        return [
            preset
            for name, preset in PRESET_DEFINITIONS.items()
            if name in allowed
            and preset.riders <= settings.demo_max_riders
            and preset.orders <= settings.demo_max_orders
        ]

    def _prune_old_runs(self, retention_seconds: int) -> None:
        now = datetime.now(tz=UTC)
        removable: list[str] = []
        for run_id, run in self._runs.items():
            if run.status in _ACTIVE_STATUSES or run.finished_at is None:
                continue
            if (now - run.finished_at).total_seconds() >= retention_seconds:
                removable.append(run_id)
        for rid in removable:
            self._runs.pop(rid, None)

        finished = sorted(
            (r for r in self._runs.values() if r.status not in _ACTIVE_STATUSES),
            key=lambda r: r.created_at,
        )
        while len(finished) > _MAX_RETAINED_RUNS:
            oldest = finished.pop(0)
            self._runs.pop(oldest.run_id, None)

    def _active_count(self) -> int:
        return sum(1 for r in self._runs.values() if r.status in _ACTIVE_STATUSES)

    def authorize_run(self, run_id: str, provided_token: str | None) -> DemoRunState:
        run = self._runs.get(run_id)
        if run is None:
            raise AppError(
                status_code=404,
                code="DEMO_RUN_NOT_FOUND",
                message="Simulation run not found.",
            )
        if not provided_token or not hmac.compare_digest(run.run_token, provided_token):
            raise AppError(
                status_code=401,
                code="INVALID_DEMO_TOKEN",
                message="Valid X-Demo-Run-Token header is required for this simulation run.",
            )
        return run

    async def launch_run(
        self,
        *,
        preset_name: DemoPresetName,
        seed: int,
        settings: Settings,
        sessionmaker: async_sessionmaker[AsyncSession] | None = None,
        redis_client: Redis | None = None,
    ) -> DemoRunState:
        if not settings.enable_eval_endpoints:
            raise AppError(
                status_code=503,
                code="DEMO_PREREQUISITE_DISABLED",
                message=(
                    "Demo simulation requires ENABLE_EVAL_ENDPOINTS=true on the isolated "
                    "demo backend."
                ),
            )

        allowed = {p.name: p for p in self.allowed_presets(settings)}
        preset = allowed.get(preset_name)
        if preset is None:
            raise AppError(
                status_code=403,
                code="DEMO_PRESET_NOT_ALLOWED",
                message=f"Simulation preset '{preset_name}' is not allowed on this deployment.",
            )

        async with self._lock:
            self._prune_old_runs(settings.demo_run_retention_seconds)
            if self._active_count() >= settings.demo_max_concurrent_runs:
                raise AppError(
                    status_code=409,
                    code="DEMO_RUN_LIMIT_REACHED",
                    message=(
                        "Maximum concurrent simulation runs reached "
                        f"({settings.demo_max_concurrent_runs}). Stop the active run or wait."
                    ),
                )

            run_id = uuid.uuid4().hex[:12]
            run_token = secrets.token_urlsafe(32)
            now = datetime.now(tz=UTC)
            state = DemoRunState(
                run_id=run_id,
                run_token=run_token,
                preset=preset.name,
                status="starting",
                created_at=now,
                started_mono=time.monotonic(),
                riders_target=preset.riders,
                orders_target=preset.orders,
                restaurants_target=preset.restaurants,
                customers_target=preset.customers,
                rider_capacity=preset.rider_capacity,
            )

            timeout_s = min(float(settings.demo_max_duration_seconds), preset.timeout_seconds)
            sim_config = SimulationConfig(
                base_url=settings.demo_target_base_url,
                riders=preset.riders,
                orders=preset.orders,
                restaurants=preset.restaurants,
                customers=preset.customers,
                rider_capacity=preset.rider_capacity,
                arrival_window_seconds=preset.arrival_window_seconds,
                timeout_seconds=timeout_s,
                ping_interval_seconds=preset.ping_interval_seconds,
                offer_poll_interval_seconds=0.5,
                accept_delay_seconds=0.1,
                ready_delay_seconds=0.2,
                pickup_delay_seconds=1.2 if preset.name == "quick" else 1.0,
                delivery_delay_seconds=2.5 if preset.name == "quick" else 2.0,
                webhook_secret=settings.payment_webhook_secret,
                max_concurrency=32,
                seed=seed,
                audit_interval_seconds=5.0,
                sla_window_seconds=preset.sla_window_seconds,
                run_id=run_id,
            )

            async def _on_event(ev: SimulationEvent) -> None:
                self._apply_event(state, ev)

            async def _audit_hook(
                customer_ids: list[str],
                rider_ids: list[str],
                _order_ids: list[str],
            ) -> dict[str, Any]:
                state.customer_ids = list(customer_ids)
                report = await run_audit(
                    settings.database_url,
                    customer_ids=customer_ids,
                    rider_ids=rider_ids,
                    order_ids=None,
                )
                return report.to_dict()

            engine = SimulationEngine(
                sim_config,
                progress_callback=_on_event,
                audit_hook=_audit_hook,
            )
            state.engine = engine
            state.recompute_counters()
            self._runs[run_id] = state

            async def _runner() -> None:
                state.started_at = datetime.now(tz=UTC)
                state.status = "running"
                state.push_event("run_status", {"status": "running", "preset": state.preset})
                try:
                    sim_result: SimulationResult = await engine.run(cancel_event=state.cancel_event)
                    state.duration_seconds = sim_result.duration_seconds
                    state.result = sim_result.to_dict()
                    if sim_result.final_audit is not None:
                        state.audit_latest = sim_result.final_audit
                    if sim_result.cancelled or state.cancel_event.is_set():
                        state.status = "cancelled"
                    elif sim_result.unexpected_errors > 0 and sim_result.orders_delivered == 0:
                        state.status = "failed"
                        state.error_message = "; ".join(sim_result.failure_reasons[:3])
                    else:
                        state.status = "completed"
                except asyncio.CancelledError:
                    state.status = "cancelled"
                except Exception as exc:
                    logger.warning(
                        "Demo simulation run failed",
                        extra={"run_id": state.run_id, "error": type(exc).__name__},
                    )
                    state.status = "failed"
                    state.error_message = f"{type(exc).__name__}: {exc}"
                finally:
                    # engine.run() has already signalled stop_event and awaited all rider
                    # ping tasks and order tasks before returning here.
                    await _cleanup_demo_run_resources(
                        state=state,
                        redis_client=redis_client,
                        sessionmaker=sessionmaker,
                    )
                    state.finished_at = datetime.now(tz=UTC)
                    if state.duration_seconds is None:
                        state.duration_seconds = round(
                            max(0.001, time.monotonic() - state.started_mono), 2
                        )
                    state.recompute_counters()
                    state.push_event(
                        "run_status",
                        {
                            "status": state.status,
                            "duration_seconds": state.duration_seconds,
                            "error_message": state.error_message,
                        },
                    )
                    state.notify_subscribers_done()

            state.task = asyncio.create_task(_runner())
            return state

    def _apply_event(self, state: DemoRunState, ev: SimulationEvent) -> None:
        t = ev.event_type
        d = ev.data
        now_iso = ev.timestamp

        if t == "actors_provisioned":
            for rp in d.get("rider_positions", []):
                rid = str(rp["rider_id"])
                state.riders[rid] = DemoRiderSummary(
                    rider_id=rid,
                    lat=float(rp["lat"]),
                    lng=float(rp["lng"]),
                    capacity=int(rp["capacity"]),
                    active_order_count=0,
                    online=bool(rp.get("online", True)),
                    last_seen=now_iso,
                )
        elif t == "order_created":
            oid = str(d["order_id"])
            cid = str(d["customer_id"])
            if cid not in state.customer_ids:
                state.customer_ids.append(cid)
            state.orders[oid] = DemoOrderSummary(
                order_id=oid,
                restaurant_id=str(d["restaurant_id"]),
                customer_id=cid,
                total=float(d["total"]),
                status="PLACED",
                payment_status="PENDING",
                pickup_lat=float(d["pickup_lat"]),
                pickup_lng=float(d["pickup_lng"]),
                delivery_lat=float(d["delivery_lat"]),
                delivery_lng=float(d["delivery_lng"]),
                timeline=[{"event": "PLACED", "timestamp": now_iso}],
            )
        elif t == "order_paid":
            order = state.orders.get(str(d["order_id"]))
            if order is not None:
                order.payment_status = "SUCCEEDED"
                order.timeline.append({"event": "PAYMENT_SUCCEEDED", "timestamp": now_iso})
        elif t == "order_accepted":
            order = state.orders.get(str(d["order_id"]))
            if order is not None:
                order.status = "ACCEPTED"
                order.timeline.append({"event": "ACCEPTED", "timestamp": now_iso})
        elif t == "order_ready":
            order = state.orders.get(str(d["order_id"]))
            if order is not None:
                order.status = "READY"
                order.timeline.append({"event": "READY", "timestamp": now_iso})
        elif t == "order_assigned":
            order = state.orders.get(str(d["order_id"]))
            rid = str(d["rider_id"])
            if order is not None:
                order.rider_id = rid
                order.batch_id = str(d["batch_id"]) if d.get("batch_id") else None
                order.batch_sequence = d.get("batch_sequence")
                order.ready_to_assign_ms = d.get("ready_to_assign_ms")
                order.timeline.append({"event": "ASSIGNED", "timestamp": now_iso, "rider_id": rid})
            rider = state.riders.get(rid)
            if rider is not None:
                rider.active_order_count = min(rider.capacity, rider.active_order_count + 1)
        elif t == "order_picked_up":
            order = state.orders.get(str(d["order_id"]))
            if order is not None:
                order.status = "PICKED_UP"
                order.timeline.append({"event": "PICKED_UP", "timestamp": now_iso})
            rider = state.riders.get(str(d.get("rider_id", "")))
            if rider is not None and d.get("lat") is not None:
                rider.lat = float(d["lat"])
                rider.lng = float(d["lng"])
                rider.last_seen = now_iso
        elif t == "order_delivered":
            order = state.orders.get(str(d["order_id"]))
            rid = str(d.get("rider_id", ""))
            if order is not None:
                order.status = "DELIVERED"
                order.timeline.append({"event": "DELIVERED", "timestamp": now_iso})
            rider = state.riders.get(rid)
            if rider is not None:
                rider.active_order_count = max(0, rider.active_order_count - 1)
                if d.get("lat") is not None:
                    rider.lat = float(d["lat"])
                    rider.lng = float(d["lng"])
                    rider.last_seen = now_iso
        elif t == "rider_location":
            rid = str(d["rider_id"])
            rider = state.riders.get(rid)
            if rider is not None:
                rider.lat = float(d["lat"])
                rider.lng = float(d["lng"])
                rider.online = bool(d.get("online", True))
                rider.active_order_count = int(
                    d.get("active_order_count", rider.active_order_count)
                )
                rider.last_seen = str(d.get("last_seen", now_iso))
        elif t == "audit":
            snap = d.get("snapshot")
            if isinstance(snap, dict):
                state.audit_latest = snap

        # Defense in depth: never store or emit secret config keys or tokens in events.
        safe_data = {
            k: v
            for k, v in d.items()
            if k not in ("webhook_secret", "run_token", "token", "jwt_secret")
        }
        if t == "started" and isinstance(safe_data.get("config"), dict):
            safe_data["config"] = {
                k: v for k, v in safe_data["config"].items() if k != "webhook_secret"
            }
        state.recompute_counters()
        state.push_event(t, safe_data)

    async def stop_run(self, run: DemoRunState) -> DemoRunState:
        if run.status in ("starting", "running"):
            run.status = "stopping"
            run.cancel_event.set()
            run.push_event("run_status", {"status": "stopping"})
        return run

    async def shutdown(self) -> None:
        tasks: list[asyncio.Task[None]] = []
        for run in list(self._runs.values()):
            if run.status in _ACTIVE_STATUSES:
                run.cancel_event.set()
                if run.task is not None and not run.task.done():
                    tasks.append(run.task)
        if tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True),
                    timeout=10.0,
                )
            except TimeoutError:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    async def build_status_response(
        self,
        run: DemoRunState,
        sessionmaker: async_sessionmaker[AsyncSession] | None,
    ) -> DemoRunStatusResponse:
        batch_surge = await _query_batch_surge_stats(sessionmaker, run.customer_ids)
        elapsed = (
            run.duration_seconds
            if run.duration_seconds is not None
            else round(max(0.0, time.monotonic() - run.started_mono), 2)
        )
        return DemoRunStatusResponse(
            run_id=run.run_id,
            preset=run.preset,
            status=run.status,
            created_at=run.created_at,
            started_at=run.started_at,
            finished_at=run.finished_at,
            elapsed_seconds=elapsed,
            counters=run.recompute_counters(),
            orders=list(run.orders.values()),
            riders=list(run.riders.values()),
            recent_events=[e for e in run.events if e["event_type"] != "rider_location"][-80:],
            audit_latest=run.audit_latest,
            batch_surge=batch_surge,
            result=run.result,
            error_message=run.error_message,
        )


async def _cleanup_demo_run_resources(
    *,
    state: DemoRunState,
    redis_client: Redis | None,
    sessionmaker: async_sessionmaker[AsyncSession] | None,
) -> None:
    """Safely remove ONLY this simulation run's Redis rider presence/GEO entries
    and cancel any orphaned open offers/dispatch jobs from interrupted runs.

    Preserves all historical order, payment, offer, and audit records. Never
    flushes Redis or modifies unrelated actors/evaluation data.
    """
    raw_rider_ids: set[str] = set(state.riders.keys())
    raw_customer_ids: set[str] = set(state.customer_ids)
    if state.engine is not None:
        raw_rider_ids.update(state.engine.get_rider_ids())
        raw_customer_ids.update(state.engine.get_customer_ids())

    for rider in state.riders.values():
        rider.online = False

    rider_uuids: list[UUID] = []
    for rid in raw_rider_ids:
        with contextlib.suppress(ValueError):
            rider_uuids.append(UUID(rid))

    if redis_client is not None and rider_uuids:
        try:
            await remove_rider_locations(redis_client, rider_uuids)
            logger.info(
                "Cleaned up demo run Redis rider entries",
                extra={"run_id": state.run_id, "rider_count": len(rider_uuids)},
            )
        except (RedisError, OSError, TypeError) as exc:
            logger.warning(
                "Failed to clean up demo run Redis rider entries",
                extra={"run_id": state.run_id, "error": type(exc).__name__},
            )

    customer_uuids: list[UUID] = []
    for cid in raw_customer_ids:
        with contextlib.suppress(ValueError):
            customer_uuids.append(UUID(cid))

    if sessionmaker is not None and customer_uuids:
        try:
            order_id_subq = select(Order.id).where(Order.customer_id.in_(customer_uuids))
            async with sessionmaker() as session:
                offer_res = await session.execute(
                    update(Offer)
                    .where(
                        Offer.order_id.in_(order_id_subq),
                        Offer.status == OfferStatus.PENDING,
                    )
                    .values(status=OfferStatus.CANCELLED, cancelled_at=func.now())
                )
                job_res = await session.execute(
                    update(DispatchJob)
                    .where(
                        DispatchJob.order_id.in_(order_id_subq),
                        DispatchJob.status.in_(
                            (DispatchJobStatus.PENDING, DispatchJobStatus.PROCESSING)
                        ),
                    )
                    .values(
                        status=DispatchJobStatus.CANCELLED,
                        lease_token=None,
                        lease_expires_at=None,
                        last_error=f"Cancelled on demo run {state.run_id} exit ({state.status}).",
                    )
                )
                await session.commit()
                cancelled_offers = int(offer_res.rowcount or 0)
                cancelled_jobs = int(job_res.rowcount or 0)
                if cancelled_offers or cancelled_jobs:
                    logger.info(
                        "Cancelled orphaned demo offers/dispatch jobs on run exit",
                        extra={
                            "run_id": state.run_id,
                            "cancelled_offers": cancelled_offers,
                            "cancelled_jobs": cancelled_jobs,
                        },
                    )
        except (SQLAlchemyError, OSError, ValueError) as exc:
            logger.warning(
                "Failed to cancel orphaned demo offers/dispatch jobs",
                extra={"run_id": state.run_id, "error": type(exc).__name__},
            )


async def _query_batch_surge_stats(
    sessionmaker: async_sessionmaker[AsyncSession] | None,
    customer_ids: list[str],
) -> DemoBatchSurgeStats | None:
    if sessionmaker is None or not customer_ids:
        return None
    try:
        cust_uuids = [UUID(cid) for cid in customer_ids]
        async with sessionmaker() as session:
            row = (
                await session.execute(
                    select(
                        func.count().filter(Offer.is_batched.is_(True)),
                        func.count().filter(
                            Offer.is_batched.is_(True),
                            Offer.status == OfferStatus.ACCEPTED,
                        ),
                        func.count(func.distinct(Order.batch_id)).filter(
                            Order.batch_id.isnot(None)
                        ),
                        func.avg(Offer.estimated_route_km).filter(
                            Offer.is_batched.is_(True),
                            Offer.status == OfferStatus.ACCEPTED,
                        ),
                        func.avg(Offer.estimated_detour_km).filter(
                            Offer.is_batched.is_(True),
                            Offer.status == OfferStatus.ACCEPTED,
                        ),
                        func.count().filter(Offer.surge_priority_boost > 0),
                        func.max(Offer.surge_ratio),
                        func.max(Offer.surge_priority_boost),
                    )
                    .select_from(Offer)
                    .join(Order, Order.id == Offer.order_id)
                    .where(Order.customer_id.in_(cust_uuids))
                )
            ).one()
        return DemoBatchSurgeStats(
            batched_offers_total=int(row[0] or 0),
            batched_offers_accepted=int(row[1] or 0),
            distinct_batch_ids=int(row[2] or 0),
            avg_route_km=round(float(row[3]), 3) if row[3] is not None else None,
            avg_detour_km=round(float(row[4]), 3) if row[4] is not None else None,
            surge_boosted_offers=int(row[5] or 0),
            max_surge_ratio=round(float(row[6]), 3) if row[6] is not None else None,
            max_surge_boost=round(float(row[7]), 3) if row[7] is not None else None,
        )
    except (SQLAlchemyError, ValueError, OSError) as exc:
        logger.debug(
            "Unable to query demo batch/surge stats",
            extra={"error": type(exc).__name__},
        )
        return None


def init_demo_controller(app: FastAPI) -> None:
    app.state.demo_controller = DemoController()


async def close_demo_controller(app: FastAPI) -> None:
    controller: DemoController | None = getattr(app.state, "demo_controller", None)
    if controller is not None:
        await controller.shutdown()
