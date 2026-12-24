"""Reusable asynchronous load simulator and CLI for Tomato Live.

Drives the real Tomato Live HTTP API end-to-end:
  1. Provisions actors via POST /api/eval/actors
  2. Creates orders via POST /api/orders with unique Idempotency-Key headers
  3. Sends HMAC-SHA256 signed raw-byte payment webhooks
  4. Transitions orders ACCEPTED -> READY via restaurant JWTs
  5. Simulates moving riders pinging POST /api/riders/{id}/location (default 5s)
  6. Polls GET /api/riders/{id}/offers concurrently and accepts up to capacity
  7. Moves riders toward pickup/delivery and transitions PICKED_UP -> DELIVERED

Designed as a reusable async engine (`SimulationConfig`, `SimulationEngine`,
`SimulationResult`) with optional progress callbacks and audit hooks so a future
backend simulation controller can invoke the exact same engine.

Self-contained: depends only on the Python standard library and `httpx`.
Never connects directly to PostgreSQL, Redis, or Groq.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import hmac
import inspect
import json
import math
import os
import random
import sys
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

DEFAULT_EVAL_WEBHOOK_SECRET = "whsec_aiopen_r2_test"
DEFAULT_NEAR_LAT = 22.5726
DEFAULT_NEAR_LNG = 88.3639
_KM_PER_DEG_LAT = 111.32

ProgressCallback = Callable[["SimulationEvent"], Awaitable[None] | None]
AuditHook = Callable[[list[str], list[str], list[str]], Awaitable[dict[str, Any]]]


def sign_webhook_bytes(
    raw_body: bytes,
    secret: str,
    *,
    timestamp: int | None = None,
) -> str:
    """Compute X-Signature header over the exact raw JSON request body bytes."""
    ts = int(time.time()) if timestamp is None else int(timestamp)
    signed_message = f"{ts}.".encode("ascii") + raw_body
    digest = hmac.new(secret.encode("utf-8"), signed_message, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}"


def _random_nearby(
    rng: random.Random,
    anchor_lat: float,
    anchor_lng: float,
    max_km: float = 1.5,
) -> tuple[float, float]:
    dist_km = max_km * math.sqrt(rng.random())
    bearing = rng.uniform(0.0, 2.0 * math.pi)
    d_lat = (dist_km * math.cos(bearing)) / _KM_PER_DEG_LAT
    lat = max(-85.0, min(85.0, anchor_lat + d_lat))
    cos_lat = max(math.cos(math.radians(lat)), 1e-6)
    d_lng = (dist_km * math.sin(bearing)) / (_KM_PER_DEG_LAT * cos_lat)
    lng = anchor_lng + d_lng
    if lng > 180.0:
        lng -= 360.0
    elif lng < -180.0:
        lng += 360.0
    return round(lat, 6), round(lng, 6)


def _step_toward(
    cur_lat: float,
    cur_lng: float,
    target_lat: float,
    target_lng: float,
    fraction: float,
) -> tuple[float, float]:
    f = max(0.0, min(1.0, fraction))
    return (
        round(cur_lat + (target_lat - cur_lat) * f, 6),
        round(cur_lng + (target_lng - cur_lng) * f, 6),
    )


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        raise ValueError("Cannot compute percentile of empty list.")
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return sorted_vals[lo]
    weight = rank - lo
    return sorted_vals[lo] * (1.0 - weight) + sorted_vals[hi] * weight


@dataclass(slots=True)
class LatencySummary:
    """Summary statistics in milliseconds for observed latency samples."""

    count: int
    min_ms: float | None = None
    p50_ms: float | None = None
    p95_ms: float | None = None
    p99_ms: float | None = None
    max_ms: float | None = None
    mean_ms: float | None = None

    @classmethod
    def from_samples(cls, samples_ms: Sequence[float]) -> LatencySummary:
        if not samples_ms:
            return cls(count=0)
        ordered = sorted(samples_ms)
        return cls(
            count=len(ordered),
            min_ms=round(ordered[0], 2),
            p50_ms=round(_percentile(ordered, 50), 2),
            p95_ms=round(_percentile(ordered, 95), 2),
            p99_ms=round(_percentile(ordered, 99), 2),
            max_ms=round(ordered[-1], 2),
            mean_ms=round(sum(ordered) / len(ordered), 2),
        )


@dataclass(slots=True)
class SimulationConfig:
    """Configuration for one isolated Tomato Live simulation run."""

    base_url: str = "http://localhost:8000"
    riders: int = 100
    orders: int = 200
    restaurants: int = 10
    customers: int = 200
    rider_capacity: int = 2
    near_lat: float = DEFAULT_NEAR_LAT
    near_lng: float = DEFAULT_NEAR_LNG
    arrival_window_seconds: float = 60.0
    timeout_seconds: float = 300.0
    ping_interval_seconds: float = 5.0
    offer_poll_interval_seconds: float = 0.5
    accept_delay_seconds: float = 0.05
    ready_delay_seconds: float = 0.1
    pickup_delay_seconds: float = 1.0
    delivery_delay_seconds: float = 2.0
    release_after_seconds: float = 0.0
    webhook_secret: str = DEFAULT_EVAL_WEBHOOK_SECRET
    max_concurrency: int = 32
    seed: int = 42
    duplicate_order_rate: float = 0.0
    duplicate_webhook_rate: float = 0.0
    audit_interval_seconds: float = 5.0
    sla_window_seconds: float = 120.0
    request_timeout_seconds: float = 15.0
    allow_incomplete: bool = False
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])


@dataclass(slots=True)
class SimulationEvent:
    """Structured progress event emitted to optional frontend/log callbacks."""

    event_type: str
    timestamp: str
    run_id: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class SimulationResult:
    """Structured final result produced by SimulationEngine.run()."""

    run_id: str
    started_at: str
    finished_at: str
    config: dict[str, Any]
    riders_created: int
    restaurants_created: int
    customers_created: int
    orders_attempted: int
    unique_orders_created: int
    orders_paid: int
    orders_accepted: int
    orders_ready: int
    orders_assigned: int
    orders_picked_up: int
    orders_delivered: int
    orders_remaining_queued: int
    offers_observed: int
    offers_expired: int
    expected_idempotency_replays: int
    expected_webhook_replays: int
    expected_race_conflicts: int
    http_429_count: int
    unexpected_errors: int
    orders_created_within_sla: int
    orders_ready_within_sla: int
    orders_assigned_within_sla: int
    orders_delivered_within_sla: int
    duration_seconds: float
    total_http_requests: int
    requests_per_second: float
    orders_delivered_per_second: float
    max_observed_rider_capacity_usage: int
    duplicate_assignment_observations: int
    ready_to_first_observed_offer_ms: LatencySummary
    ready_to_assignment_ms: LatencySummary
    status_code_counts: dict[str, int]
    actor_ids: dict[str, list[str]]
    audit_snapshots: list[dict[str, Any]]
    final_audit: dict[str, Any] | None
    error_samples: list[str]
    notes: list[str]
    cancelled: bool
    passed: bool
    failure_reasons: list[str]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class _OrderState:
    index: int
    customer_id: str
    customer_token: str
    restaurant_id: str
    restaurant_token: str
    total: float
    pickup_lat: float
    pickup_lng: float
    delivery_lat: float
    delivery_lng: float
    idempotency_key: str
    payment_event_id: str
    order_id: str | None = None
    created_at_mono: float | None = None
    paid: bool = False
    accepted: bool = False
    ready_at_mono: float | None = None
    first_observed_offer_mono: float | None = None
    assigned_at_mono: float | None = None
    assigned_rider_id: str | None = None
    picked_up: bool = False
    delivered_at_mono: float | None = None


@dataclass(slots=True)
class _RiderState:
    rider_id: str
    token: str
    capacity: int
    lat: float
    lng: float
    active_orders: dict[str, _OrderState] = field(default_factory=dict)
    pending_seen_offers: set[str] = field(default_factory=set)
    seen_offer_to_order: dict[str, str] = field(default_factory=dict)


class SimulationEngine:
    """Reusable asynchronous load simulator targeting live Tomato Live HTTP APIs."""

    def __init__(
        self,
        config: SimulationConfig,
        *,
        progress_callback: ProgressCallback | None = None,
        audit_hook: AuditHook | None = None,
    ) -> None:
        self.config = config
        self._progress_callback = progress_callback
        self._audit_hook = audit_hook
        self._rng = random.Random(config.seed)
        self._sem = asyncio.Semaphore(max(1, config.max_concurrency))

        self._orders: dict[str, _OrderState] = {}
        self._order_states: list[_OrderState] = []
        self._riders: list[_RiderState] = []
        self._rider_ids: list[str] = []
        self._restaurant_ids: list[str] = []
        self._customer_ids: list[str] = []

        self._total_requests = 0
        self._status_counts: Counter[str] = Counter()
        self._unexpected_errors = 0
        self._error_samples: list[str] = []
        self._expected_idempotency_replays = 0
        self._expected_webhook_replays = 0
        self._expected_race_conflicts = 0
        self._http_429_count = 0
        self._offers_observed = 0
        self._offers_expired = 0
        self._max_observed_capacity_usage = 0
        self._duplicate_assignments = 0
        self._offer_ids_seen: set[str] = set()
        self._assigned_order_owners: dict[str, str] = {}

        self._orders_attempted = 0
        self._unique_orders_created = 0
        self._orders_paid = 0
        self._orders_accepted = 0
        self._orders_ready = 0
        self._orders_assigned = 0
        self._orders_picked_up = 0
        self._orders_delivered = 0

        self._ready_to_offer_ms: list[float] = []
        self._ready_to_assign_ms: list[float] = []
        self._audit_snapshots: list[dict[str, Any]] = []
        self._final_audit: dict[str, Any] | None = None

        self._start_mono = 0.0
        self._accept_gate = asyncio.Event()
        self._all_orders_dispatched = asyncio.Event()

    def get_order_customer_token(self, order_id: str) -> str | None:
        """Return the synthetic customer JWT for server-side demo proxies only.

        Never include the returned token in events, responses, or logs.
        """
        state = self._orders.get(order_id)
        return state.customer_token if state is not None else None

    def get_rider_ids(self) -> list[str]:
        """Return rider UUID strings provisioned during this run."""
        ids = list(self._rider_ids)
        if not ids and self._riders:
            ids = [r.id for r in self._riders]
        return ids

    def get_customer_ids(self) -> list[str]:
        """Return customer UUID strings provisioned during this run."""
        return list(self._customer_ids)

    async def _emit(self, event_type: str, **data: Any) -> None:
        if self._progress_callback is None:
            return
        event = SimulationEvent(
            event_type=event_type,
            timestamp=datetime.now(tz=UTC).isoformat(),
            run_id=self.config.run_id,
            data=data,
        )
        res = self._progress_callback(event)
        if inspect.isawaitable(res):
            await res

    def _record_error(self, label: str, detail: str) -> None:
        self._unexpected_errors += 1
        if len(self._error_samples) < 20:
            self._error_samples.append(f"{label}: {detail}")

    def _record_response_status(self, status_code: int) -> None:
        self._total_requests += 1
        self._status_counts[str(status_code)] += 1
        if status_code == 429:
            self._http_429_count += 1

    async def _request(
        self,
        client: httpx.AsyncClient,
        method: str,
        path: str,
        **kwargs: Any,
    ) -> httpx.Response | None:
        async with self._sem:
            try:
                resp = await client.request(method, path, **kwargs)
                self._record_response_status(resp.status_code)
                return resp
            except httpx.HTTPError as exc:
                self._total_requests += 1
                self._status_counts["network_error"] += 1
                self._record_error(f"{method} {path}", f"{type(exc).__name__}: {exc}")
                return None

    def _error_code(self, resp: httpx.Response) -> str:
        try:
            body = resp.json()
            if isinstance(body, dict) and isinstance(body.get("error"), dict):
                return str(body["error"].get("code", ""))
        except ValueError:
            pass
        return ""

    async def _provision_actors(self, client: httpx.AsyncClient) -> dict[str, Any]:
        payload = {
            "riders": self.config.riders,
            "restaurants": self.config.restaurants,
            "customers": self.config.customers,
            "near": {"lat": self.config.near_lat, "lng": self.config.near_lng},
            "rider_capacity": self.config.rider_capacity,
        }
        resp = await self._request(client, "POST", "/api/eval/actors", json=payload)
        if resp is None or resp.status_code != 200:
            code = resp.status_code if resp is not None else "no_response"
            text = resp.text[:300] if resp is not None else ""
            raise RuntimeError(f"POST /api/eval/actors failed ({code}): {text}")
        return resp.json()

    async def _reconcile_order(
        self,
        client: httpx.AsyncClient,
        state: _OrderState,
    ) -> dict[str, Any] | None:
        if state.order_id is None:
            return None
        resp = await self._request(
            client,
            "GET",
            f"/api/orders/{state.order_id}",
            headers={"Authorization": f"Bearer {state.restaurant_token}"},
        )
        if resp is not None and resp.status_code == 200:
            return resp.json()
        return None

    async def _run_order_submission(
        self,
        client: httpx.AsyncClient,
        state: _OrderState,
        delay_seconds: float,
    ) -> None:
        if delay_seconds > 0:
            await asyncio.sleep(delay_seconds)

        self._orders_attempted += 1
        order_payload = {
            "restaurant_id": state.restaurant_id,
            "total": state.total,
            "delivery_lat": state.delivery_lat,
            "delivery_lng": state.delivery_lng,
        }
        headers = {
            "Authorization": f"Bearer {state.customer_token}",
            "Idempotency-Key": state.idempotency_key,
        }

        # Idempotent creation: safe to retry once on transport failure with same key.
        resp = await self._request(
            client, "POST", "/api/orders", json=order_payload, headers=headers
        )
        if resp is None:
            resp = await self._request(
                client,
                "POST",
                "/api/orders",
                json=order_payload,
                headers=headers,
            )
        if resp is None or resp.status_code not in (200, 201):
            if resp is not None:
                self._record_error(
                    f"create_order[{state.index}]",
                    f"HTTP {resp.status_code} {self._error_code(resp)}",
                )
            return

        data = resp.json()
        order_id = str(data["id"])
        state.order_id = order_id
        state.pickup_lat = float(data["pickup_lat"])
        state.pickup_lng = float(data["pickup_lng"])
        state.created_at_mono = time.monotonic()
        self._orders[order_id] = state
        if resp.status_code == 201:
            self._unique_orders_created += 1
        await self._emit(
            "order_created",
            order_id=order_id,
            restaurant_id=state.restaurant_id,
            customer_id=state.customer_id,
            total=state.total,
            pickup_lat=state.pickup_lat,
            pickup_lng=state.pickup_lng,
            delivery_lat=state.delivery_lat,
            delivery_lng=state.delivery_lng,
            status="PLACED",
            payment_status="PENDING",
            batch_id=data.get("batch_id"),
            batch_sequence=data.get("batch_sequence"),
        )

        # Optional duplicate order creation request to exercise idempotency protection.
        if (
            self.config.duplicate_order_rate > 0
            and self._rng.random() < self.config.duplicate_order_rate
        ):
            dup_resp = await self._request(
                client,
                "POST",
                "/api/orders",
                json=order_payload,
                headers=headers,
            )
            if (
                dup_resp is not None
                and dup_resp.status_code == 200
                and str(dup_resp.json().get("id")) == order_id
            ):
                self._expected_idempotency_replays += 1
            elif dup_resp is not None:
                self._record_error(
                    f"dup_order[{state.index}]",
                    f"HTTP {dup_resp.status_code} {self._error_code(dup_resp)}",
                )

        # Send signed raw-byte payment webhook.
        webhook_obj = {
            "id": state.payment_event_id,
            "type": "payment.succeeded",
            "data": {"order_id": order_id, "amount": state.total},
        }
        raw_body = json.dumps(webhook_obj, separators=(",", ":")).encode("utf-8")
        sig_header = sign_webhook_bytes(raw_body, self.config.webhook_secret)
        wh_headers = {"Content-Type": "application/json", "X-Signature": sig_header}

        wh_resp = await self._request(
            client,
            "POST",
            "/api/payments/webhook",
            content=raw_body,
            headers=wh_headers,
        )
        if wh_resp is not None and wh_resp.status_code == 200:
            state.paid = True
            self._orders_paid += 1
            await self._emit("order_paid", order_id=order_id, payment_status="SUCCEEDED")
        elif wh_resp is None:
            reconciled = await self._reconcile_order(client, state)
            if reconciled and reconciled.get("payment_status") == "SUCCEEDED":
                state.paid = True
                self._orders_paid += 1
                await self._emit("order_paid", order_id=order_id, payment_status="SUCCEEDED")
            else:
                return
        else:
            self._record_error(
                f"webhook[{state.index}]",
                f"HTTP {wh_resp.status_code} {self._error_code(wh_resp)}",
            )
            return

        # Optional duplicate payment webhook replay to exercise replay protection.
        if (
            self.config.duplicate_webhook_rate > 0
            and self._rng.random() < self.config.duplicate_webhook_rate
        ):
            replay_sig = sign_webhook_bytes(raw_body, self.config.webhook_secret)
            replay_resp = await self._request(
                client,
                "POST",
                "/api/payments/webhook",
                content=raw_body,
                headers={"Content-Type": "application/json", "X-Signature": replay_sig},
            )
            if (
                replay_resp is not None
                and replay_resp.status_code == 409
                and self._error_code(replay_resp) == "WEBHOOK_ALREADY_PROCESSED"
            ):
                self._expected_webhook_replays += 1
            elif replay_resp is not None:
                self._record_error(
                    f"dup_webhook[{state.index}]",
                    f"HTTP {replay_resp.status_code} {self._error_code(replay_resp)}",
                )

        # Restaurant transitions: PLACED -> ACCEPTED -> READY
        if self.config.accept_delay_seconds > 0:
            await asyncio.sleep(self.config.accept_delay_seconds)
        acc_resp = await self._request(
            client,
            "POST",
            f"/api/orders/{order_id}/status",
            json={"status": "ACCEPTED"},
            headers={"Authorization": f"Bearer {state.restaurant_token}"},
        )
        if acc_resp is not None and acc_resp.status_code == 200:
            state.accepted = True
            self._orders_accepted += 1
            await self._emit("order_accepted", order_id=order_id, status="ACCEPTED")
        elif acc_resp is None:
            reconciled = await self._reconcile_order(client, state)
            if reconciled and reconciled.get("status") in (
                "ACCEPTED",
                "READY",
                "PICKED_UP",
                "DELIVERED",
            ):
                state.accepted = True
                self._orders_accepted += 1
                await self._emit("order_accepted", order_id=order_id, status="ACCEPTED")
            else:
                return
        else:
            self._record_error(
                f"accept_order[{state.index}]",
                f"HTTP {acc_resp.status_code} {self._error_code(acc_resp)}",
            )
            return

        if self.config.ready_delay_seconds > 0:
            await asyncio.sleep(self.config.ready_delay_seconds)
        rdy_resp = await self._request(
            client,
            "POST",
            f"/api/orders/{order_id}/status",
            json={"status": "READY"},
            headers={"Authorization": f"Bearer {state.restaurant_token}"},
        )
        if rdy_resp is not None and rdy_resp.status_code == 200:
            state.ready_at_mono = time.monotonic()
            self._orders_ready += 1
            await self._emit("order_ready", order_id=order_id, status="READY")
        elif rdy_resp is None:
            reconciled = await self._reconcile_order(client, state)
            if reconciled and reconciled.get("status") in ("READY", "PICKED_UP", "DELIVERED"):
                state.ready_at_mono = time.monotonic()
                self._orders_ready += 1
                await self._emit("order_ready", order_id=order_id, status="READY")
        else:
            self._record_error(
                f"ready_order[{state.index}]",
                f"HTTP {rdy_resp.status_code} {self._error_code(rdy_resp)}",
            )

    async def _rider_ping_loop(
        self,
        client: httpx.AsyncClient,
        rider: _RiderState,
        stop_event: asyncio.Event,
    ) -> None:
        # Stagger initial ping slightly to avoid thundering herd on tick 0.
        initial_jitter = self._rng.uniform(0.0, min(self.config.ping_interval_seconds, 1.0))
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop_event.wait(), timeout=initial_jitter)

        while not stop_event.is_set():
            # Move rider smoothly toward active order target if assigned.
            if rider.active_orders:
                target_order = next(iter(rider.active_orders.values()))
                if not target_order.picked_up:
                    rider.lat, rider.lng = _step_toward(
                        rider.lat,
                        rider.lng,
                        target_order.pickup_lat,
                        target_order.pickup_lng,
                        fraction=0.5,
                    )
                else:
                    rider.lat, rider.lng = _step_toward(
                        rider.lat,
                        rider.lng,
                        target_order.delivery_lat,
                        target_order.delivery_lng,
                        fraction=0.5,
                    )

            resp = await self._request(
                client,
                "POST",
                f"/api/riders/{rider.rider_id}/location",
                json={"lat": rider.lat, "lng": rider.lng},
                headers={"Authorization": f"Bearer {rider.token}"},
            )
            if resp is not None and resp.status_code == 200:
                await self._emit(
                    "rider_location",
                    rider_id=rider.rider_id,
                    lat=rider.lat,
                    lng=rider.lng,
                    online=True,
                    active_order_count=len(rider.active_orders),
                    capacity=rider.capacity,
                    last_seen=datetime.now(tz=UTC).isoformat(),
                )
            elif resp is not None and resp.status_code != 200:
                self._record_error(
                    f"location[{rider.rider_id[:8]}]",
                    f"HTTP {resp.status_code} {self._error_code(resp)}",
                )

            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=self.config.ping_interval_seconds)

    async def _fulfill_order(
        self,
        client: httpx.AsyncClient,
        rider: _RiderState,
        state: _OrderState,
    ) -> None:
        order_id = state.order_id
        if order_id is None:
            return
        try:
            if self.config.pickup_delay_seconds > 0:
                await asyncio.sleep(self.config.pickup_delay_seconds)

            # Move to restaurant before pickup.
            rider.lat, rider.lng = state.pickup_lat, state.pickup_lng
            pu_resp = await self._request(
                client,
                "POST",
                f"/api/orders/{order_id}/status",
                json={"status": "PICKED_UP"},
                headers={"Authorization": f"Bearer {rider.token}"},
            )
            if pu_resp is not None and pu_resp.status_code == 200:
                state.picked_up = True
                self._orders_picked_up += 1
                await self._emit(
                    "order_picked_up",
                    order_id=order_id,
                    rider_id=rider.rider_id,
                    status="PICKED_UP",
                    lat=rider.lat,
                    lng=rider.lng,
                )
            elif pu_resp is None:
                reconciled = await self._reconcile_order(client, state)
                if reconciled and reconciled.get("status") in ("PICKED_UP", "DELIVERED"):
                    state.picked_up = True
                    self._orders_picked_up += 1
                    await self._emit(
                        "order_picked_up",
                        order_id=order_id,
                        rider_id=rider.rider_id,
                        status="PICKED_UP",
                        lat=rider.lat,
                        lng=rider.lng,
                    )
                else:
                    return
            else:
                self._record_error(
                    f"pickup[{order_id[:8]}]",
                    f"HTTP {pu_resp.status_code} {self._error_code(pu_resp)}",
                )
                return

            if self.config.delivery_delay_seconds > 0:
                await asyncio.sleep(self.config.delivery_delay_seconds)

            rider.lat, rider.lng = state.delivery_lat, state.delivery_lng
            del_resp = await self._request(
                client,
                "POST",
                f"/api/orders/{order_id}/status",
                json={"status": "DELIVERED"},
                headers={"Authorization": f"Bearer {rider.token}"},
            )
            if del_resp is not None and del_resp.status_code == 200:
                state.delivered_at_mono = time.monotonic()
                self._orders_delivered += 1
                await self._emit(
                    "order_delivered",
                    order_id=order_id,
                    rider_id=rider.rider_id,
                    status="DELIVERED",
                    lat=rider.lat,
                    lng=rider.lng,
                )
            elif del_resp is None:
                reconciled = await self._reconcile_order(client, state)
                if reconciled and reconciled.get("status") == "DELIVERED":
                    state.delivered_at_mono = time.monotonic()
                    self._orders_delivered += 1
                    await self._emit(
                        "order_delivered",
                        order_id=order_id,
                        rider_id=rider.rider_id,
                        status="DELIVERED",
                        lat=rider.lat,
                        lng=rider.lng,
                    )
            else:
                self._record_error(
                    f"deliver[{order_id[:8]}]",
                    f"HTTP {del_resp.status_code} {self._error_code(del_resp)}",
                )
        finally:
            rider.active_orders.pop(order_id, None)

    async def _rider_offer_loop(
        self,
        client: httpx.AsyncClient,
        rider: _RiderState,
        stop_event: asyncio.Event,
    ) -> None:
        fulfillment_tasks: set[asyncio.Task[None]] = set()
        initial_jitter = self._rng.uniform(0.0, min(self.config.offer_poll_interval_seconds, 0.25))
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop_event.wait(), timeout=initial_jitter)

        try:
            while not stop_event.is_set():
                if not self._accept_gate.is_set():
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self._accept_gate.wait(), timeout=0.25)
                    continue

                resp = await self._request(
                    client,
                    "GET",
                    f"/api/riders/{rider.rider_id}/offers",
                    headers={"Authorization": f"Bearer {rider.token}"},
                )
                if resp is not None and resp.status_code == 200:
                    offers = resp.json().get("offers", [])
                    current_offer_ids = {str(item["offer_id"]) for item in offers}

                    # Detect offers that disappeared before acceptance (expired or cancelled).
                    disappeared = rider.pending_seen_offers - current_offer_ids
                    for old_offer_id in disappeared:
                        old_order_id = rider.seen_offer_to_order.pop(old_offer_id, None)
                        st = self._orders.get(old_order_id) if old_order_id else None
                        if st is None or st.assigned_rider_id != rider.rider_id:
                            self._offers_expired += 1
                    rider.pending_seen_offers = current_offer_ids

                    for item in offers:
                        offer_id = str(item["offer_id"])
                        order_id = str(item["order_id"])
                        rider.seen_offer_to_order[offer_id] = order_id
                        state = self._orders.get(order_id)
                        now_mono = time.monotonic()

                        if offer_id not in self._offer_ids_seen:
                            self._offer_ids_seen.add(offer_id)
                            self._offers_observed += 1
                            await self._emit(
                                "offer_observed",
                                order_id=order_id,
                                offer_id=offer_id,
                                rider_id=rider.rider_id,
                            )
                        if state is not None and state.first_observed_offer_mono is None:
                            state.first_observed_offer_mono = now_mono
                            if state.ready_at_mono is not None:
                                self._ready_to_offer_ms.append(
                                    (now_mono - state.ready_at_mono) * 1000.0
                                )

                        if len(rider.active_orders) >= rider.capacity:
                            continue

                        acc_resp = await self._request(
                            client,
                            "POST",
                            f"/api/riders/{rider.rider_id}/offers/{offer_id}/accept",
                            headers={"Authorization": f"Bearer {rider.token}"},
                        )
                        if acc_resp is None:
                            continue
                        if acc_resp.status_code == 200:
                            accept_mono = time.monotonic()
                            acc_body = acc_resp.json()
                            rider.pending_seen_offers.discard(offer_id)
                            rider.seen_offer_to_order.pop(offer_id, None)

                            prev_owner = self._assigned_order_owners.get(order_id)
                            if prev_owner is not None and prev_owner != rider.rider_id:
                                self._duplicate_assignments += 1
                            elif prev_owner is None:
                                self._assigned_order_owners[order_id] = rider.rider_id
                                self._orders_assigned += 1

                            ready_to_assign_ms: float | None = None
                            if state is not None:
                                state.assigned_at_mono = accept_mono
                                state.assigned_rider_id = rider.rider_id
                                rider.active_orders[order_id] = state
                                usage = len(rider.active_orders)
                                if usage > self._max_observed_capacity_usage:
                                    self._max_observed_capacity_usage = usage
                                if state.ready_at_mono is not None:
                                    ready_to_assign_ms = round(
                                        (accept_mono - state.ready_at_mono) * 1000.0, 2
                                    )
                                    self._ready_to_assign_ms.append(
                                        (accept_mono - state.ready_at_mono) * 1000.0
                                    )
                                await self._emit(
                                    "order_assigned",
                                    order_id=order_id,
                                    rider_id=rider.rider_id,
                                    status="READY",
                                    batch_id=acc_body.get("batch_id"),
                                    batch_sequence=acc_body.get("batch_sequence"),
                                    ready_to_assign_ms=ready_to_assign_ms,
                                )
                                task = asyncio.create_task(
                                    self._fulfill_order(client, rider, state)
                                )
                                fulfillment_tasks.add(task)
                                task.add_done_callback(fulfillment_tasks.discard)
                        elif acc_resp.status_code == 409:
                            err_code = self._error_code(acc_resp)
                            if err_code == "OFFER_EXPIRED":
                                self._offers_expired += 1
                                self._expected_race_conflicts += 1
                                await self._emit(
                                    "offer_expired",
                                    order_id=order_id,
                                    offer_id=offer_id,
                                    rider_id=rider.rider_id,
                                    reason="OFFER_EXPIRED",
                                )
                            elif err_code in (
                                "ORDER_ALREADY_ASSIGNED",
                                "OFFER_NOT_AVAILABLE",
                                "RIDER_CAPACITY_EXCEEDED",
                                "BATCH_INCOMPATIBLE",
                            ):
                                self._expected_race_conflicts += 1
                                if err_code == "BATCH_INCOMPATIBLE":
                                    await self._emit(
                                        "offer_expired",
                                        order_id=order_id,
                                        offer_id=offer_id,
                                        rider_id=rider.rider_id,
                                        reason="BATCH_INCOMPATIBLE",
                                    )
                            else:
                                self._record_error(
                                    f"accept_offer[{offer_id[:8]}]",
                                    f"HTTP 409 {err_code}",
                                )
                        else:
                            self._record_error(
                                f"accept_offer[{offer_id[:8]}]",
                                f"HTTP {acc_resp.status_code} {self._error_code(acc_resp)}",
                            )
                elif resp is not None:
                    self._record_error(
                        f"list_offers[{rider.rider_id[:8]}]",
                        f"HTTP {resp.status_code} {self._error_code(resp)}",
                    )

                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        stop_event.wait(),
                        timeout=self.config.offer_poll_interval_seconds,
                    )
        finally:
            if fulfillment_tasks:
                for task in list(fulfillment_tasks):
                    task.cancel()
                await asyncio.gather(*fulfillment_tasks, return_exceptions=True)

    async def _audit_loop(self, stop_event: asyncio.Event) -> None:
        if self._audit_hook is None or self.config.audit_interval_seconds <= 0:
            return
        while not stop_event.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    stop_event.wait(),
                    timeout=self.config.audit_interval_seconds,
                )
            if stop_event.is_set():
                break
            try:
                snap = await self._audit_hook(
                    self._customer_ids,
                    self._rider_ids,
                    list(self._orders.keys()),
                )
                self._audit_snapshots.append(snap)
                await self._emit("audit", snapshot=snap)
            except Exception as exc:
                self._record_error("periodic_audit", f"{type(exc).__name__}: {exc}")

    async def _progress_monitor_loop(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=2.0)
            if stop_event.is_set():
                break
            await self._emit(
                "progress",
                elapsed_seconds=round(time.monotonic() - self._start_mono, 2),
                orders_attempted=self._orders_attempted,
                unique_orders_created=self._unique_orders_created,
                orders_ready=self._orders_ready,
                orders_assigned=self._orders_assigned,
                orders_delivered=self._orders_delivered,
                unexpected_errors=self._unexpected_errors,
            )

    def _count_within_sla(self, attr: str) -> int:
        deadline = self._start_mono + self.config.sla_window_seconds
        count = 0
        for st in self._order_states:
            ts = getattr(st, attr)
            if ts is not None and ts <= deadline:
                count += 1
        return count

    async def run(self, cancel_event: asyncio.Event | None = None) -> SimulationResult:
        """Execute the full simulation lifecycle and return a structured result."""
        started_at = datetime.now(tz=UTC).isoformat()
        self._start_mono = time.monotonic()
        cancelled = False
        stop_event = asyncio.Event()

        if self.config.release_after_seconds <= 0:
            self._accept_gate.set()

        limits = httpx.Limits(
            max_connections=max(20, self.config.max_concurrency * 2),
            max_keepalive_connections=max(10, self.config.max_concurrency),
        )
        timeout = httpx.Timeout(self.config.request_timeout_seconds)

        safe_config = {k: v for k, v in asdict(self.config).items() if k != "webhook_secret"}
        await self._emit("started", config=safe_config)

        async with httpx.AsyncClient(
            base_url=self.config.base_url.rstrip("/"),
            limits=limits,
            timeout=timeout,
        ) as client:
            actors = await self._provision_actors(client)
            riders_raw = actors["riders"]
            restaurants_raw = actors["restaurants"]
            customers_raw = actors["customers"]

            self._rider_ids = [str(r["id"]) for r in riders_raw]
            self._restaurant_ids = [str(r["id"]) for r in restaurants_raw]
            self._customer_ids = [str(c["id"]) for c in customers_raw]

            for r in riders_raw:
                lat, lng = _random_nearby(
                    self._rng,
                    self.config.near_lat,
                    self.config.near_lng,
                    max_km=1.2,
                )
                self._riders.append(
                    _RiderState(
                        rider_id=str(r["id"]),
                        token=str(r["token"]),
                        capacity=int(r["capacity"]),
                        lat=lat,
                        lng=lng,
                    )
                )

            # Build deterministic order plan.
            for idx in range(self.config.orders):
                cust = customers_raw[self._rng.randrange(len(customers_raw))]
                rest = restaurants_raw[self._rng.randrange(len(restaurants_raw))]
                del_lat, del_lng = _random_nearby(
                    self._rng,
                    self.config.near_lat,
                    self.config.near_lng,
                    max_km=2.0,
                )
                total = float(self._rng.choice([250, 320, 450, 500, 625.5, 799, 950]))
                self._order_states.append(
                    _OrderState(
                        index=idx,
                        customer_id=str(cust["id"]),
                        customer_token=str(cust["token"]),
                        restaurant_id=str(rest["id"]),
                        restaurant_token=str(rest["token"]),
                        total=total,
                        pickup_lat=self.config.near_lat,
                        pickup_lng=self.config.near_lng,
                        delivery_lat=del_lat,
                        delivery_lng=del_lng,
                        idempotency_key=f"sim-{self.config.run_id}-ord-{idx}",
                        payment_event_id=f"evt-sim-{self.config.run_id}-ord-{idx}",
                    )
                )

            await self._emit(
                "actors_provisioned",
                riders=len(self._riders),
                restaurants=len(restaurants_raw),
                customers=len(customers_raw),
                rider_positions=[
                    {
                        "rider_id": r.rider_id,
                        "lat": r.lat,
                        "lng": r.lng,
                        "capacity": r.capacity,
                        "online": True,
                    }
                    for r in self._riders
                ],
            )

            bg_tasks: list[asyncio.Task[Any]] = []
            for rider in self._riders:
                bg_tasks.append(
                    asyncio.create_task(self._rider_ping_loop(client, rider, stop_event))
                )
                bg_tasks.append(
                    asyncio.create_task(self._rider_offer_loop(client, rider, stop_event))
                )
            bg_tasks.append(asyncio.create_task(self._audit_loop(stop_event)))
            bg_tasks.append(asyncio.create_task(self._progress_monitor_loop(stop_event)))

            order_tasks: list[asyncio.Task[None]] = []
            try:
                # Reproducible arrival offsets across arrival_window_seconds.
                for state in self._order_states:
                    delay = (
                        self._rng.uniform(0.0, self.config.arrival_window_seconds)
                        if self.config.arrival_window_seconds > 0
                        else 0.0
                    )
                    order_tasks.append(
                        asyncio.create_task(self._run_order_submission(client, state, delay))
                    )

                async def _wait_release_gate() -> None:
                    if self.config.release_after_seconds > 0:
                        await asyncio.sleep(self.config.release_after_seconds)
                        self._accept_gate.set()
                        await self._emit(
                            "offers_released",
                            elapsed_seconds=round(time.monotonic() - self._start_mono, 2),
                        )

                release_task = asyncio.create_task(_wait_release_gate())
                bg_tasks.append(release_task)

                deadline_mono = self._start_mono + self.config.timeout_seconds
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        cancelled = True
                        break
                    orders_done = all(t.done() for t in order_tasks)
                    if orders_done:
                        self._all_orders_dispatched.set()
                    if (
                        orders_done
                        and self._orders_delivered >= self._orders_ready
                        and (
                            self._orders_ready == self.config.orders or self._unexpected_errors > 0
                        )
                    ):
                        break
                    if time.monotonic() >= deadline_mono:
                        break
                    await asyncio.sleep(0.25)
            except asyncio.CancelledError:
                cancelled = True
                raise
            finally:
                stop_event.set()
                for t in order_tasks:
                    if not t.done():
                        t.cancel()
                for t in bg_tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*order_tasks, *bg_tasks, return_exceptions=True)

        # Final read-only invariant audit (outside active rider cancellation).
        if self._audit_hook is not None:
            try:
                self._final_audit = await self._audit_hook(
                    self._customer_ids,
                    self._rider_ids,
                    list(self._orders.keys()),
                )
            except Exception as exc:
                self._record_error("final_audit", f"{type(exc).__name__}: {exc}")

        duration = max(0.001, time.monotonic() - self._start_mono)
        finished_at = datetime.now(tz=UTC).isoformat()

        remaining_queued = max(0, self._orders_ready - self._orders_assigned)
        failure_reasons: list[str] = []
        if cancelled:
            failure_reasons.append("Simulation was cancelled.")
        if self._unexpected_errors > 0:
            failure_reasons.append(f"Unexpected API/runtime errors: {self._unexpected_errors}.")
        if self._duplicate_assignments > 0:
            failure_reasons.append(
                f"Duplicate assignment observations: {self._duplicate_assignments}."
            )
        if self._max_observed_capacity_usage > self.config.rider_capacity:
            failure_reasons.append(
                f"Observed rider capacity {self._max_observed_capacity_usage} exceeded "
                f"configured {self.config.rider_capacity}."
            )
        if not self.config.allow_incomplete and self._orders_delivered < self.config.orders:
            failure_reasons.append(
                f"Only {self._orders_delivered}/{self.config.orders} orders delivered "
                f"within timeout ({self.config.timeout_seconds}s)."
            )
        for idx, snap in enumerate(self._audit_snapshots):
            if not snap.get("ok", True):
                failure_reasons.append(
                    f"Periodic invariant audit #{idx + 1} failed: "
                    f"{snap.get('total_violations')} violation(s)."
                )
        if self._final_audit is not None and not self._final_audit.get("ok", True):
            failure_reasons.append(
                f"Final invariant audit failed: "
                f"{self._final_audit.get('total_violations')} violation(s)."
            )

        notes = [
            "Pickup, accept, ready, and delivery delays are accelerated for simulation.",
            "READY-to-first-observed-offer latency includes client polling delay "
            f"(offer_poll_interval_seconds={self.config.offer_poll_interval_seconds}) "
            "and is NOT raw PostgreSQL offer creation latency.",
            "READY-to-assignment latency measures READY response completion to rider "
            "offer-accept HTTP 200 response.",
        ]

        result = SimulationResult(
            run_id=self.config.run_id,
            started_at=started_at,
            finished_at=finished_at,
            config={k: v for k, v in asdict(self.config).items() if k != "webhook_secret"},
            riders_created=len(self._riders),
            restaurants_created=len(self._restaurant_ids),
            customers_created=len(self._customer_ids),
            orders_attempted=self._orders_attempted,
            unique_orders_created=self._unique_orders_created,
            orders_paid=self._orders_paid,
            orders_accepted=self._orders_accepted,
            orders_ready=self._orders_ready,
            orders_assigned=self._orders_assigned,
            orders_picked_up=self._orders_picked_up,
            orders_delivered=self._orders_delivered,
            orders_remaining_queued=remaining_queued,
            offers_observed=self._offers_observed,
            offers_expired=self._offers_expired,
            expected_idempotency_replays=self._expected_idempotency_replays,
            expected_webhook_replays=self._expected_webhook_replays,
            expected_race_conflicts=self._expected_race_conflicts,
            http_429_count=self._http_429_count,
            unexpected_errors=self._unexpected_errors,
            orders_created_within_sla=self._count_within_sla("created_at_mono"),
            orders_ready_within_sla=self._count_within_sla("ready_at_mono"),
            orders_assigned_within_sla=self._count_within_sla("assigned_at_mono"),
            orders_delivered_within_sla=self._count_within_sla("delivered_at_mono"),
            duration_seconds=round(duration, 2),
            total_http_requests=self._total_requests,
            requests_per_second=round(self._total_requests / duration, 2),
            orders_delivered_per_second=round(self._orders_delivered / duration, 2),
            max_observed_rider_capacity_usage=self._max_observed_capacity_usage,
            duplicate_assignment_observations=self._duplicate_assignments,
            ready_to_first_observed_offer_ms=LatencySummary.from_samples(self._ready_to_offer_ms),
            ready_to_assignment_ms=LatencySummary.from_samples(self._ready_to_assign_ms),
            status_code_counts=dict(sorted(self._status_counts.items())),
            actor_ids={
                "riders": self._rider_ids,
                "restaurants": self._restaurant_ids,
                "customers": self._customer_ids,
                "orders": list(self._orders.keys()),
            },
            audit_snapshots=self._audit_snapshots,
            final_audit=self._final_audit,
            error_samples=self._error_samples,
            notes=notes,
            cancelled=cancelled,
            passed=(len(failure_reasons) == 0),
            failure_reasons=failure_reasons,
        )
        await self._emit(
            "completed", passed=result.passed, duration_seconds=result.duration_seconds
        )
        return result


async def run_simulation(
    config: SimulationConfig,
    *,
    progress_callback: ProgressCallback | None = None,
    audit_hook: AuditHook | None = None,
    cancel_event: asyncio.Event | None = None,
) -> SimulationResult:
    """Convenience coroutine invoking SimulationEngine."""
    engine = SimulationEngine(
        config,
        progress_callback=progress_callback,
        audit_hook=audit_hook,
    )
    return await engine.run(cancel_event=cancel_event)


def _format_latency(label: str, summary: LatencySummary) -> str:
    if summary.count == 0:
        return f"  {label}: no samples"
    return (
        f"  {label} (n={summary.count}): "
        f"p50={summary.p50_ms}ms p95={summary.p95_ms}ms "
        f"p99={summary.p99_ms}ms max={summary.max_ms}ms mean={summary.mean_ms}ms"
    )


def print_summary(result: SimulationResult) -> None:
    status = "PASS" if result.passed else "FAIL"
    sla = result.config.get("sla_window_seconds", 120.0)
    print(f"\n=== Tomato Live Simulation Summary [{status}] (run_id={result.run_id}) ===")
    print(
        f"  Actors: riders={result.riders_created} "
        f"restaurants={result.restaurants_created} customers={result.customers_created} "
        f"(capacity={result.config.get('rider_capacity')})"
    )
    print(
        f"  Orders: attempted={result.orders_attempted} "
        f"created={result.unique_orders_created} paid={result.orders_paid} "
        f"accepted={result.orders_accepted} ready={result.orders_ready} "
        f"assigned={result.orders_assigned} picked_up={result.orders_picked_up} "
        f"delivered={result.orders_delivered} queued={result.orders_remaining_queued}"
    )
    print(
        f"  Within {int(sla)}s: created={result.orders_created_within_sla} "
        f"ready={result.orders_ready_within_sla} "
        f"assigned={result.orders_assigned_within_sla} "
        f"delivered={result.orders_delivered_within_sla}"
    )
    print(
        f"  Offers: observed={result.offers_observed} expired={result.offers_expired} "
        f"race_conflicts={result.expected_race_conflicts}"
    )
    print(
        f"  Idempotency/replays: order_replays={result.expected_idempotency_replays} "
        f"webhook_replays={result.expected_webhook_replays} "
        f"http_429={result.http_429_count}"
    )
    print(
        f"  Duration: {result.duration_seconds}s | "
        f"HTTP reqs: {result.total_http_requests} ({result.requests_per_second} req/s) | "
        f"Delivered: {result.orders_delivered_per_second} ord/s"
    )
    print(
        f"  Max observed rider capacity: {result.max_observed_rider_capacity_usage}/"
        f"{result.config.get('rider_capacity')} | "
        f"Duplicate assignments observed: {result.duplicate_assignment_observations}"
    )
    print(_format_latency("READY->first observed offer", result.ready_to_first_observed_offer_ms))
    print(_format_latency("READY->assignment", result.ready_to_assignment_ms))
    print(f"  HTTP status counts: {result.status_code_counts}")
    print(f"  Unexpected errors: {result.unexpected_errors}")
    for sample in result.error_samples[:10]:
        print(f"    error: {sample}")
    if result.audit_snapshots or result.final_audit:
        periodic_ok = sum(1 for s in result.audit_snapshots if s.get("ok"))
        final_ok = result.final_audit.get("ok") if result.final_audit else None
        final_viol = result.final_audit.get("total_violations") if result.final_audit else None
        final_max_cap = (
            f"{result.final_audit.get('max_rider_capacity_used')}/"
            f"{result.final_audit.get('max_rider_capacity_limit')}"
            if result.final_audit
            else "n/a"
        )
        print(
            f"  DB Audits: periodic={periodic_ok}/{len(result.audit_snapshots)} passed | "
            f"final_ok={final_ok} final_violations={final_viol} "
            f"final_max_cap={final_max_cap}"
        )
    if result.failure_reasons:
        print("  Failure reasons:")
        for reason in result.failure_reasons:
            print(f"    - {reason}")
    for note in result.notes:
        print(f"  Note: {note}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Asynchronous end-to-end load simulator for Tomato Live.",
    )
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--riders", type=int, default=100)
    parser.add_argument("--orders", type=int, default=200)
    parser.add_argument("--restaurants", type=int, default=10)
    parser.add_argument("--customers", type=int, default=200)
    parser.add_argument("--rider-capacity", type=int, default=2)
    parser.add_argument("--near-lat", type=float, default=DEFAULT_NEAR_LAT)
    parser.add_argument("--near-lng", type=float, default=DEFAULT_NEAR_LNG)
    parser.add_argument("--arrival-window-seconds", type=float, default=60.0)
    parser.add_argument("--timeout-seconds", type=float, default=300.0)
    parser.add_argument("--ping-interval-seconds", type=float, default=5.0)
    parser.add_argument("--offer-poll-interval-seconds", type=float, default=0.5)
    parser.add_argument("--accept-delay-seconds", type=float, default=0.05)
    parser.add_argument("--ready-delay-seconds", type=float, default=0.1)
    parser.add_argument("--pickup-delay-seconds", type=float, default=1.0)
    parser.add_argument("--delivery-delay-seconds", type=float, default=2.0)
    parser.add_argument("--release-after-seconds", type=float, default=0.0)
    parser.add_argument("--max-concurrency", type=int, default=32)
    parser.add_argument("--duplicate-order-rate", type=float, default=0.0)
    parser.add_argument("--duplicate-webhook-rate", type=float, default=0.0)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--sla-window-seconds", type=float, default=120.0)
    parser.add_argument(
        "--webhook-secret",
        default=os.getenv("PAYMENT_WEBHOOK_SECRET", DEFAULT_EVAL_WEBHOOK_SECRET),
    )
    parser.add_argument(
        "--audit-database-url",
        default=None,
        help="Optional read-only PostgreSQL DSN for periodic and final invariant audits.",
    )
    parser.add_argument("--audit-interval-seconds", type=float, default=5.0)
    parser.add_argument("--allow-incomplete", action="store_true")
    parser.add_argument("--report", default=None, help="Optional JSON report output path.")
    return parser


def _make_db_audit_hook(database_url: str) -> AuditHook:
    script_dir = str(Path(__file__).resolve().parent)
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    from invariant_auditor import run_audit  # type: ignore[import-not-found]

    async def _hook(
        customer_ids: list[str],
        rider_ids: list[str],
        _order_ids: list[str],
    ) -> dict[str, Any]:
        report = await run_audit(
            database_url,
            customer_ids=customer_ids,
            rider_ids=rider_ids,
            order_ids=None,
        )
        return report.to_dict()

    return _hook


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    config = SimulationConfig(
        base_url=args.base_url,
        riders=args.riders,
        orders=args.orders,
        restaurants=args.restaurants,
        customers=args.customers,
        rider_capacity=args.rider_capacity,
        near_lat=args.near_lat,
        near_lng=args.near_lng,
        arrival_window_seconds=args.arrival_window_seconds,
        timeout_seconds=args.timeout_seconds,
        ping_interval_seconds=args.ping_interval_seconds,
        offer_poll_interval_seconds=args.offer_poll_interval_seconds,
        accept_delay_seconds=args.accept_delay_seconds,
        ready_delay_seconds=args.ready_delay_seconds,
        pickup_delay_seconds=args.pickup_delay_seconds,
        delivery_delay_seconds=args.delivery_delay_seconds,
        release_after_seconds=args.release_after_seconds,
        webhook_secret=args.webhook_secret,
        max_concurrency=args.max_concurrency,
        seed=args.seed,
        duplicate_order_rate=args.duplicate_order_rate,
        duplicate_webhook_rate=args.duplicate_webhook_rate,
        audit_interval_seconds=args.audit_interval_seconds,
        sla_window_seconds=args.sla_window_seconds,
        allow_incomplete=args.allow_incomplete,
    )
    audit_hook = _make_db_audit_hook(args.audit_database_url) if args.audit_database_url else None

    try:
        result = asyncio.run(run_simulation(config, audit_hook=audit_hook))
    except KeyboardInterrupt:
        print("Simulation interrupted by user.", file=sys.stderr)
        return 130

    print_summary(result)

    if args.report:
        payload = result.to_dict()
        if args.audit_database_url:
            script_dir = str(Path(__file__).resolve().parent)
            if script_dir not in sys.path:
                sys.path.insert(0, script_dir)
            from invariant_auditor import (  # type: ignore[import-not-found]
                compute_db_dispatch_latencies,
            )

            db_lat = asyncio.run(
                compute_db_dispatch_latencies(
                    args.audit_database_url,
                    customer_ids=result.actor_ids["customers"],
                )
            )
            payload["db_dispatch_latencies"] = db_lat
            print(f"  DB-side dispatch latencies (authoritative): {db_lat}")
        report_path = Path(args.report)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(f"  JSON report written to: {report_path}")

    return 0 if result.passed else 1


if __name__ == "__main__":
    sys.exit(main())
