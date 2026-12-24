import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  AlertCircle,
  ArrowRight,
  Bike,
  CheckCircle2,
  Clock,
  ExternalLink,
  Layers,
  LayoutDashboard,
  Network,
  Package,
  Play,
  RefreshCw,
  Search,
  ShieldCheck,
  Square,
  Zap,
} from "lucide-react";
import {
  API_BASE_URL,
  ApiError,
  fetchDemoConfig,
  fetchDemoRunStatus,
  fetchHealthReady,
  launchDemoRun,
  stopDemoRun,
  streamAuthenticatedSse,
} from "./api";
import { GITHUB_REPO_URL, HISTORICAL_BENCHMARKS } from "./benchmarks";
import { ArchitectureView } from "./components/ArchitectureView";
import { LiveMap } from "./components/LiveMap";
import { OrderDetailDrawer } from "./components/OrderDetailDrawer";
import type {
  DemoConfigResponse,
  DemoEventEnvelope,
  DemoPresetInfo,
  DemoPresetName,
  DemoRunStatusResponse,
} from "./types";

type ActiveTab = "overview" | "dashboard" | "architecture";

const FALLBACK_PRESETS: DemoPresetInfo[] = [
  {
    name: "quick",
    label: "Quick Demo",
    description: "10 moving riders, 20 orders, accelerated delivery progression.",
    riders: 10,
    orders: 20,
    restaurants: 4,
    customers: 15,
    rider_capacity: 2,
    arrival_window_seconds: 6,
    ping_interval_seconds: 5,
    timeout_seconds: 90,
    sla_window_seconds: 120,
  },
  {
    name: "standard",
    label: "Standard Simulation",
    description: "100 moving riders, 200 orders, 5-second location pings.",
    riders: 100,
    orders: 200,
    restaurants: 10,
    customers: 200,
    rider_capacity: 2,
    arrival_window_seconds: 60,
    ping_interval_seconds: 5,
    timeout_seconds: 180,
    sla_window_seconds: 120,
  },
  {
    name: "stress",
    label: "Evaluator Stress Test",
    description: "100 riders, 300 orders targeting the 120-second evaluation window.",
    riders: 100,
    orders: 300,
    restaurants: 10,
    customers: 200,
    rider_capacity: 2,
    arrival_window_seconds: 90,
    ping_interval_seconds: 5,
    timeout_seconds: 240,
    sla_window_seconds: 120,
  },
];

function statusBadgeClass(status: string): string {
  switch (status) {
    case "DELIVERED":
      return "bg-emerald-50 text-emerald-700 border-emerald-200";
    case "PICKED_UP":
      return "bg-sky-50 text-sky-700 border-sky-200";
    case "READY":
      return "bg-amber-50 text-amber-800 border-amber-200";
    case "ACCEPTED":
      return "bg-indigo-50 text-indigo-700 border-indigo-200";
    case "CANCELLED":
      return "bg-red-50 text-red-700 border-red-200";
    default:
      return "bg-neutral-100 text-neutral-700 border-neutral-200";
  }
}

export default function App() {
  const [tab, setTab] = useState<ActiveTab>("overview");
  const [health, setHealth] = useState<"checking" | "ready" | "degraded">("checking");
  const [demoConfig, setDemoConfig] = useState<DemoConfigResponse | null>(null);
  const [demoUnavailableMsg, setDemoUnavailableMsg] = useState<string | null>(null);
  const [selectedPreset, setSelectedPreset] = useState<DemoPresetName>("quick");

  // Active/latest run session (token stays strictly in memory, never in URLs or localStorage).
  const [runId, setRunId] = useState<string | null>(null);
  const [runToken, setRunToken] = useState<string | null>(null);
  const [runState, setRunState] = useState<DemoRunStatusResponse | null>(null);
  const [liveEvents, setLiveEvents] = useState<DemoEventEnvelope[]>([]);
  const [launching, setLaunching] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const [orderSearch, setOrderSearch] = useState("");
  const [orderStatusFilter, setOrderStatusFilter] = useState("ALL");
  const [selectedOrderId, setSelectedOrderId] = useState<string | null>(null);
  const sseAbortRef = useRef<AbortController | null>(null);

  const checkHealthAndConfig = useCallback(async () => {
    try {
      const h = await fetchHealthReady();
      setHealth(h.status === "ready" ? "ready" : "degraded");
    } catch {
      setHealth("degraded");
    }
    try {
      const cfg = await fetchDemoConfig();
      setDemoConfig(cfg);
      setDemoUnavailableMsg(null);
      if (cfg.presets.length > 0 && !cfg.presets.some((p) => p.name === selectedPreset)) {
        setSelectedPreset(cfg.default_preset);
      }
    } catch (err) {
      setDemoConfig(null);
      if (err instanceof ApiError && err.status === 404) {
        setDemoUnavailableMsg(
          "Demo controller is disabled (ENABLE_DEMO_ENDPOINTS=false). Start docker-compose.demo.yml to launch live simulations."
        );
      } else {
        setDemoUnavailableMsg("Unable to reach backend demo controller.");
      }
    }
  }, [selectedPreset]);

  useEffect(() => {
    void checkHealthAndConfig();
    const timer = window.setInterval(() => {
      void fetchHealthReady()
        .then((h) => setHealth(h.status === "ready" ? "ready" : "degraded"))
        .catch(() => setHealth("degraded"));
    }, 15_000);
    return () => window.clearInterval(timer);
  }, [checkHealthAndConfig]);

  // Poll authoritative run status snapshot + connect one aggregate SSE stream.
  useEffect(() => {
    if (!runId || !runToken) return;
    let cancelled = false;

    const refresh = async () => {
      try {
        const snap = await fetchDemoRunStatus(runId, runToken);
        if (!cancelled) setRunState(snap);
      } catch (err) {
        if (!cancelled && err instanceof ApiError && err.status === 404) {
          setActionError("Simulation run expired or was removed.");
        }
      }
    };
    void refresh();
    const poll = window.setInterval(() => {
      void refresh();
    }, 2000);

    const abortCtrl = new AbortController();
    sseAbortRef.current = abortCtrl;
    const sseUrl = `${API_BASE_URL}/api/demo/runs/${encodeURIComponent(runId)}/events`;
    void streamAuthenticatedSse(sseUrl, runToken, abortCtrl.signal, (msg) => {
      if (cancelled) return;
      try {
        const env = JSON.parse(msg.data) as DemoEventEnvelope;
        if (env.event_type === "rider_location") {
          setRunState((prev) => {
            if (!prev) return prev;
            const rid = String(env.data.rider_id || "");
            const idx = prev.riders.findIndex((r) => r.rider_id === rid);
            if (idx === -1) return prev;
            const nextRiders = prev.riders.slice();
            nextRiders[idx] = {
              ...nextRiders[idx],
              lat: Number(env.data.lat),
              lng: Number(env.data.lng),
              online: Boolean(env.data.online ?? true),
              active_order_count: Number(
                env.data.active_order_count ?? nextRiders[idx].active_order_count
              ),
              last_seen: String(env.data.last_seen ?? env.timestamp),
            };
            return { ...prev, riders: nextRiders };
          });
          return;
        }
        setLiveEvents((prev) => {
          if (prev.some((e) => e.seq === env.seq)) return prev;
          return [...prev.slice(-99), env];
        });
      } catch {
        // Ignore malformed/heartbeat frame.
      }
    }).catch(() => {
      // Polling fallback keeps the dashboard updated if SSE disconnects.
    });

    return () => {
      cancelled = true;
      window.clearInterval(poll);
      abortCtrl.abort();
      sseAbortRef.current = null;
    };
  }, [runId, runToken]);

  const handleLaunch = async () => {
    setLaunching(true);
    setActionError(null);
    setSelectedOrderId(null);
    setLiveEvents([]);
    try {
      const created = await launchDemoRun(selectedPreset, Math.floor(Math.random() * 10000));
      setRunId(created.run_id);
      setRunToken(created.run_token);
      setRunState(null);
      setTab("dashboard");
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "Failed to launch simulation.");
    } finally {
      setLaunching(false);
    }
  };

  const handleStop = async () => {
    if (!runId || !runToken) return;
    setStopping(true);
    try {
      await stopDemoRun(runId, runToken);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "Failed to stop simulation.");
    } finally {
      setStopping(false);
    }
  };

  const presets = demoConfig?.presets?.length ? demoConfig.presets : FALLBACK_PRESETS;
  const activeRun =
    runState?.status === "starting" ||
    runState?.status === "running" ||
    runState?.status === "stopping";

  const filteredOrders = useMemo(() => {
    const orders = runState?.orders ?? [];
    const q = orderSearch.trim().toLowerCase();
    return orders.filter((o) => {
      if (orderStatusFilter !== "ALL" && o.status !== orderStatusFilter) return false;
      if (!q) return true;
      return (
        o.order_id.toLowerCase().includes(q) ||
        o.restaurant_id.toLowerCase().includes(q) ||
        (o.rider_id || "").toLowerCase().includes(q)
      );
    });
  }, [runState?.orders, orderSearch, orderStatusFilter]);

  const selectedOrder = useMemo(
    () => runState?.orders.find((o) => o.order_id === selectedOrderId) ?? null,
    [runState?.orders, selectedOrderId]
  );

  // Latency histogram buckets from live orders with ready_to_assign_ms.
  const latencyBuckets = useMemo(() => {
    const buckets = [
      { label: "<500ms", count: 0 },
      { label: "0.5–1s", count: 0 },
      { label: "1–2s", count: 0 },
      { label: "2–5s", count: 0 },
      { label: ">5s", count: 0 },
    ];
    for (const o of runState?.orders ?? []) {
      const ms = o.ready_to_assign_ms;
      if (ms == null) continue;
      if (ms < 500) buckets[0].count += 1;
      else if (ms < 1000) buckets[1].count += 1;
      else if (ms < 2000) buckets[2].count += 1;
      else if (ms < 5000) buckets[3].count += 1;
      else buckets[4].count += 1;
    }
    return buckets;
  }, [runState?.orders]);

  const maxBucket = Math.max(1, ...latencyBuckets.map((b) => b.count));

  const audit = runState?.audit_latest;
  const counters = runState?.counters;
  const invariantDisplay =
    audit != null
      ? `${audit.total_violations} violation${audit.total_violations === 1 ? "" : "s"}`
      : "Not measured";

  return (
    <div className="min-h-screen overflow-x-hidden bg-canvas text-ink">
      {/* Top Bar */}
      <header className="sticky top-0 z-30 border-b border-neutral-200 bg-white/95 backdrop-blur">
        <div className="mx-auto flex max-w-7xl items-center justify-between gap-2 px-4 py-3 sm:gap-4 sm:px-6">
          <div className="flex min-w-0 items-center gap-2.5 sm:gap-3">
            <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-tomato-600 text-white shadow-sm">
              <Zap className="h-5 w-5" />
            </div>
            <div className="min-w-0">
              <div className="truncate text-sm font-bold leading-none tracking-tight text-neutral-900">
                Tomato Live
              </div>
              <div className="mt-0.5 truncate text-[11px] text-neutral-500">
                Order Dispatch &amp; Live Tracking Ops
              </div>
            </div>
          </div>

          <nav className="hidden items-center gap-1 rounded-lg bg-neutral-100 p-1 sm:flex">
            {[
              { id: "overview", label: "Overview", icon: Activity },
              { id: "dashboard", label: "Live Dashboard", icon: LayoutDashboard },
              { id: "architecture", label: "Architecture", icon: Network },
            ].map((item) => {
              const Icon = item.icon;
              const isActive = tab === item.id;
              return (
                <button
                  key={item.id}
                  type="button"
                  onClick={() => setTab(item.id as ActiveTab)}
                  className={`inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs font-medium transition ${
                    isActive
                      ? "bg-white text-neutral-900 shadow-sm"
                      : "text-neutral-600 hover:text-neutral-900"
                  }`}
                >
                  <Icon className="h-3.5 w-3.5" />
                  {item.label}
                </button>
              );
            })}
          </nav>

          <div className="flex shrink-0 items-center gap-1.5 sm:gap-2">
            <span
              className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-[11px] font-medium ${
                health === "ready"
                  ? "border-emerald-200 bg-emerald-50 text-emerald-700"
                  : health === "degraded"
                    ? "border-red-200 bg-red-50 text-red-700"
                    : "border-neutral-200 bg-neutral-50 text-neutral-600"
              }`}
            >
              <span
                className={`h-2 w-2 rounded-full ${
                  health === "ready"
                    ? "bg-emerald-500"
                    : health === "degraded"
                      ? "bg-red-500"
                      : "bg-neutral-400"
                }`}
              />
              {health === "ready" ? "API Ready" : health === "degraded" ? "API Offline" : "Checking"}
            </span>
            <button
              type="button"
              onClick={() => void checkHealthAndConfig()}
              className="rounded-lg border border-neutral-200 p-1.5 text-neutral-500 hover:bg-neutral-50 hover:text-neutral-800"
              title="Refresh backend status"
            >
              <RefreshCw className="h-3.5 w-3.5" />
            </button>
          </div>
        </div>
        {/* Mobile tab strip */}
        <div className="flex gap-1 border-t border-neutral-100 px-4 py-2 sm:hidden">
          {(["overview", "dashboard", "architecture"] as ActiveTab[]).map((id) => (
            <button
              key={id}
              type="button"
              onClick={() => setTab(id)}
              className={`flex-1 rounded-md py-1.5 text-xs font-medium capitalize ${
                tab === id ? "bg-neutral-900 text-white" : "bg-neutral-100 text-neutral-700"
              }`}
            >
              {id}
            </button>
          ))}
        </div>
      </header>

      <main className="mx-auto max-w-7xl px-4 py-6 sm:px-6">
        {actionError && (
          <div className="mb-4 flex items-center gap-2 rounded-xl border border-red-200 bg-red-50 px-4 py-3 text-xs text-red-800">
            <AlertCircle className="h-4 w-4 shrink-0" />
            <span className="flex-1">{actionError}</span>
            <button
              type="button"
              onClick={() => setActionError(null)}
              className="font-semibold underline"
            >
              Dismiss
            </button>
          </div>
        )}

        {demoUnavailableMsg && (
          <div className="mb-4 flex items-center gap-2 rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-xs text-amber-900">
            <AlertCircle className="h-4 w-4 shrink-0" />
            <span>{demoUnavailableMsg}</span>
          </div>
        )}

        {/* OVERVIEW / HOME */}
        {tab === "overview" && (
          <div className="space-y-6">
            <section className="overflow-hidden rounded-2xl border border-neutral-200 bg-white shadow-sm">
              <div className="grid gap-6 p-5 sm:p-8 lg:grid-cols-12">
                <div className="min-w-0 lg:col-span-7">
                  <span className="inline-flex items-center gap-1.5 rounded-full bg-tomato-50 px-3 py-1 text-[11px] font-semibold text-tomato-700">
                    Accio India AI Open • Backend Engineering Track
                  </span>
                  <h1 className="mt-4 break-words text-2xl font-bold tracking-tight text-neutral-900 sm:text-4xl">
                    Real-time order dispatch without double assignments.
                  </h1>
                  <p className="mt-3 max-w-2xl text-sm leading-relaxed text-neutral-600">
                    Tomato Live pairs FastAPI, PostgreSQL 16 row-level locking, Redis GEO presence,
                    a durable async dispatch worker, live SSE tracking, and grounded AI support.
                    Launch a real synthetic simulation below to drive every API endpoint end to
                    end.
                  </p>
                  <div className="mt-6 flex flex-wrap items-center gap-3">
                    <button
                      type="button"
                      disabled={launching || !demoConfig || activeRun}
                      onClick={() => void handleLaunch()}
                      className="inline-flex items-center gap-2 rounded-xl bg-tomato-600 px-5 py-3 text-sm font-semibold text-white shadow-sm transition hover:bg-tomato-700 disabled:cursor-not-allowed disabled:opacity-50"
                    >
                      <Play className="h-4 w-4" />
                      {launching ? "Starting…" : "Launch Live Simulation"}
                    </button>
                    <button
                      type="button"
                      onClick={() => setTab("dashboard")}
                      className="inline-flex items-center gap-1.5 rounded-xl border border-neutral-300 bg-white px-4 py-3 text-sm font-medium text-neutral-800 hover:bg-neutral-50"
                    >
                      Open Dashboard
                      <ArrowRight className="h-4 w-4" />
                    </button>
                    <a
                      href={`${API_BASE_URL}/docs`}
                      target="_blank"
                      rel="noreferrer"
                      className="inline-flex items-center gap-1.5 rounded-xl border border-neutral-200 px-4 py-3 text-sm font-medium text-neutral-600 hover:bg-neutral-50 hover:text-neutral-900"
                    >
                      API Docs
                      <ExternalLink className="h-3.5 w-3.5" />
                    </a>
                    <button
                      type="button"
                      onClick={() => setTab("architecture")}
                      className="text-sm font-medium text-neutral-600 underline-offset-4 hover:text-neutral-900 hover:underline"
                    >
                      Architecture
                    </button>
                  </div>
                </div>

                {/* Preset selector */}
                <div className="min-w-0 lg:col-span-5">
                  <div className="rounded-xl border border-neutral-200 bg-neutral-50 p-4">
                    <div className="flex items-center justify-between">
                      <span className="text-xs font-semibold uppercase tracking-wide text-neutral-500">
                        Select Preset
                      </span>
                      <span className="text-[11px] text-neutral-500">
                        Max concurrent: {demoConfig?.max_concurrent_runs ?? 1}
                      </span>
                    </div>
                    <div className="mt-3 space-y-2">
                      {presets.map((p) => {
                        const selected = selectedPreset === p.name;
                        return (
                          <button
                            key={p.name}
                            type="button"
                            onClick={() => setSelectedPreset(p.name)}
                            className={`w-full rounded-xl border p-3 text-left transition ${
                              selected
                                ? "border-tomato-600 bg-white shadow-sm ring-1 ring-tomato-600"
                                : "border-neutral-200 bg-white/70 hover:bg-white"
                            }`}
                          >
                            <div className="flex flex-wrap items-center justify-between gap-1.5">
                              <span className="text-sm font-semibold text-neutral-900">
                                {p.label}
                              </span>
                              <span className="shrink-0 rounded-full bg-neutral-100 px-2 py-0.5 font-mono text-[10px] font-medium text-neutral-700">
                                {p.riders} riders • {p.orders} orders
                              </span>
                            </div>
                            <p className="mt-1 text-xs text-neutral-500">{p.description}</p>
                          </button>
                        );
                      })}
                    </div>
                    {demoConfig &&
                      FALLBACK_PRESETS.some(
                        (fp) => !demoConfig.presets.some((dp) => dp.name === fp.name)
                      ) && (
                        <div className="mt-3 rounded-lg border border-amber-200 bg-amber-50/80 px-3 py-2 text-[11px] leading-relaxed text-amber-900">
                          <span className="font-semibold">Unavailable on this deployment:</span>{" "}
                          {FALLBACK_PRESETS.filter(
                            (fp) => !demoConfig.presets.some((dp) => dp.name === fp.name)
                          )
                            .map((fp) => `${fp.label} (${fp.riders}×${fp.orders})`)
                            .join(", ")}{" "}
                          — restricted to protect evaluator resources.
                        </div>
                      )}
                  </div>
                </div>
              </div>
            </section>

            {/* Historical Benchmark Summary (clearly distinguished from live runs) */}
            <section className="rounded-2xl border border-neutral-200 bg-white p-6 shadow-sm">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <h2 className="text-base font-bold text-neutral-900">
                    Historical Measured Benchmark Results
                  </h2>
                  <p className="mt-0.5 text-xs text-neutral-500">
                    Recorded previously on isolated local Docker stacks with accelerated delivery
                    timings (separate from any live simulation you launch above).
                  </p>
                </div>
                <span className="rounded-full bg-neutral-900 px-2.5 py-0.5 text-[11px] font-medium text-white">
                  docs/benchmarks.md
                </span>
              </div>
              <div className="mt-4 grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
                <div className="rounded-xl border border-neutral-200 bg-neutral-50 p-4">
                  <div className="text-[11px] font-medium text-neutral-500">
                    Evaluator-Scale 300 (Baseline)
                  </div>
                  <div className="mt-1 text-2xl font-bold text-neutral-900">96.80s</div>
                  <div className="mt-0.5 text-[11px] text-emerald-700">
                    300 / 300 delivered ≤120s
                  </div>
                </div>
                <div className="rounded-xl border border-neutral-200 bg-neutral-50 p-4">
                  <div className="text-[11px] font-medium text-neutral-500">
                    Batch + Surge 300 (Phase 8)
                  </div>
                  <div className="mt-1 text-2xl font-bold text-neutral-900">97.64s</div>
                  <div className="mt-0.5 text-[11px] text-emerald-700">
                    37 batched • 0 deadlocks
                  </div>
                </div>
                <div className="rounded-xl border border-neutral-200 bg-neutral-50 p-4">
                  <div className="text-[11px] font-medium text-neutral-500">
                    DB First-Offer Latency (p95)
                  </div>
                  <div className="mt-1 text-2xl font-bold text-neutral-900">404ms</div>
                  <div className="mt-0.5 text-[11px] text-neutral-600">
                    {HISTORICAL_BENCHMARKS[1].dbOfferP50Ms}ms p50 (100×300)
                  </div>
                </div>
                <div className="rounded-xl border border-neutral-200 bg-neutral-50 p-4">
                  <div className="text-[11px] font-medium text-neutral-500">
                    Assignment Invariant Violations
                  </div>
                  <div className="mt-1 text-2xl font-bold text-emerald-700">0</div>
                  <div className="mt-0.5 text-[11px] text-neutral-600">
                    10/10 read-only DB audits
                  </div>
                </div>
              </div>
            </section>
          </div>
        )}

        {/* LIVE OPERATIONS DASHBOARD */}
        {tab === "dashboard" && (
          <div className="space-y-5">
            {/* Control Strip */}
            <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-neutral-200 bg-white px-4 py-3 shadow-sm">
              <div className="flex flex-wrap items-center gap-3">
                <select
                  value={selectedPreset}
                  disabled={activeRun}
                  onChange={(e) => setSelectedPreset(e.target.value as DemoPresetName)}
                  className="rounded-lg border border-neutral-300 bg-white px-3 py-1.5 text-xs font-medium text-neutral-800 focus:border-tomato-600 focus:outline-none"
                >
                  {presets.map((p) => (
                    <option key={p.name} value={p.name}>
                      {p.label} ({p.riders}r / {p.orders}o)
                    </option>
                  ))}
                </select>
                {!activeRun ? (
                  <button
                    type="button"
                    disabled={launching || !demoConfig}
                    onClick={() => void handleLaunch()}
                    className="inline-flex items-center gap-1.5 rounded-lg bg-tomato-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-tomato-700 disabled:opacity-50"
                  >
                    <Play className="h-3.5 w-3.5" />
                    {launching ? "Launching…" : "Launch Simulation"}
                  </button>
                ) : (
                  <button
                    type="button"
                    disabled={stopping}
                    onClick={() => void handleStop()}
                    className="inline-flex items-center gap-1.5 rounded-lg bg-neutral-900 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-neutral-800 disabled:opacity-50"
                  >
                    <Square className="h-3 w-3" />
                    {stopping ? "Stopping…" : "Stop Run"}
                  </button>
                )}
                {runState && (
                  <span className="inline-flex items-center gap-1.5 rounded-full bg-neutral-100 px-2.5 py-1 font-mono text-[11px] font-medium text-neutral-700">
                    {activeRun && (
                      <span className="relative flex h-2 w-2">
                        <span className="animate-pulse-ring absolute inline-flex h-full w-full rounded-full bg-tomato-500" />
                        <span className="relative inline-flex h-2 w-2 rounded-full bg-tomato-600" />
                      </span>
                    )}
                    run:{runState.run_id} • {runState.status}
                  </span>
                )}
              </div>
              <div className="flex items-center gap-3 text-xs text-neutral-500">
                <span>
                  Elapsed:{" "}
                  <strong className="font-mono text-neutral-900">
                    {runState ? `${runState.elapsed_seconds.toFixed(1)}s` : "—"}
                  </strong>
                </span>
                <span className="rounded bg-tomato-50 px-2 py-0.5 text-[10px] font-semibold text-tomato-700">
                  LIVE SIMULATION DATA
                </span>
              </div>
            </div>

            {!runState ? (
              <div className="rounded-2xl border border-dashed border-neutral-300 bg-white p-12 text-center">
                <Package className="mx-auto h-10 w-10 text-neutral-300" />
                <h3 className="mt-3 text-sm font-semibold text-neutral-900">
                  No active simulation run yet
                </h3>
                <p className="mt-1 text-xs text-neutral-500">
                  Select a preset above and click Launch Simulation to provision real synthetic
                  actors, place orders, process HMAC webhooks, and watch live dispatch unfold.
                </p>
              </div>
            ) : (
              <>
                {/* Live KPI Cards */}
                <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-6">
                  {[
                    {
                      label: "Orders Created",
                      value: `${counters?.orders_created ?? 0}/${counters?.orders_target ?? 0}`,
                    },
                    { label: "Awaiting Prep", value: counters?.orders_awaiting_prep ?? 0 },
                    {
                      label: "READY Awaiting Rider",
                      value: counters?.orders_ready_awaiting_rider ?? 0,
                    },
                    { label: "Assigned", value: counters?.orders_assigned ?? 0 },
                    { label: "Picked Up", value: counters?.orders_picked_up ?? 0 },
                    { label: "Delivered", value: counters?.orders_delivered ?? 0 },
                    {
                      label: "Online Riders",
                      value: `${counters?.online_riders ?? 0}/${counters?.total_riders ?? 0}`,
                    },
                    {
                      label: "Capacity Used",
                      value: `${counters?.active_rider_slots ?? 0}/${counters?.total_rider_capacity ?? 0}`,
                    },
                    {
                      label: "Throughput",
                      value: `${(counters?.orders_per_second ?? 0).toFixed(2)} ord/s`,
                    },
                    {
                      label: "Assign Latency p50/p95",
                      value:
                        counters?.observed_assign_latency_p50_ms != null
                          ? `${counters.observed_assign_latency_p50_ms.toFixed(0)}/${(counters.observed_assign_latency_p95_ms ?? 0).toFixed(0)}ms`
                          : "—",
                    },
                    {
                      label: "Batched Offers",
                      value: runState.batch_surge
                        ? runState.batch_surge.batched_offers_accepted
                        : "Not measured",
                    },
                    {
                      label: "DB Invariant Audit",
                      value: invariantDisplay,
                      ok: audit?.ok,
                    },
                  ].map((kpi) => (
                    <div
                      key={kpi.label}
                      className="rounded-xl border border-neutral-200 bg-white p-3 shadow-sm"
                    >
                      <div className="text-[11px] text-neutral-500">{kpi.label}</div>
                      <div
                        className={`mt-1 truncate font-mono text-base font-bold ${
                          kpi.ok === true
                            ? "text-emerald-700"
                            : kpi.ok === false
                              ? "text-red-700"
                              : "text-neutral-900"
                        }`}
                      >
                        {kpi.value}
                      </div>
                    </div>
                  ))}
                </div>

                {/* Map + Activity Feed */}
                <div className="grid gap-5 lg:grid-cols-12">
                  <div className="lg:col-span-8">
                    <LiveMap
                      riders={runState.riders}
                      orders={runState.orders}
                      selectedOrder={selectedOrder}
                      onSelectOrder={(oid) => setSelectedOrderId(oid)}
                    />
                  </div>
                  <div className="flex flex-col gap-4 lg:col-span-4">
                    {/* Latency distribution */}
                    <div className="rounded-xl border border-neutral-200 bg-white p-4 shadow-sm">
                      <div className="flex items-center justify-between">
                        <h3 className="flex items-center gap-1.5 text-xs font-semibold text-neutral-900">
                          <Clock className="h-3.5 w-3.5 text-tomato-600" />
                          Observed READY→Assign Distribution
                        </h3>
                      </div>
                      <div className="mt-3 space-y-1.5">
                        {latencyBuckets.map((b) => (
                          <div key={b.label} className="flex items-center gap-2 text-[11px]">
                            <span className="w-12 font-mono text-neutral-500">{b.label}</span>
                            <div className="h-3 flex-1 overflow-hidden rounded bg-neutral-100">
                              <div
                                className="h-full rounded bg-tomato-600 transition-all"
                                style={{ width: `${(b.count / maxBucket) * 100}%` }}
                              />
                            </div>
                            <span className="w-6 text-right font-mono text-neutral-700">
                              {b.count}
                            </span>
                          </div>
                        ))}
                      </div>
                    </div>

                    {/* Dispatch Activity Feed */}
                    <div className="flex max-h-[252px] flex-1 flex-col overflow-hidden rounded-xl border border-neutral-200 bg-white shadow-sm">
                      <div className="flex items-center justify-between border-b border-neutral-200 px-4 py-2.5">
                        <h3 className="text-xs font-semibold text-neutral-900">
                          Dispatch Activity Feed
                        </h3>
                        <span className="font-mono text-[10px] text-neutral-400">
                          {(liveEvents.length || runState.recent_events.length)} events
                        </span>
                      </div>
                      <div className="flex-1 divide-y divide-neutral-100 overflow-y-auto px-3 py-1 text-[11px]">
                        {[...(liveEvents.length ? liveEvents : runState.recent_events)]
                          .reverse()
                          .slice(0, 40)
                          .map((ev) => (
                            <div
                              key={ev.seq}
                              className="flex items-center justify-between gap-2 py-1.5"
                            >
                              <div className="min-w-0 truncate">
                                <span className="font-semibold text-neutral-800">
                                  {ev.event_type.replaceAll("_", " ")}
                                </span>
                                {typeof ev.data.order_id === "string" && (
                                  <span className="ml-1.5 font-mono text-neutral-500">
                                    #{ev.data.order_id.slice(0, 6)}
                                  </span>
                                )}
                                {Boolean(ev.data.batch_id) && (
                                  <span className="ml-1 rounded bg-indigo-50 px-1 py-0.5 text-[9px] font-semibold text-indigo-700">
                                    BATCH
                                  </span>
                                )}
                              </div>
                              <span className="shrink-0 font-mono text-[10px] text-neutral-400">
                                {new Date(ev.timestamp).toLocaleTimeString()}
                              </span>
                            </div>
                          ))}
                      </div>
                    </div>
                  </div>
                </div>

                {/* Orders Table + Riders Table */}
                <div className="grid gap-5 lg:grid-cols-12">
                  <div className="overflow-hidden rounded-xl border border-neutral-200 bg-white shadow-sm lg:col-span-8">
                    <div className="flex flex-wrap items-center justify-between gap-2 border-b border-neutral-200 px-4 py-3">
                      <h3 className="flex items-center gap-1.5 text-sm font-semibold text-neutral-900">
                        <Package className="h-4 w-4 text-tomato-600" />
                        Orders ({filteredOrders.length})
                      </h3>
                      <div className="flex shrink-0 items-center gap-1.5 sm:gap-2">
                        <div className="relative">
                          <Search className="pointer-events-none absolute left-2 top-1/2 h-3 w-3 -translate-y-1/2 text-neutral-400" />
                          <input
                            type="text"
                            value={orderSearch}
                            onChange={(e) => setOrderSearch(e.target.value)}
                            placeholder="Search ID…"
                            className="w-36 rounded-lg border border-neutral-200 py-1 pl-6 pr-2 text-xs focus:border-tomato-600 focus:outline-none"
                          />
                        </div>
                        <select
                          value={orderStatusFilter}
                          onChange={(e) => setOrderStatusFilter(e.target.value)}
                          className="rounded-lg border border-neutral-200 px-2 py-1 text-xs"
                        >
                          <option value="ALL">All statuses</option>
                          <option value="PLACED">PLACED</option>
                          <option value="ACCEPTED">ACCEPTED</option>
                          <option value="READY">READY</option>
                          <option value="PICKED_UP">PICKED_UP</option>
                          <option value="DELIVERED">DELIVERED</option>
                        </select>
                      </div>
                    </div>
                    <div className="max-h-[320px] overflow-auto">
                      <table className="w-full text-left text-xs">
                        <thead className="sticky top-0 bg-neutral-50 text-[10px] uppercase text-neutral-500">
                          <tr>
                            <th className="px-4 py-2">Order</th>
                            <th className="px-3 py-2">Rider</th>
                            <th className="px-3 py-2">Status</th>
                            <th className="px-3 py-2">Payment</th>
                            <th className="px-3 py-2">Batch</th>
                            <th className="px-4 py-2 text-right">Track / AI</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-neutral-100">
                          {filteredOrders.slice(0, 150).map((ord) => (
                            <tr
                              key={ord.order_id}
                              onClick={() => setSelectedOrderId(ord.order_id)}
                              className={`cursor-pointer hover:bg-tomato-50/40 ${
                                selectedOrderId === ord.order_id ? "bg-tomato-50" : ""
                              }`}
                            >
                              <td className="px-4 py-2 font-mono text-[11px] font-medium text-neutral-900">
                                {ord.order_id.slice(0, 8)}
                              </td>
                              <td className="px-3 py-2 font-mono text-[11px] text-neutral-600">
                                {ord.rider_id ? ord.rider_id.slice(0, 8) : "—"}
                              </td>
                              <td className="px-3 py-2">
                                <span
                                  className={`rounded-full border px-2 py-0.5 text-[10px] font-semibold ${statusBadgeClass(ord.status)}`}
                                >
                                  {ord.status}
                                </span>
                              </td>
                              <td className="px-3 py-2">
                                {ord.payment_status === "SUCCEEDED" ? (
                                  <span className="inline-flex items-center gap-1 text-[10px] font-medium text-emerald-700">
                                    <CheckCircle2 className="h-3 w-3" />
                                    PAID
                                  </span>
                                ) : (
                                  <span className="text-[10px] text-neutral-400">PENDING</span>
                                )}
                              </td>
                              <td className="px-3 py-2">
                                {ord.batch_id ? (
                                  <span className="inline-flex items-center gap-1 rounded bg-indigo-50 px-1.5 py-0.5 text-[10px] font-medium text-indigo-700">
                                    <Layers className="h-2.5 w-2.5" />
                                    #{ord.batch_sequence ?? "?"}
                                  </span>
                                ) : (
                                  <span className="text-neutral-300">—</span>
                                )}
                              </td>
                              <td className="px-4 py-2 text-right">
                                <button
                                  type="button"
                                  className="rounded border border-neutral-200 px-2 py-0.5 text-[10px] font-medium text-neutral-700 hover:border-tomato-600 hover:text-tomato-700"
                                >
                                  Inspect
                                </button>
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </div>

                  <div className="overflow-hidden rounded-xl border border-neutral-200 bg-white shadow-sm lg:col-span-4">
                    <div className="flex items-center justify-between border-b border-neutral-200 px-4 py-3">
                      <h3 className="flex items-center gap-1.5 text-sm font-semibold text-neutral-900">
                        <Bike className="h-4 w-4 text-tomato-600" />
                        Riders ({runState.riders.length})
                      </h3>
                      <span className="flex items-center gap-1 text-[11px] text-neutral-500">
                        <ShieldCheck className="h-3.5 w-3.5 text-emerald-600" />
                        cap ≤ {runState.riders[0]?.capacity ?? 2}
                      </span>
                    </div>
                    <div className="max-h-[320px] overflow-auto">
                      <table className="w-full text-left text-xs">
                        <thead className="sticky top-0 bg-neutral-50 text-[10px] uppercase text-neutral-500">
                          <tr>
                            <th className="px-3 py-2">Rider</th>
                            <th className="px-2 py-2">Load</th>
                            <th className="px-3 py-2">Coords</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-neutral-100 font-mono text-[11px]">
                          {runState.riders.slice(0, 100).map((r) => (
                            <tr key={r.rider_id}>
                              <td className="px-3 py-2">
                                <span
                                  className={`mr-1.5 inline-block h-2 w-2 rounded-full ${
                                    r.online ? "bg-emerald-500" : "bg-neutral-300"
                                  }`}
                                />
                                {r.rider_id.slice(0, 8)}
                              </td>
                              <td className="px-2 py-2">
                                <span
                                  className={
                                    r.active_order_count > 0
                                      ? "font-semibold text-tomato-600"
                                      : "text-neutral-500"
                                  }
                                >
                                  {r.active_order_count}/{r.capacity}
                                </span>
                              </td>
                              <td className="px-3 py-2 text-[10px] text-neutral-500">
                                {r.lat.toFixed(3)}, {r.lng.toFixed(3)}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </div>
                </div>
              </>
            )}
          </div>
        )}

        {/* ARCHITECTURE PAGE */}
        {tab === "architecture" && <ArchitectureView />}
      </main>

      <footer className="mt-10 border-t border-neutral-200 bg-white">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-2 px-4 py-4 text-xs text-neutral-500 sm:px-6">
          <span>Tomato Live — Backend Engineering Demonstration (Accio India AI Open 2026)</span>
          <a
            href={GITHUB_REPO_URL}
            target="_blank"
            rel="noreferrer"
            className="inline-flex items-center gap-1 hover:text-neutral-900"
          >
            Source on GitHub
            <ExternalLink className="h-3 w-3" />
          </a>
        </div>
      </footer>

      {selectedOrder && runId && runToken && (
        <OrderDetailDrawer
          runId={runId}
          runToken={runToken}
          order={selectedOrder}
          onClose={() => setSelectedOrderId(null)}
        />
      )}
    </div>
  );
}
