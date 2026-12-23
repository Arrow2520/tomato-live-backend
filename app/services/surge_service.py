"""Lightweight local demand-to-supply surge-aware dispatch priority service.

Operational priority ONLY — never alters customer fees, order totals, or nearest
eligible rider selection for an individual order.

Algorithm:
  1. Look ahead at up to `surge_max_batch_lookahead` due `dispatch_jobs`.
  2. Bucket their order pickup coordinates into coarse grid cells
     (`floor(lat / grid_size_deg)`, `floor(lng / grid_size_deg)`).
  3. Query local unassigned READY demand counts for the active bounding box.
  4. Query Redis GEO once per distinct active cell (NOT once per order) and batch
     check rider capacity in PostgreSQL to measure available online rider supply.
  5. Compute `ratio = demand / available_supply` (or bounded `min(demand, 10.0)`
     when supply == 0) and a bounded priority boost:
        boost = clamp((ratio - threshold) / threshold, 0, 1) * max_priority_boost
  6. Sort due jobs by `priority_score = wait_seconds + boost` descending.
     Because `boost` is strictly capped by `surge_max_priority_boost`, an older
     order always overtakes a newer surge order once `wait_seconds > max_boost`
     — preventing starvation mathematically.
  7. On any Redis or query failure, log a warning and fall back to FIFO claiming.
"""

import logging
import math
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.repositories.dispatch_repository import (
    DueDispatchCandidate,
    get_candidate_snapshots,
    get_local_demand_counts,
)
from app.services.location_service import find_nearby_online_riders

logger = logging.getLogger(__name__)

_MAX_ZERO_SUPPLY_RATIO = 10.0


@dataclass(frozen=True, slots=True)
class SurgeDecision:
    """Explainable surge-priority calculation for one dispatch candidate."""

    job_id: UUID
    order_id: UUID
    cell: tuple[int, int]
    local_demand: int
    available_supply: int
    demand_supply_ratio: float
    wait_seconds: float
    priority_boost: float
    priority_score: float
    zero_supply: bool


def grid_cell(lat: float, lng: float, grid_size_deg: float) -> tuple[int, int]:
    """Map coordinates to a deterministic coarse geographic grid cell."""
    return (math.floor(lat / grid_size_deg), math.floor(lng / grid_size_deg))


def compute_surge_boost(
    *,
    demand: int,
    available_supply: int,
    threshold: float,
    max_priority_boost: float,
) -> tuple[float, float, bool]:
    """Return `(demand_supply_ratio, priority_boost_seconds, zero_supply)`."""
    if demand <= 0:
        return 0.0, 0.0, available_supply <= 0

    if available_supply <= 0:
        ratio = min(_MAX_ZERO_SUPPLY_RATIO, float(demand))
        zero_supply = True
    else:
        ratio = demand / float(available_supply)
        zero_supply = False

    if ratio < threshold or max_priority_boost <= 0.0:
        return round(ratio, 3), 0.0, zero_supply

    normalized = min(1.0, (ratio - threshold) / threshold)
    boost = round(normalized * max_priority_boost, 3)
    return round(ratio, 3), boost, zero_supply


async def score_due_dispatch_candidates(
    session: AsyncSession,
    redis_client: Redis,
    *,
    candidates: list[DueDispatchCandidate],
    db_now: datetime,
    settings: Settings,
) -> list[SurgeDecision]:
    """Compute bounded demand-to-supply priority scores for due dispatch jobs.

    Returns decisions ordered from highest `priority_score` to lowest, breaking
    ties deterministically by older `run_at`, then `created_at`, then `order_id`.
    """
    if not candidates:
        return []

    grid_deg = settings.surge_grid_size_deg
    candidate_cells: dict[UUID, tuple[int, int]] = {}
    cell_centers: dict[tuple[int, int], tuple[float, float]] = {}

    for cand in candidates:
        cell = grid_cell(cand.pickup_lat, cand.pickup_lng, grid_deg)
        candidate_cells[cand.job_id] = cell
        if cell not in cell_centers:
            cell_centers[cell] = (
                (cell[0] + 0.5) * grid_deg,
                (cell[1] + 0.5) * grid_deg,
            )

    distinct_cells = set(cell_centers.keys())

    # 1. Single bounded PostgreSQL demand query covering active cells.
    demand_by_cell = await get_local_demand_counts(
        session,
        cells=distinct_cells,
        grid_size_deg=grid_deg,
    )

    # 2. One Redis GEO query per distinct active cell (never per order).
    riders_by_cell: dict[tuple[int, int], list[UUID]] = {}
    all_rider_ids: set[UUID] = set()
    for cell, (center_lat, center_lng) in cell_centers.items():
        nearby = await find_nearby_online_riders(
            redis_client,
            lat=center_lat,
            lng=center_lng,
            radius_km=settings.dispatch_radius_km,
        )
        ids = [rider_id for rider_id, _dist in nearby]
        riders_by_cell[cell] = ids
        all_rider_ids.update(ids)

    # 3. Single batched PostgreSQL capacity check across all discovered online riders.
    available_riders: set[UUID] = set()
    if all_rider_ids:
        # Use a dummy order_id not matching any real offer history (we only need capacity).
        snapshots = await get_candidate_snapshots(
            session,
            order_id=candidates[0].order_id,
            rider_ids=list(all_rider_ids),
            now=db_now,
        )
        for rider_id, snap in snapshots.items():
            if snap.capacity - snap.used_capacity > 0:
                available_riders.add(rider_id)

    supply_by_cell: dict[tuple[int, int], int] = {
        cell: sum(1 for rid in rids if rid in available_riders)
        for cell, rids in riders_by_cell.items()
    }

    decisions: list[SurgeDecision] = []
    for cand in candidates:
        cell = candidate_cells[cand.job_id]
        demand = max(1, demand_by_cell.get(cell, 0))
        supply = supply_by_cell.get(cell, 0)
        ratio, boost, zero_supply = compute_surge_boost(
            demand=demand,
            available_supply=supply,
            threshold=settings.surge_demand_supply_threshold,
            max_priority_boost=settings.surge_max_priority_boost,
        )
        wait_anchor = cand.ready_at or cand.created_at
        wait_seconds = max(0.0, (db_now - wait_anchor).total_seconds())
        score = round(wait_seconds + boost, 3)
        decisions.append(
            SurgeDecision(
                job_id=cand.job_id,
                order_id=cand.order_id,
                cell=cell,
                local_demand=demand,
                available_supply=supply,
                demand_supply_ratio=ratio,
                wait_seconds=round(wait_seconds, 3),
                priority_boost=boost,
                priority_score=score,
                zero_supply=zero_supply,
            )
        )

    # Order highest priority_score first; deterministic FIFO tie-breaker.
    cand_map = {c.job_id: c for c in candidates}
    decisions.sort(
        key=lambda d: (
            -d.priority_score,
            cand_map[d.job_id].run_at,
            cand_map[d.job_id].created_at,
            str(d.order_id),
        )
    )
    return decisions


async def safe_score_due_dispatch_candidates(
    session: AsyncSession,
    redis_client: Redis,
    *,
    candidates: list[DueDispatchCandidate],
    db_now: datetime,
    settings: Settings,
) -> list[SurgeDecision] | None:
    """Wrapper returning None on Redis/DB errors so callers safely fall back to FIFO."""
    try:
        return await score_due_dispatch_candidates(
            session,
            redis_client,
            candidates=candidates,
            db_now=db_now,
            settings=settings,
        )
    except (RedisError, SQLAlchemyError, OSError) as exc:
        logger.warning(
            "Surge scoring failed; falling back to FIFO dispatch claiming",
            extra={"error": type(exc).__name__},
        )
        return None
