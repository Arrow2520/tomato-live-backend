# Tomato Live — Phase 7 Measured Benchmark & Audit Results

All measurements below were executed against an **isolated, disposable Docker Compose stack** (`docker compose -p tomato-bench -f docker-compose.benchmark.yml`) so normal development data, containers, `.env`, and Groq credentials were never touched.

## Test Environment & Hardware Context

- **Host OS:** Windows (`Microsoft Windows NT 10.0.26200.0`)
- **Python (simulator host):** `3.12.10` (`.venv`)
- **Docker Desktop:** `4.103.0` (Engine `29.10.2`, Compose `v5.8.1`, Linux containers)
- **Allocated Docker VM resources:** `16 CPUs`, `1.915 GiB` RAM (`2,056,450,048` bytes)
- **Isolated stack configuration (`docker-compose.benchmark.yml`):**
  - `postgres:16-alpine` (ephemeral, bound to `127.0.0.1:5433`)
  - `redis:7-alpine` (`--save "" --appendonly no`, internal network only)
  - `api`: single Uvicorn process (`DEBUG=false`, `ENABLE_EVAL_ENDPOINTS=true`, `PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test`, `GROQ_API_KEY=""`, bound to `127.0.0.1:8001`)
  - `worker`: standalone async dispatch worker (`DISPATCH_WORKER_CONCURRENCY=16`, `OFFER_EXPIRY_SECONDS=30`, `RIDER_OFFLINE_TIMEOUT_SECONDS=60`, `DISPATCH_RADIUS_KM=5.0`)
- **Observed container memory usage during runs (with dev stack also running):**
  - `tomato-bench-api-1`: `~70–89 MiB`
  - `tomato-bench-worker-1`: `~59–64 MiB`
  - `tomato-bench-postgres-1`: `~63–122 MiB`
  - `tomato-bench-redis-1`: `~10–17 MiB`
  - Combined benchmark stack footprint: `~210–290 MiB` (well within `1.915 GiB`).

## Methodology & Honesty Notes

- **Accelerated simulation timings:** Accept (`0.05s`), ready (`0.1s`), pickup (`1.0s`, burst `0.8s`), and delivery (`2.0s`, burst `1.5s`) delays are intentionally accelerated to exercise dispatch concurrency and capacity turnover within minutes. These delivery durations are **not** real-world road delivery times.
- **Polling vs. authoritative DB latency:**
  - *Client-observed polling latency* (`READY->first observed offer`) measures HTTP `READY` completion until a rider's `GET /api/riders/{id}/offers` poll (`0.5s` interval, burst `0.4s`) observes the offer, so it includes polling jitter. For a few orders, the async worker committed and a rider polled the offer before the `READY` HTTP response finished returning (excluded from the client-observed sample count `n`).
  - *Authoritative DB-side dispatch latency* (`offers.created_at - orders.ready_at` and `orders.assigned_at - orders.ready_at`) is computed read-only from PostgreSQL timestamps via `scripts/invariant_auditor.py`.
- **Clean per-run isolation:** Each clean benchmark run tore down and recreated `tomato-bench` (`down -v && up -d`) so lingering riders with unexpired 60s Redis presence TTLs from an earlier run could not receive new offers.

## Summary Table

| Run | Riders | Orders | Capacity | Arrival Window | Duration | HTTP Req/s | Delivered ≤120s | Expired Offers | Unexpected Errors | DB Audits (Periodic / Final) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| Smoke (`51f01fc2eabb`) | 10 | 20 | 2 | 5s | 9.72s | 35.50 | 20/20 | 0 | 0 | 2/2 / PASS (0) |
| Clean 200 (`c9757cbd8651`) | 100 | 200 | 2 | 60s | 69.72s | 139.83 | 200/200 | 0 | 0 | 13/13 / PASS (0) |
| Evaluator-scale 300 (`812c36f256ee`) | 100 | 300 | 2 | 90s | 96.80s | 157.73 | 300/300 | 0 | 0 | 18/18 / PASS (0) |
| Oversubscription burst (`43ed95436b00`) | 10 | 40 | 2 (20 slots) | 2s (accept held 8s) | 16.41s | 29.93 | 40/40 | 0 | 0 | 7/7 / PASS (0) |
| Rate-limited 200 (`acb995dc987b`) | 100 | 200 | 2 | 60s | 68.73s | 173.71 | 200/200 | 0 | 0 | 13/13 / PASS (0) |

All runs recorded **0 duplicate assignment observations**, **max observed rider capacity 2/2**, and **0 violations across all 10 read-only PostgreSQL invariant checks** (periodic and final).

## Detailed Latency Percentiles (ms)

### Authoritative DB-side `READY → first offer` (`offers.created_at - orders.ready_at`)

| Run | n | Min | p50 | p95 | p99 | Max | Mean |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Clean 200 | 200 | 73.72 | 243.98 | 424.52 | 544.07 | 657.23 | 252.92 |
| Evaluator-scale 300 | 300 | 54.91 | 246.48 | 404.30 | 561.93 | 623.41 | 255.23 |
| Oversubscription burst (held 8s) | 40 | 147.11 | 4941.64 | 9735.79 | 9836.87 | 9879.76 | 4980.36 |
| Rate-limited 200 | 200 | 48.18 | 214.67 | 388.69 | 437.65 | 503.56 | 221.04 |

### Authoritative DB-side `READY → assigned` (`orders.assigned_at - orders.ready_at`)

| Run | n | Min | p50 | p95 | p99 | Max | Mean |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Clean 200 | 200 | 412.40 | 1492.53 | 2630.49 | 3247.31 | 3797.20 | 1555.12 |
| Evaluator-scale 300 | 300 | 173.12 | 1263.17 | 2146.66 | 2802.58 | 2951.83 | 1314.18 |
| Oversubscription burst (held 8s) | 40 | 6031.13 | 8698.24 | 10100.34 | 10106.19 | 10109.33 | 8386.60 |
| Rate-limited 200 | 200 | 133.75 | 1007.52 | 1750.35 | 2024.43 | 2469.26 | 1033.87 |

### Client-Observed Polling `READY → first observed offer` (includes poll interval)

| Run | Poll Interval | n | p50 | p95 | p99 | Max | Mean |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Smoke (10×20) | 0.5s | 20 | 492.00 | 737.15 | 785.03 | 797.00 | 471.00 |
| Clean 200 | 0.5s | 200 | 641.00 | 1609.80 | 2172.16 | 2688.00 | 725.95 |
| Evaluator-scale 300 | 0.5s | 297 | 594.00 | 1393.40 | 1875.00 | 2047.00 | 651.76 |
| Oversubscription burst | 0.4s | 40 | 8539.50 | 10016.80 | 10041.15 | 10047.00 | 8158.67 |
| Rate-limited 200 | 0.5s | 198 | 500.00 | 1163.05 | 1565.30 | 1828.00 | 540.63 |

### Client-Observed `READY → assignment`

| Run | n | p50 | p95 | p99 | Max | Mean |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Smoke (10×20) | 20 | 539.00 | 844.00 | 844.00 | 844.00 | 521.90 |
| Clean 200 | 200 | 1555.00 | 2687.05 | 3408.97 | 3968.00 | 1618.55 |
| Evaluator-scale 300 | 300 | 1328.00 | 2188.60 | 2798.56 | 3094.00 | 1364.96 |
| Oversubscription burst | 40 | 8672.00 | 10047.80 | 10072.15 | 10078.00 | 8305.52 |
| Rate-limited 200 | 200 | 1047.00 | 1781.00 | 2050.91 | 2547.00 | 1064.65 |

## Notable Observations

### Cross-Run Isolation Finding (Initial Unclean 200-Order Run)

An initial 200-order run (`9c614f40f00c`) was executed immediately after the smoke test against the **same** `tomato-bench` Redis/PostgreSQL instance. Four smoke-test riders still held unexpired 60s `rider:{id}:online` TTLs and were no longer polling offers. The dispatch worker legitimately offered 9 orders to those riders, waited the configured 30s expiry (`OFFER_EXPIRY_SECONDS=30`), expired them cleanly, and automatically redispatched them to active riders (~50ms after expiry). DB-side first-offer latency was still fast (`p50=219ms`, `p95=384ms`, `p99=471ms`, `max=566ms`), and all 200/200 orders were delivered in `73.44s` with `13/13` clean audits and `0` violations. All subsequent clean runs reset `tomato-bench` via `down -v && up -d`.

### Evaluator-Scale 300-Order SLA Breakdown (`812c36f256ee`)

- Orders created within 120s: **300 / 300**
- Orders moved to `READY` within 120s: **300 / 300**
- Orders assigned within 120s: **300 / 300**
- Orders delivered within 120s: **300 / 300** (accelerated timings)
- Orders remaining queued at completion: **0**
- HTTP requests: **15,268** (`14,968` HTTP 200, `300` HTTP 201, **0** errors, **0** HTTP 429)
- Throughput: **157.73 req/s**, **3.10 orders delivered/s**

### Oversubscription Burst Verification (`43ed95436b00`)

- 10 riders × capacity 2 = **20 concurrent slots**; 40 orders burst inside `2s` while offer acceptance was held for `8s`.
- First 20 orders received offers immediately (`min=147.11ms`). Excess orders stayed safely queued in PostgreSQL with recoverable `PENDING` dispatch jobs until deliveries completed and released capacity.
- All 40/40 orders delivered cleanly in `16.41s` (`7/7` periodic audits passed, final audit `0` violations, `max_cap=2/2`, `8` expected order replays, `5` expected webhook replays, `0` unexpected errors).

### Rate-Limited 200-Order Verification (`acb995dc987b`)

- Ran with `ENABLE_RATE_LIMITING=true` plus `5%` duplicate order replays and `5%` duplicate webhook replays.
- Result: `200/200` delivered in `68.73s` (`11,940` HTTP requests, `173.71 req/s`), `7` expected order replays (`200`), `20` expected webhook replays (`409 WEBHOOK_ALREADY_PROCESSED`), **`0` false-positive HTTP 429s**, `13/13` periodic + final audits clean.

## Reproducing Benchmarks

```powershell
# Clean isolated stack
docker compose -p tomato-bench -f docker-compose.benchmark.yml down -v --remove-orphans
docker compose -p tomato-bench -f docker-compose.benchmark.yml up --build -d

# 200-order standard workload
.venv\Scripts\python.exe scripts\simulator.py `
  --base-url http://127.0.0.1:8001 --riders 100 --orders 200 --restaurants 10 --customers 200 `
  --rider-capacity 2 --arrival-window-seconds 60 --timeout-seconds 180 `
  --ping-interval-seconds 5 --offer-poll-interval-seconds 0.5 --seed 101 `
  --audit-database-url "postgresql://bench:bench_ephemeral_password@127.0.0.1:5433/tomato_bench" `
  --audit-interval-seconds 5

# 300-order evaluator-scale workload
.venv\Scripts\python.exe scripts\simulator.py `
  --base-url http://127.0.0.1:8001 --riders 100 --orders 300 --restaurants 10 --customers 200 `
  --rider-capacity 2 --arrival-window-seconds 90 --sla-window-seconds 120 --timeout-seconds 240 `
  --ping-interval-seconds 5 --offer-poll-interval-seconds 0.5 --seed 303 `
  --audit-database-url "postgresql://bench:bench_ephemeral_password@127.0.0.1:5433/tomato_bench" `
  --audit-interval-seconds 5

# Tear down disposable stack
docker compose -p tomato-bench -f docker-compose.benchmark.yml down -v --remove-orphans
```

## Current Feature Status & Remaining Limitations

- **Mandatory M1–M7:** Implemented and verified (including live Groq tool calling on both production `eval` and `demo` endpoints: `ai_used=true`, `source=groq_tool_call`).
- **Good-to-have G1–G2:** Implemented (dispatch race integration tests + reusable 200/300-order simulator & invariant auditor).
- **Bonus implemented:** Distributed Redis-backed rate limiting (fixed-window Lua, fail-open on Redis outage), route-compatible two-order batching (`ENABLE_ROUTE_BATCHING=false` default; enabled in isolated public demo), and surge-aware dispatch priority (`ENABLE_SURGE_AWARE_DISPATCH=false` default; enabled in isolated public demo).
- **Bottleneck notes:** Single Uvicorn worker handled `180.91 req/s` baseline and `171.36 req/s` batched cleanly on this host; increasing Docker RAM above `2 GiB` and running multiple API workers behind a reverse proxy is recommended only if scaling beyond evaluator workloads (e.g., concurrent SSE streams + high poll rates).

---

## Phase 8 — Route-Compatible Batching & Surge-Aware Dispatch Comparisons

All Phase 8 runs executed on clean, reset `tomato-bench` stacks (`down -v && up -d`, `OFFER_EXPIRY_SECONDS=30`, `RIDER_OFFLINE_TIMEOUT_SECONDS=60`, `DISPATCH_RADIUS_KM=5.0`, Alembic `c82da7204f51`, accelerated pickup/delivery delays—not real-world road times).

### Real Concurrency Fixes Discovered During Benchmarking

1. **Stale incompatible batched offers:** In initial `v1` batching runs, when a partner order moved `READY → PICKED_UP` before acceptance of a pending batched offer, `accept_rider_offer` correctly returned `409 BATCH_INCOMPATIBLE` but rolled back without expiring the offer—causing repeated `409` retries. Fixed by immediately expiring the incompatible offer and waking its dispatch job (`_expire_incompatible_offer`) so redispatch happens right away.
2. **PostgreSQL FK `FOR KEY SHARE` deadlock under batch load:** In `v2` stress runs (`100×200` and `100×300`), 1–2 transient `DeadlockDetectedError` (`HTTP 500`) occurred because PostgreSQL implicitly takes `FOR KEY SHARE` on `orders(A)` during `UPDATE offers` (`batched_with_order_id` FK), conflicting with `FOR UPDATE` held by `transition_order_status(A, PICKED_UP)` waiting on `rider_profiles(R)`. Fixed by switching row locks in `order_repository.py` and `dispatch_repository.py` to `FOR NO KEY UPDATE` (`with_for_update(key_share=True)`), preserving full mutual exclusion for all non-PK updates while eliminating FK `FOR KEY SHARE` conflicts.

### Post-Fix Measured Results (All `0` Errors, `0` Violations, `0` Deadlocks)

| Scenario | Flags (`batch` / `surge`) | Riders / Orders | Duration | HTTP Req/s | ≤120s (C/R/A/D) | Accepted Batched Offers (Batch UUIDs) | Avg Route / Detour (km) | Surge Boosted (Max Ratio / Boost) | DB Expired | Errors / Audits |
| --- | --- | --- | ---: | ---: | --- | --- | --- | --- | ---: | --- |
| Baseline (`087bd0852a4d`) | `false` / `false` | 100 / 200 | 66.84s | 180.91 | 200/200/200/200 | 0 (0) | n/a | 0 (n/a) | 0 | 0 / 12/12 + PASS |
| Batch+Surge 200 (`f9b1de11445b`) | `true` / `true` | 100 / 200 | 66.80s | 171.36 | 200/200/200/200 | 50 (32) | 3.147 / 0.138 | 0 (0.062 / 0.0) | 17 | 0 / 12/12 + PASS |
| Batch+Surge 300 (`844647173fcc`) | `true` / `true` | 100 / 300 | 97.64s | 159.77 | 300/300/300/300 | 37 (29) | 3.572 / 0.174 | 0 (0.081 / 0.0) | 36 | 0 / 18/18 + PASS |
| Controlled Batching (`cb4e55b819c6`) | `true` / `false` | 4 / 12 (1 rest, held 4s) | 15.20s | 13.09 | 12/12/12/12 | 7 (4) | 3.269 / 0.114 | 0 (n/a) | 2 | 0 / 6/6 + PASS |
| Surge Hotspot (`9e84d4a9cf34`) | `true` / `true` | 8 / 32 (2 rest, held 6s) | 17.86s | 26.49 | 32/32/32/32 | 19 (12) | 3.485 / 0.191 | 9 (13.000 / 30.0s) | 5 | 0 / 8/8 + PASS |

### Authoritative DB-Side Latencies (ms) — Baseline vs. Batching+Surge

| Scenario | `READY → first offer` p50 / p95 / p99 / max | `READY → assigned` p50 / p95 / p99 / max |
| --- | --- | --- |
| Baseline 100×200 (`false`/`false`) | 233.19 / 416.77 / 487.03 / 541.28 | 961.68 / 1529.27 / 1857.84 / 2031.61 |
| Batch+Surge 100×200 (`true`/`true`) | 295.82 / 516.78 / 586.21 / 729.20 | 1161.73 / 2444.25 / 3240.10 / 4811.23 |
| Batch+Surge 100×300 (`true`/`true`) | 323.24 / 637.84 / 1037.48 / 1373.84 | 1311.11 / 3311.64 / 5412.28 / 9035.21 |
| Controlled Batching 4×12 | 272.07 / 7641.23 / 8657.98 / 8912.16 | 3535.06 / 8652.07 / 9038.80 / 9135.48 |
| Surge Hotspot 8×32 | 2395.61 / 11382.33 / 11596.15 / 11691.32 | 6807.01 / 11754.90 / 11934.21 / 11943.23 |

### Trade-Off & Default-Flag Decision

- **Both flags remain `false` by default.** Enabling batching + surge preserved 100% completion within 120s (`300/300` delivered in `97.64s`), zero invariant violations, and very low extra detour (`0.138–0.191 km` average across formed batches), while adding modest revalidation/expiry churn (`17–36` fast `BATCH_INCOMPATIBLE` expirations + redispatches) and slightly higher tail assignment latency compared to solo nearest-rider dispatch.
- Note that in the uncongested `100×200` and `100×300` runs, 100 riders with capacity 2 (`200` slots) kept local demand/supply ratios well below `1.5` (`max_surge_ratio=0.062–0.081`), so surge boosting correctly stayed inactive (`0` boosts); in the oversubscribed hotspot (`8×32`), demand/supply reached `13.0` and `9` offers received the bounded `30.0s` priority boost.
- Note on `distinct_batches_orders`: counts distinct `orders.batch_id` values written on the second-accepted order of each batch; `batched_offers_accepted` counts total accepted offers carrying `is_batched=true`.

### Reproducing Phase 8 Benchmarks

```powershell
$env:ENABLE_ROUTE_BATCHING = "true"
$env:ENABLE_SURGE_AWARE_DISPATCH = "true"
$env:ENABLE_RATE_LIMITING = "false"
docker compose -p tomato-bench -f docker-compose.benchmark.yml up --build -d

.venv\Scripts\python.exe scripts\simulator.py `
  --base-url http://127.0.0.1:8001 --riders 100 --orders 300 --restaurants 10 --customers 200 `
  --rider-capacity 2 --arrival-window-seconds 90 --sla-window-seconds 120 --timeout-seconds 240 `
  --ping-interval-seconds 5 --offer-poll-interval-seconds 0.5 --seed 303 `
  --audit-database-url "postgresql://bench:bench_ephemeral_password@127.0.0.1:5433/tomato_bench" `
  --audit-interval-seconds 5

docker compose -p tomato-bench -f docker-compose.benchmark.yml down -v --remove-orphans
```

---

## Phase 10 — Isolated Azure Cloud Stress Benchmark (`Standard_B2als_v2`)

*Synthetic load benchmark executed separately from the local laptop benchmarks above and distinct from real organic production traffic. Ran on an ephemeral isolated Docker Compose stack (`tomato-bench-cloud`, `127.0.0.1:8009`, auto-removed with `down -v`; zero impact on `tomato_eval` or `tomato_demo`).*

- **Hardware / Region:** Azure Linux VM (`centralindia`, Zone 1), `Standard_B2als_v2` (2 vCPU, 4 GiB RAM, AMD Linux), 32 GiB Standard SSD (`E4`), 2 GiB swap.
- **Workload (`run_id=87c55f915a96`):** 100 moving riders (cap 2), 300 orders, 10 restaurants, 200 customers, 90s arrival window, 5s location pings, baseline nearest-rider dispatch (`batching=false`, `surge=false`), rate limiting enabled.
- **Completion:** **`300 / 300` delivered in `100.08 s`** (`300/300` created, ready, assigned, and delivered within 120s; `0` queued remaining).
- **HTTP Traffic & Errors:** `13,066` requests (**`130.55 req/s`**, `3.0 ord/s`), `200: 12,766`, `201: 300`, **`0` unexpected errors**, **`0` HTTP 429s**, **`0` expired offers**, **`0` race conflicts**.
- **Authoritative DB-Side Latency (`n=300`):**
  - `READY → first offer`: min `73.2 ms` | **p50 `323.60 ms`** | **p95 `630.41 ms`** | **p99 `714.84 ms`** | max `890.31 ms`
  - `READY → assigned`: min `434.1 ms` | **p50 `1758.05 ms`** | **p95 `3444.11 ms`** | **p99 `4816.51 ms`** | max `5135.24 ms`
- **Client-Observed Polling Latency (`0.5s` poll interval):**
  - `READY → first observed offer`: p50 `913.05 ms` | p95 `2253.63 ms` | p99 `2808.02 ms` | max `4215.14 ms`
  - `READY → assignment`: p50 `1718.31 ms` | p95 `3444.80 ms` | p99 `4707.32 ms` | max `5435.75 ms`
- **Invariant Audits:** **`9 / 9` periodic audits passed**, final audit **`ok=True`**, **`0` violations across 10 checks**, max rider capacity `2/2`, `0` duplicate assignments.
- **VM Utilization (all 13 containers running simultaneously):** RAM `1.4 GiB / 3.8 GiB` (`2.5 GiB` available), Swap `20 KiB / 2.0 GiB`, Disk `6.3 GiB / 30 GiB` (`21%`).