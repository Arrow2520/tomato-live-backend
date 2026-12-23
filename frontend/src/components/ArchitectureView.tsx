import {
  Bot,
  Cpu,
  Database,
  ExternalLink,
  GitBranch,
  Layers,
  Radio,
  ShieldCheck,
  Zap,
} from "lucide-react";
import { API_BASE_URL } from "../api";
import { GITHUB_REPO_URL, HISTORICAL_BENCHMARKS } from "../benchmarks";

const COMPONENTS = [
  {
    icon: Zap,
    title: "FastAPI REST & SSE Gateway",
    body: "Async HTTP API with JWT RBAC, pure ASGI request-ID middleware, distributed Redis rate limiting, and explicit CORS allowlist.",
  },
  {
    icon: Database,
    title: "PostgreSQL 16 (Authoritative)",
    body: "Single source of truth for orders, state transitions, idempotency keys, HMAC payment events, offers, capacity locks, and durable dispatch jobs.",
  },
  {
    icon: Layers,
    title: "Redis 7 (GEO & Pub/Sub)",
    body: "Stores rider GEO coordinates, 60s presence TTLs, atomic rate-limit counters (`ratelimit:*`), and post-commit tracking Pub/Sub signals.",
  },
  {
    icon: Cpu,
    title: "Standalone Dispatch Worker",
    body: "Consumes `dispatch_jobs` via `SELECT ... FOR UPDATE SKIP LOCKED` with recoverable leases, 30s offer expiry, and opt-in batching + surge priority.",
  },
  {
    icon: ShieldCheck,
    title: "Signed Payment Webhooks",
    body: "Verifies exact raw-byte HMAC-SHA256 `X-Signature` headers with replay protection and payment-gated restaurant acceptance.",
  },
  {
    icon: Radio,
    title: "Live SSE Tracking & ETA",
    body: "Subscribe-before-snapshot Redis Pub/Sub streams with zero held DB connections, periodic reconciliation, and route-aware Haversine ETA.",
  },
  {
    icon: Bot,
    title: "Grounded AI Support",
    body: "Single-call Groq local tool calling (`get_order_context`) with deterministic fact rendering, ownership rechecks, and zero-key fallback.",
  },
  {
    icon: GitBranch,
    title: "Deadlock-Free Concurrency",
    body: "Canonical lock order (`orders → dispatch_jobs → rider_profiles → offers`) using `FOR NO KEY UPDATE` to avoid FK `FOR KEY SHARE` cycles.",
  },
];

export function ArchitectureView() {
  return (
    <div className="space-y-6">
      <div className="rounded-xl border border-neutral-200 bg-white p-6 shadow-sm">
        <div className="flex flex-wrap items-center justify-between gap-4">
          <div>
            <h2 className="text-lg font-bold text-neutral-900">System Architecture</h2>
            <p className="mt-1 text-sm text-neutral-600">
              Modular monolith API + standalone async dispatch worker. Zero correctness-critical
              state lives in process memory.
            </p>
          </div>
          <div className="flex flex-wrap gap-2">
            <a
              href={`${API_BASE_URL}/docs`}
              target="_blank"
              rel="noreferrer"
              className="inline-flex items-center gap-1.5 rounded-lg border border-neutral-300 bg-white px-3 py-1.5 text-xs font-medium text-neutral-800 hover:bg-neutral-50"
            >
              OpenAPI /docs
              <ExternalLink className="h-3 w-3" />
            </a>
            <a
              href={GITHUB_REPO_URL}
              target="_blank"
              rel="noreferrer"
              className="inline-flex items-center gap-1.5 rounded-lg bg-neutral-900 px-3 py-1.5 text-xs font-medium text-white hover:bg-neutral-800"
            >
              GitHub Repo
              <ExternalLink className="h-3 w-3" />
            </a>
            <a
              href={`${GITHUB_REPO_URL}/blob/main/docs/benchmarks.md`}
              target="_blank"
              rel="noreferrer"
              className="inline-flex items-center gap-1.5 rounded-lg border border-neutral-300 bg-white px-3 py-1.5 text-xs font-medium text-neutral-800 hover:bg-neutral-50"
            >
              docs/benchmarks.md
              <ExternalLink className="h-3 w-3" />
            </a>
          </div>
        </div>

        {/* Clean visual architecture diagram */}
        <div className="mt-6 overflow-x-auto rounded-xl border border-neutral-200 bg-neutral-950 p-5 text-white">
          <div className="min-w-[680px] space-y-4">
            <div className="grid grid-cols-3 gap-4 text-center text-xs">
              <div className="rounded-lg border border-neutral-700 bg-neutral-900 p-3">
                <div className="font-semibold text-tomato-400">Clients &amp; Evaluators</div>
                <div className="mt-1 text-neutral-400">REST + Bearer JWT • SSE • Webhooks</div>
              </div>
              <div className="rounded-lg border border-tomato-600/60 bg-tomato-600/15 p-3">
                <div className="font-semibold text-white">FastAPI Gateway</div>
                <div className="mt-1 text-neutral-300">
                  Auth • Orders • Payments • Tracking • Support • Demo Proxy
                </div>
              </div>
              <div className="rounded-lg border border-neutral-700 bg-neutral-900 p-3">
                <div className="font-semibold text-emerald-400">Groq Cloud (Optional)</div>
                <div className="mt-1 text-neutral-400">Local tool intent • Deterministic fallback</div>
              </div>
            </div>
            <div className="flex justify-center gap-16 font-mono text-[10px] text-neutral-500">
              <span>↓ SQL + SKIP LOCKED</span>
              <span>↓ GEO + TTL + Pub/Sub</span>
              <span>↓ Async Queue</span>
            </div>
            <div className="grid grid-cols-3 gap-4 text-center text-xs">
              <div className="rounded-lg border border-sky-500/40 bg-sky-950/50 p-3">
                <div className="font-semibold text-sky-300">PostgreSQL 16</div>
                <div className="mt-1 text-neutral-400">
                  Orders • Payments • Offers • Capacity • Dispatch Jobs
                </div>
              </div>
              <div className="rounded-lg border border-amber-500/40 bg-amber-950/40 p-3">
                <div className="font-semibold text-amber-300">Redis 7</div>
                <div className="mt-1 text-neutral-400">
                  riders:geo • 60s Presence • Rate Limits • Tracking Pub/Sub
                </div>
              </div>
              <div className="rounded-lg border border-indigo-500/40 bg-indigo-950/50 p-3">
                <div className="font-semibold text-indigo-300">Dispatch Worker</div>
                <div className="mt-1 text-neutral-400">
                  Async Leases • 30s Expiry • Batching &amp; Surge Priority
                </div>
              </div>
            </div>
          </div>
        </div>

        <div className="mt-6 grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
          {COMPONENTS.map((c) => {
            const Icon = c.icon;
            return (
              <div
                key={c.title}
                className="rounded-xl border border-neutral-200 bg-neutral-50 p-4"
              >
                <Icon className="h-4 w-4 text-tomato-600" />
                <h3 className="mt-2 text-xs font-semibold text-neutral-900">{c.title}</h3>
                <p className="mt-1 text-[11px] leading-relaxed text-neutral-600">{c.body}</p>
              </div>
            );
          })}
        </div>
      </div>

      {/* Measured Benchmarks */}
      <div className="rounded-xl border border-neutral-200 bg-white p-6 shadow-sm">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 className="text-base font-bold text-neutral-900">
              Historical Measured Benchmarks (Local Docker)
            </h3>
            <p className="mt-0.5 text-xs text-neutral-500">
              Isolated disposable Compose runs with accelerated pickup/delivery timings — not
              real-world road delivery times or live simulation numbers.
            </p>
          </div>
          <span className="rounded-full bg-neutral-100 px-2.5 py-0.5 text-[11px] font-medium text-neutral-600">
            Source: docs/benchmarks.md
          </span>
        </div>
        <div className="mt-4 overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead>
              <tr className="border-b border-neutral-200 text-[11px] uppercase text-neutral-500">
                <th className="py-2 pr-4">Scenario</th>
                <th className="py-2 pr-4">Flags</th>
                <th className="py-2 pr-4">Duration</th>
                <th className="py-2 pr-4">Req/s</th>
                <th className="py-2 pr-4">≤120s</th>
                <th className="py-2 pr-4">DB Offer p50/p95</th>
                <th className="py-2 pr-4">DB Assign p95</th>
                <th className="py-2 pr-4">Batched</th>
                <th className="py-2">Violations</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-neutral-100 font-mono">
              {HISTORICAL_BENCHMARKS.map((row) => (
                <tr key={row.id} className="hover:bg-neutral-50">
                  <td className="py-2.5 pr-4 font-sans font-medium text-neutral-900">
                    {row.label}
                  </td>
                  <td className="py-2.5 pr-4 text-neutral-600">{row.flags}</td>
                  <td className="py-2.5 pr-4">{row.durationSec.toFixed(2)}s</td>
                  <td className="py-2.5 pr-4">{row.reqPerSec.toFixed(1)}</td>
                  <td className="py-2.5 pr-4 text-emerald-700 font-semibold">
                    {row.deliveredWithin120s}
                  </td>
                  <td className="py-2.5 pr-4">
                    {row.dbOfferP50Ms.toFixed(0)}ms / {row.dbOfferP95Ms.toFixed(0)}ms
                  </td>
                  <td className="py-2.5 pr-4">{row.dbAssignP95Ms.toFixed(0)}ms</td>
                  <td className="py-2.5 pr-4">{row.acceptedBatches}</td>
                  <td className="py-2.5 text-emerald-700 font-semibold">{row.violations}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}
