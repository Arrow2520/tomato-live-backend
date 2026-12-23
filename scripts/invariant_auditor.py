"""Read-only PostgreSQL invariant auditor for Tomato Live.

Designed to be used both standalone from the CLI and programmatically during
live load simulations and pytest integration tests.

All checks execute inside a single `REPEATABLE READ READ ONLY` transaction so
concurrent dispatch workers and offer acceptances cannot trigger false positives
due to cross-query snapshot skew. No database records are ever modified.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import asyncpg

LEGAL_TRANSITIONS: dict[str | None, frozenset[str]] = {
    None: frozenset({"PLACED"}),
    "PLACED": frozenset({"ACCEPTED", "CANCELLED"}),
    "ACCEPTED": frozenset({"READY", "CANCELLED"}),
    "READY": frozenset({"PICKED_UP", "CANCELLED"}),
    "PICKED_UP": frozenset({"DELIVERED"}),
    "DELIVERED": frozenset(),
    "CANCELLED": frozenset(),
}

_SAMPLE_LIMIT = 20


@dataclass(slots=True)
class AuditCheckResult:
    """Result for a single read-only database invariant check."""

    name: str
    violation_count: int
    samples: list[str] = field(default_factory=list)


@dataclass(slots=True)
class AuditReport:
    """Aggregated read-only invariant audit report."""

    checked_at: str
    scoped: bool
    checks: dict[str, AuditCheckResult]
    max_rider_capacity_used: int
    max_rider_capacity_limit: int
    active_assigned_orders: int
    unexpired_pending_offers: int
    total_violations: int
    ok: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked_at": self.checked_at,
            "scoped": self.scoped,
            "ok": self.ok,
            "total_violations": self.total_violations,
            "max_rider_capacity_used": self.max_rider_capacity_used,
            "max_rider_capacity_limit": self.max_rider_capacity_limit,
            "active_assigned_orders": self.active_assigned_orders,
            "unexpired_pending_offers": self.unexpired_pending_offers,
            "checks": {name: asdict(res) for name, res in self.checks.items()},
        }


def _normalize_dsn(database_url: str) -> str:
    """Convert SQLAlchemy asyncpg URLs to raw asyncpg DSNs."""
    for prefix in ("postgresql+asyncpg://", "postgres+asyncpg://"):
        if database_url.startswith(prefix):
            return "postgresql://" + database_url[len(prefix) :]
    return database_url


def _to_uuid_list(ids: Sequence[UUID | str] | None) -> list[UUID] | None:
    if ids is None:
        return None
    return [item if isinstance(item, UUID) else UUID(item) for item in ids]


async def audit_connection(
    conn: asyncpg.Connection,
    *,
    customer_ids: Sequence[UUID | str] | None = None,
    rider_ids: Sequence[UUID | str] | None = None,
    order_ids: Sequence[UUID | str] | None = None,
) -> AuditReport:
    """Run all read-only invariant checks against an open asyncpg connection."""
    cust_uuids = _to_uuid_list(customer_ids)
    rider_uuids = _to_uuid_list(rider_ids)
    order_uuids = _to_uuid_list(order_ids)
    scoped = any(x is not None for x in (cust_uuids, rider_uuids, order_uuids))

    # Build optional scope parameters once.
    # For order-scoped queries: filter by order_ids if provided, else customer_ids if provided.
    order_filter_sql = ""
    order_filter_args: list[Any] = []
    if order_uuids is not None:
        order_filter_sql = "o.id = ANY($1::uuid[])"
        order_filter_args = [order_uuids]
    elif cust_uuids is not None:
        order_filter_sql = "o.customer_id = ANY($1::uuid[])"
        order_filter_args = [cust_uuids]

    order_where = f"WHERE {order_filter_sql}" if order_filter_sql else ""
    order_and = f"AND {order_filter_sql}" if order_filter_sql else ""

    rider_where = "WHERE rp.user_id = ANY($1::uuid[])" if rider_uuids is not None else ""
    rider_args: list[Any] = [rider_uuids] if rider_uuids is not None else []

    checks: dict[str, AuditCheckResult] = {}

    async with conn.transaction(isolation="repeatable_read", readonly=True):
        checked_at_dt: datetime = await conn.fetchval("SELECT statement_timestamp()")

        # 1. More than one PENDING offer per order
        rows = await conn.fetch(
            f"""
            SELECT f.order_id::text AS id, COUNT(*)::int AS cnt
            FROM offers f
            JOIN orders o ON o.id = f.order_id
            WHERE f.status = 'PENDING' {order_and}
            GROUP BY f.order_id
            HAVING COUNT(*) > 1
            ORDER BY f.order_id
            """,
            *order_filter_args,
        )
        checks["multiple_pending_offers_per_order"] = AuditCheckResult(
            name="multiple_pending_offers_per_order",
            violation_count=len(rows),
            samples=[f"{r['id']}:{r['cnt']}" for r in rows[:_SAMPLE_LIMIT]],
        )

        # 2. More than one ACCEPTED offer per order
        rows = await conn.fetch(
            f"""
            SELECT f.order_id::text AS id, COUNT(*)::int AS cnt
            FROM offers f
            JOIN orders o ON o.id = f.order_id
            WHERE f.status = 'ACCEPTED' {order_and}
            GROUP BY f.order_id
            HAVING COUNT(*) > 1
            ORDER BY f.order_id
            """,
            *order_filter_args,
        )
        checks["multiple_accepted_offers_per_order"] = AuditCheckResult(
            name="multiple_accepted_offers_per_order",
            violation_count=len(rows),
            samples=[f"{r['id']}:{r['cnt']}" for r in rows[:_SAMPLE_LIMIT]],
        )

        # 3. Active assigned orders without a matching ACCEPTED offer
        rows = await conn.fetch(
            f"""
            SELECT o.id::text AS id
            FROM orders o
            WHERE o.rider_id IS NOT NULL
              AND o.status IN ('READY', 'PICKED_UP')
              {order_and}
              AND NOT EXISTS (
                  SELECT 1
                  FROM offers f
                  WHERE f.order_id = o.id
                    AND f.rider_id = o.rider_id
                    AND f.status = 'ACCEPTED'
              )
            ORDER BY o.id
            """,
            *order_filter_args,
        )
        checks["active_assigned_without_accepted_offer"] = AuditCheckResult(
            name="active_assigned_without_accepted_offer",
            violation_count=len(rows),
            samples=[r["id"] for r in rows[:_SAMPLE_LIMIT]],
        )

        # 4. Offers accepted at or after their expiration (or missing accepted_at)
        rows = await conn.fetch(
            f"""
            SELECT f.id::text AS id
            FROM offers f
            JOIN orders o ON o.id = f.order_id
            WHERE f.status = 'ACCEPTED'
              AND (f.accepted_at IS NULL OR f.accepted_at >= f.expires_at)
              {order_and}
            ORDER BY f.id
            """,
            *order_filter_args,
        )
        checks["offers_accepted_at_or_after_expiry"] = AuditCheckResult(
            name="offers_accepted_at_or_after_expiry",
            violation_count=len(rows),
            samples=[r["id"] for r in rows[:_SAMPLE_LIMIT]],
        )

        # 5. Active assignments + unexpired pending reservations exceeding rider capacity
        # Uses statement_timestamp() once per atomic query so all riders are evaluated
        # against the exact same DB wall-clock instant and MVCC snapshot.
        cap_rows = await conn.fetch(
            f"""
            WITH db_time AS (
                SELECT statement_timestamp() AS now_ts
            ),
            active_orders AS (
                SELECT o.rider_id, COUNT(*)::int AS cnt
                FROM orders o
                WHERE o.rider_id IS NOT NULL
                  AND o.status IN ('READY', 'PICKED_UP')
                GROUP BY o.rider_id
            ),
            pending_offers AS (
                SELECT f.rider_id, COUNT(*)::int AS cnt
                FROM offers f, db_time
                WHERE f.status = 'PENDING'
                  AND f.expires_at > db_time.now_ts
                GROUP BY f.rider_id
            )
            SELECT rp.user_id::text AS rider_id,
                   rp.capacity::int AS capacity,
                   COALESCE(ao.cnt, 0)::int AS active_orders,
                   COALESCE(po.cnt, 0)::int AS pending_offers,
                   (COALESCE(ao.cnt, 0) + COALESCE(po.cnt, 0))::int AS total_used
            FROM rider_profiles rp
            LEFT JOIN active_orders ao ON ao.rider_id = rp.user_id
            LEFT JOIN pending_offers po ON po.rider_id = rp.user_id
            {rider_where}
            ORDER BY total_used DESC, rp.user_id
            """,
            *rider_args,
        )
        over_cap = [r for r in cap_rows if r["total_used"] > r["capacity"]]
        max_used = max((int(r["total_used"]) for r in cap_rows), default=0)
        max_limit = max((int(r["capacity"]) for r in cap_rows), default=0)
        total_active_assigned = sum(int(r["active_orders"]) for r in cap_rows)
        total_unexpired_pending = sum(int(r["pending_offers"]) for r in cap_rows)
        checks["rider_capacity_exceeded"] = AuditCheckResult(
            name="rider_capacity_exceeded",
            violation_count=len(over_cap),
            samples=[
                f"{r['rider_id']}:used={r['total_used']}/cap={r['capacity']}"
                for r in over_cap[:_SAMPLE_LIMIT]
            ],
        )

        # 6. READY and unassigned orders without recoverable dispatch jobs
        rows = await conn.fetch(
            f"""
            SELECT o.id::text AS id
            FROM orders o
            WHERE o.status = 'READY'
              AND o.rider_id IS NULL
              {order_and}
              AND NOT EXISTS (
                  SELECT 1
                  FROM dispatch_jobs dj
                  WHERE dj.order_id = o.id
                    AND dj.status IN ('PENDING', 'PROCESSING')
              )
            ORDER BY o.id
            """,
            *order_filter_args,
        )
        checks["ready_unassigned_without_recoverable_dispatch_job"] = AuditCheckResult(
            name="ready_unassigned_without_recoverable_dispatch_job",
            violation_count=len(rows),
            samples=[r["id"] for r in rows[:_SAMPLE_LIMIT]],
        )

        # 7. Duplicate orders with same (customer_id, idempotency_key)
        rows = await conn.fetch(
            f"""
            SELECT o.customer_id::text || ':' || o.idempotency_key AS key,
                   COUNT(*)::int AS cnt
            FROM orders o
            {order_where}
            GROUP BY o.customer_id, o.idempotency_key
            HAVING COUNT(*) > 1
            ORDER BY key
            """,
            *order_filter_args,
        )
        checks["duplicate_customer_idempotency_key"] = AuditCheckResult(
            name="duplicate_customer_idempotency_key",
            violation_count=len(rows),
            samples=[f"{r['key']}:{r['cnt']}" for r in rows[:_SAMPLE_LIMIT]],
        )

        # 8. Duplicate provider payment event IDs
        if order_filter_sql:
            rows = await conn.fetch(
                f"""
                SELECT pe.provider_event_id AS id, COUNT(*)::int AS cnt
                FROM payment_events pe
                JOIN orders o ON o.id = pe.order_id
                WHERE {order_filter_sql}
                GROUP BY pe.provider_event_id
                HAVING COUNT(*) > 1
                ORDER BY pe.provider_event_id
                """,
                *order_filter_args,
            )
        else:
            rows = await conn.fetch(
                """
                SELECT provider_event_id AS id, COUNT(*)::int AS cnt
                FROM payment_events
                GROUP BY provider_event_id
                HAVING COUNT(*) > 1
                ORDER BY provider_event_id
                """
            )
        checks["duplicate_payment_event_id"] = AuditCheckResult(
            name="duplicate_payment_event_id",
            violation_count=len(rows),
            samples=[f"{r['id']}:{r['cnt']}" for r in rows[:_SAMPLE_LIMIT]],
        )

        # 9. Orders accepted/progressed without successful payment
        rows = await conn.fetch(
            f"""
            SELECT o.id::text AS id, o.status::text AS status, o.payment_status::text AS pay
            FROM orders o
            WHERE o.status IN ('ACCEPTED', 'READY', 'PICKED_UP', 'DELIVERED')
              AND o.payment_status != 'SUCCEEDED'
              {order_and}
            ORDER BY o.id
            """,
            *order_filter_args,
        )
        checks["accepted_without_successful_payment"] = AuditCheckResult(
            name="accepted_without_successful_payment",
            violation_count=len(rows),
            samples=[f"{r['id']}:{r['status']}/{r['pay']}" for r in rows[:_SAMPLE_LIMIT]],
        )

        # 10. Illegal order lifecycle transitions from order_status_history
        hist_rows = await conn.fetch(
            f"""
            SELECT h.order_id::text AS order_id,
                   h.previous_status::text AS previous_status,
                   h.new_status::text AS new_status
            FROM order_status_history h
            JOIN orders o ON o.id = h.order_id
            {order_where}
            ORDER BY h.order_id, h.created_at ASC, h.id ASC
            """,
            *order_filter_args,
        )
        illegal_samples: list[str] = []
        illegal_count = 0
        last_by_order: dict[str, str | None] = {}
        for row in hist_rows:
            oid = row["order_id"]
            prev_s = row["previous_status"]
            new_s = row["new_status"]
            expected_prev = last_by_order.get(oid, "__START__")
            chain_ok = (expected_prev == "__START__" and prev_s is None) or (
                expected_prev == prev_s
            )
            allowed_next = LEGAL_TRANSITIONS.get(prev_s, frozenset())
            if not chain_ok or new_s not in allowed_next:
                illegal_count += 1
                if len(illegal_samples) < _SAMPLE_LIMIT:
                    illegal_samples.append(f"{oid}:{prev_s}->{new_s}")
            last_by_order[oid] = new_s

        checks["illegal_order_lifecycle_transitions"] = AuditCheckResult(
            name="illegal_order_lifecycle_transitions",
            violation_count=illegal_count,
            samples=illegal_samples,
        )

    total_violations = sum(c.violation_count for c in checks.values())
    return AuditReport(
        checked_at=checked_at_dt.astimezone(UTC).isoformat(),
        scoped=scoped,
        checks=checks,
        max_rider_capacity_used=max_used,
        max_rider_capacity_limit=max_limit,
        active_assigned_orders=total_active_assigned,
        unexpired_pending_offers=total_unexpired_pending,
        total_violations=total_violations,
        ok=(total_violations == 0),
    )


async def run_audit(
    database_url: str,
    *,
    customer_ids: Sequence[UUID | str] | None = None,
    rider_ids: Sequence[UUID | str] | None = None,
    order_ids: Sequence[UUID | str] | None = None,
) -> AuditReport:
    """Connect to PostgreSQL read-only and execute a single snapshot audit."""
    dsn = _normalize_dsn(database_url)
    conn = await asyncpg.connect(dsn, timeout=10.0)
    try:
        return await audit_connection(
            conn,
            customer_ids=customer_ids,
            rider_ids=rider_ids,
            order_ids=order_ids,
        )
    finally:
        await conn.close()


async def compute_db_dispatch_latencies(
    database_url: str,
    *,
    customer_ids: Sequence[UUID | str] | None = None,
) -> dict[str, Any]:
    """Read-only DB-side READY->first_offer and READY->assigned latency percentiles (ms)."""
    dsn = _normalize_dsn(database_url)
    cust_uuids = _to_uuid_list(customer_ids)
    where_sql = (
        "WHERE o.customer_id = ANY($1::uuid[]) AND o.ready_at IS NOT NULL"
        if cust_uuids
        else "WHERE o.ready_at IS NOT NULL"
    )
    args: list[Any] = [cust_uuids] if cust_uuids else []

    conn = await asyncpg.connect(dsn, timeout=10.0)
    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            offer_row = await conn.fetchrow(
                f"""
                SELECT COUNT(*)::int AS cnt,
                       MIN(EXTRACT(EPOCH FROM (f.created_at - o.ready_at)) * 1000.0) AS min_ms,
                       PERCENTILE_CONT(0.50) WITHIN GROUP (
                           ORDER BY EXTRACT(EPOCH FROM (f.created_at - o.ready_at)) * 1000.0
                       ) AS p50_ms,
                       PERCENTILE_CONT(0.95) WITHIN GROUP (
                           ORDER BY EXTRACT(EPOCH FROM (f.created_at - o.ready_at)) * 1000.0
                       ) AS p95_ms,
                       PERCENTILE_CONT(0.99) WITHIN GROUP (
                           ORDER BY EXTRACT(EPOCH FROM (f.created_at - o.ready_at)) * 1000.0
                       ) AS p99_ms,
                       MAX(EXTRACT(EPOCH FROM (f.created_at - o.ready_at)) * 1000.0) AS max_ms,
                       AVG(EXTRACT(EPOCH FROM (f.created_at - o.ready_at)) * 1000.0) AS mean_ms
                FROM orders o
                JOIN LATERAL (
                    SELECT created_at
                    FROM offers
                    WHERE order_id = o.id
                    ORDER BY created_at ASC
                    LIMIT 1
                ) f ON true
                {where_sql}
                """,
                *args,
            )
            assign_row = await conn.fetchrow(
                f"""
                SELECT COUNT(*)::int AS cnt,
                       MIN(EXTRACT(EPOCH FROM (o.assigned_at - o.ready_at)) * 1000.0) AS min_ms,
                       PERCENTILE_CONT(0.50) WITHIN GROUP (
                           ORDER BY EXTRACT(EPOCH FROM (o.assigned_at - o.ready_at)) * 1000.0
                       ) AS p50_ms,
                       PERCENTILE_CONT(0.95) WITHIN GROUP (
                           ORDER BY EXTRACT(EPOCH FROM (o.assigned_at - o.ready_at)) * 1000.0
                       ) AS p95_ms,
                       PERCENTILE_CONT(0.99) WITHIN GROUP (
                           ORDER BY EXTRACT(EPOCH FROM (o.assigned_at - o.ready_at)) * 1000.0
                       ) AS p99_ms,
                       MAX(EXTRACT(EPOCH FROM (o.assigned_at - o.ready_at)) * 1000.0) AS max_ms,
                       AVG(EXTRACT(EPOCH FROM (o.assigned_at - o.ready_at)) * 1000.0) AS mean_ms
                FROM orders o
                {where_sql} AND o.assigned_at IS NOT NULL
                """,
                *args,
            )
            expired_count = int(
                await conn.fetchval(
                    f"""
                    SELECT COUNT(*)::int
                    FROM offers f
                    JOIN orders o ON o.id = f.order_id
                    {where_sql} AND f.status = 'EXPIRED'
                    """,
                    *args,
                )
                or 0
            )
    finally:
        await conn.close()

    def _fmt(row: asyncpg.Record | None) -> dict[str, Any]:
        if row is None or int(row["cnt"] or 0) == 0:
            return {"count": 0}
        return {
            "count": int(row["cnt"]),
            "min_ms": round(float(row["min_ms"]), 2),
            "p50_ms": round(float(row["p50_ms"]), 2),
            "p95_ms": round(float(row["p95_ms"]), 2),
            "p99_ms": round(float(row["p99_ms"]), 2),
            "max_ms": round(float(row["max_ms"]), 2),
            "mean_ms": round(float(row["mean_ms"]), 2),
        }

    return {
        "db_ready_to_first_offer_ms": _fmt(offer_row),
        "db_ready_to_assigned_ms": _fmt(assign_row),
        "db_offers_expired": expired_count,
    }


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only PostgreSQL invariant auditor for Tomato Live.",
    )
    parser.add_argument(
        "--database-url",
        required=True,
        help="PostgreSQL DSN (supports postgresql:// or postgresql+asyncpg://).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON output instead of human-readable summary.",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    report = asyncio.run(run_audit(args.database_url))
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        status = "PASS" if report.ok else "FAIL"
        print(f"Invariant Audit: {status} (checked_at={report.checked_at})")
        print(
            f"  Max rider capacity usage: {report.max_rider_capacity_used}/"
            f"{report.max_rider_capacity_limit} "
            f"(active={report.active_assigned_orders}, "
            f"unexpired_pending={report.unexpired_pending_offers})"
        )
        for name, check in report.checks.items():
            marker = "OK" if check.violation_count == 0 else f"VIOLATIONS={check.violation_count}"
            print(f"  - {name}: {marker}")
            for sample in check.samples:
                print(f"      sample: {sample}")
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
