import { useEffect, useState } from "react";
import { Bot, CheckCircle2, Clock, Layers, Radio, Send, Sparkles, X } from "lucide-react";
import { API_BASE_URL, askDemoSupport, streamAuthenticatedSse } from "../api";
import type { DemoOrderSummary, SupportAskResponse, TrackingSnapshot } from "../types";

interface OrderDetailDrawerProps {
  runId: string;
  runToken: string;
  order: DemoOrderSummary;
  onClose: () => void;
}

const SUGGESTED_QUESTIONS = [
  "Where is my order?",
  "Why is my order late?",
  "When will my order arrive?",
];

const LIFECYCLE_STEPS = ["PLACED", "PAYMENT_SUCCEEDED", "ACCEPTED", "READY", "ASSIGNED", "PICKED_UP", "DELIVERED"];

function formatEta(seconds: number | null, reason?: string): string {
  if (seconds === null) {
    return reason ? reason.replaceAll("_", " ") : "Unavailable";
  }
  if (seconds === 0) return "Delivered";
  if (seconds < 60) return `~${seconds}s (approx)`;
  return `~${Math.round(seconds / 60)} min (approx)`;
}

export function OrderDetailDrawer({ runId, runToken, order, onClose }: OrderDetailDrawerProps) {
  const [snapshot, setSnapshot] = useState<TrackingSnapshot | null>(null);
  const [streamState, setStreamState] = useState<"connecting" | "live" | "closed" | "error">("connecting");
  const [streamError, setStreamError] = useState<string | null>(null);

  const [question, setQuestion] = useState("Where is my order?");
  const [supportLoading, setSupportLoading] = useState(false);
  const [supportError, setSupportError] = useState<string | null>(null);
  const [supportResp, setSupportResp] = useState<SupportAskResponse | null>(null);

  // Selected-order authenticated SSE stream (reuses GET /api/orders/{id}/track via run-scoped proxy).
  useEffect(() => {
    const controller = new AbortController();
    let reconnectTimer: number | undefined;
    let active = true;
    setSnapshot(null);
    setStreamError(null);
    setStreamState("connecting");

    const connect = async () => {
      try {
        const url = `${API_BASE_URL}/api/demo/runs/${encodeURIComponent(runId)}/orders/${encodeURIComponent(order.order_id)}/track`;
        await streamAuthenticatedSse(url, runToken, controller.signal, (msg) => {
          if (!active) return;
          setStreamState("live");
          if (msg.event === "tracking_unavailable" || msg.event === "auth_expired") {
            setStreamState("error");
            setStreamError(msg.event);
            return;
          }
          try {
            const parsed = JSON.parse(msg.data) as TrackingSnapshot;
            setSnapshot(parsed);
            if (parsed.status === "DELIVERED" || parsed.status === "CANCELLED") {
              setStreamState("closed");
            }
          } catch {
            // Ignore non-JSON heartbeat payloads.
          }
        });
        if (active && !controller.signal.aborted) {
          setStreamState((prev) => (prev === "error" ? prev : "closed"));
        }
      } catch (err) {
        if (!active || controller.signal.aborted) return;
        setStreamState("error");
        setStreamError(err instanceof Error ? err.message : "SSE connection interrupted");
        reconnectTimer = window.setTimeout(() => {
          if (active && !controller.signal.aborted) {
            setStreamState("connecting");
            void connect();
          }
        }, 2500);
      }
    };

    void connect();

    return () => {
      active = false;
      controller.abort();
      if (reconnectTimer !== undefined) window.clearTimeout(reconnectTimer);
    };
  }, [runId, runToken, order.order_id]);

  // Reset support panel when switching selected order.
  useEffect(() => {
    setSupportResp(null);
    setSupportError(null);
  }, [order.order_id]);

  const submitSupport = async (q: string) => {
    const trimmed = q.trim();
    if (!trimmed) return;
    setQuestion(trimmed);
    setSupportLoading(true);
    setSupportError(null);
    try {
      const resp = await askDemoSupport(runId, runToken, order.order_id, trimmed);
      setSupportResp(resp);
    } catch (err) {
      setSupportError(err instanceof Error ? err.message : "Unable to contact support endpoint.");
    } finally {
      setSupportLoading(false);
    }
  };

  const reached = new Set(order.timeline.map((item) => item.event));
  const currentStatus = snapshot?.status || order.status;
  const isBatched = snapshot?.is_batched || Boolean(order.batch_id);
  const batchSeq = snapshot?.batch_sequence ?? order.batch_sequence;

  return (
    <div className="fixed inset-y-0 right-0 z-50 flex w-full max-w-lg flex-col border-l border-neutral-200 bg-white shadow-2xl">
      {/* Header */}
      <div className="flex items-start justify-between border-b border-neutral-200 bg-neutral-900 px-5 py-4 text-white">
        <div>
          <div className="flex items-center gap-2">
            <span className="font-mono text-xs text-neutral-400">ORDER</span>
            <span className="font-mono text-sm font-semibold">{order.order_id.slice(0, 13)}…</span>
          </div>
          <div className="mt-1.5 flex flex-wrap items-center gap-2">
            <span className="rounded-full bg-tomato-600 px-2.5 py-0.5 text-[11px] font-semibold">
              {currentStatus}
            </span>
            <span className="flex items-center gap-1 rounded-full bg-neutral-800 px-2 py-0.5 text-[11px] text-neutral-300">
              <Radio
                className={`h-3 w-3 ${
                  streamState === "live"
                    ? "text-emerald-400"
                    : streamState === "error"
                      ? "text-amber-400"
                      : "text-neutral-400"
                }`}
              />
              SSE {streamState}
            </span>
            {isBatched && (
              <span className="flex items-center gap-1 rounded-full bg-indigo-500/20 px-2 py-0.5 text-[11px] font-medium text-indigo-200">
                <Layers className="h-3 w-3" />
                Batched{batchSeq ? ` • Stop #${batchSeq}` : ""}
              </span>
            )}
          </div>
        </div>
        <button
          type="button"
          onClick={onClose}
          className="rounded-md p-1.5 text-neutral-400 hover:bg-neutral-800 hover:text-white"
          aria-label="Close order details"
        >
          <X className="h-5 w-5" />
        </button>
      </div>

      <div className="flex-1 space-y-5 overflow-y-auto p-5">
        {streamError && (
          <div className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800">
            Tracking stream notice: {streamError}
          </div>
        )}

        {/* Live Tracking Snapshot */}
        <section className="rounded-xl border border-neutral-200 bg-neutral-50 p-4">
          <div className="flex items-center justify-between">
            <h4 className="text-xs font-semibold uppercase tracking-wide text-neutral-500">
              Customer Live Tracking (SSE)
            </h4>
            <Clock className="h-3.5 w-3.5 text-neutral-400" />
          </div>
          <div className="mt-3 grid grid-cols-2 gap-3 text-sm">
            <div>
              <div className="text-[11px] text-neutral-500">Assigned Rider</div>
              <div className="font-mono text-xs font-medium text-neutral-900">
                {(snapshot?.rider_id || order.rider_id)?.slice(0, 10) || "Unassigned"}
              </div>
            </div>
            <div>
              <div className="text-[11px] text-neutral-500">Estimated Arrival</div>
              <div className="font-semibold text-neutral-900">
                {snapshot ? formatEta(snapshot.eta_seconds, snapshot.eta_reason) : "Awaiting SSE…"}
              </div>
            </div>
            <div>
              <div className="text-[11px] text-neutral-500">Rider Presence</div>
              <div className="text-xs font-medium text-neutral-800">
                {snapshot?.rider_online === true
                  ? "Online (live)"
                  : snapshot?.rider_online === false
                    ? "Offline"
                    : "—"}
              </div>
            </div>
            <div>
              <div className="text-[11px] text-neutral-500">Rider Coordinates</div>
              <div className="font-mono text-xs text-neutral-700">
                {snapshot?.lat != null && snapshot?.lng != null
                  ? `${snapshot.lat.toFixed(4)}, ${snapshot.lng.toFixed(4)}`
                  : "—"}
              </div>
            </div>
          </div>
          <p className="mt-2.5 text-[11px] text-neutral-500">
            ETA is a distance-based Haversine approximation (includes preceding stop if batched).
          </p>
        </section>

        {/* Order Lifecycle Timeline */}
        <section>
          <h4 className="mb-2.5 text-xs font-semibold uppercase tracking-wide text-neutral-500">
            Order Lifecycle Timeline
          </h4>
          <ol className="space-y-2 border-l-2 border-neutral-200 pl-4">
            {LIFECYCLE_STEPS.map((step) => {
              const hit = order.timeline.find((t) => t.event === step);
              const done = reached.has(step);
              return (
                <li key={step} className="relative flex items-center justify-between text-xs">
                  <span
                    className={`absolute -left-[22px] h-2.5 w-2.5 rounded-full border-2 ${
                      done
                        ? "border-tomato-600 bg-tomato-600"
                        : "border-neutral-300 bg-white"
                    }`}
                  />
                  <span className={done ? "font-semibold text-neutral-900" : "text-neutral-400"}>
                    {step.replaceAll("_", " ")}
                  </span>
                  <span className="font-mono text-[10px] text-neutral-400">
                    {hit ? new Date(hit.timestamp).toLocaleTimeString() : "pending"}
                  </span>
                </li>
              );
            })}
          </ol>
        </section>

        {/* AI Customer Support Panel */}
        <section className="rounded-xl border border-neutral-200 bg-white p-4 shadow-sm">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              <Bot className="h-4 w-4 text-tomato-600" />
              <h4 className="text-sm font-semibold text-neutral-900">AI Customer Support</h4>
            </div>
            <span className="rounded-full bg-neutral-100 px-2 py-0.5 text-[10px] font-medium text-neutral-600">
              POST /api/support/ask
            </span>
          </div>
          <p className="mt-1 text-[11px] text-neutral-500">
            Grounded answers from live PostgreSQL/Redis state via Groq local tool calling or
            deterministic fallback.
          </p>

          <div className="mt-3 flex flex-wrap gap-1.5">
            {SUGGESTED_QUESTIONS.map((q) => (
              <button
                key={q}
                type="button"
                disabled={supportLoading}
                onClick={() => void submitSupport(q)}
                className="rounded-full border border-neutral-200 bg-neutral-50 px-2.5 py-1 text-[11px] font-medium text-neutral-700 hover:border-tomato-500 hover:bg-tomato-50 hover:text-tomato-700 disabled:opacity-50"
              >
                {q}
              </button>
            ))}
          </div>

          <form
            className="mt-3 flex gap-2"
            onSubmit={(e) => {
              e.preventDefault();
              void submitSupport(question);
            }}
          >
            <input
              type="text"
              value={question}
              onChange={(e) => setQuestion(e.target.value)}
              placeholder="Ask about this order..."
              className="flex-1 rounded-lg border border-neutral-300 px-3 py-1.5 text-xs focus:border-tomato-600 focus:outline-none focus:ring-1 focus:ring-tomato-600"
            />
            <button
              type="submit"
              disabled={supportLoading}
              className="inline-flex items-center gap-1 rounded-lg bg-neutral-900 px-3 py-1.5 text-xs font-medium text-white hover:bg-neutral-800 disabled:opacity-50"
            >
              <Send className="h-3 w-3" />
              Ask
            </button>
          </form>

          {supportError && (
            <div className="mt-3 rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-700">
              {supportError}
            </div>
          )}

          {supportResp && (
            <div className="mt-3 space-y-2.5 rounded-lg border border-neutral-200 bg-neutral-50 p-3 text-xs">
              <div className="flex flex-wrap items-center gap-1.5">
                {supportResp.ai_used ? (
                  <span className="inline-flex items-center gap-1 rounded-full bg-emerald-100 px-2 py-0.5 text-[10px] font-semibold text-emerald-800">
                    <Sparkles className="h-3 w-3" />
                    AI Tool Call (Groq)
                  </span>
                ) : (
                  <span className="inline-flex items-center gap-1 rounded-full bg-amber-100 px-2 py-0.5 text-[10px] font-semibold text-amber-800">
                    <CheckCircle2 className="h-3 w-3" />
                    Deterministic Fallback
                  </span>
                )}
                <span className="rounded bg-white px-1.5 py-0.5 font-mono text-[10px] text-neutral-600 border border-neutral-200">
                  {supportResp.facts.status}
                </span>
                {supportResp.delay_reason !== supportResp.facts.status && (
                  <span className="rounded bg-white px-1.5 py-0.5 font-mono text-[10px] text-neutral-600 border border-neutral-200">
                    {supportResp.delay_reason}
                  </span>
                )}
              </div>
              <p className="leading-relaxed text-neutral-800">{supportResp.answer}</p>
              <div className="flex flex-wrap gap-3 text-[10px] text-neutral-500">
                <span>ETA: {formatEta(supportResp.facts.eta_seconds, supportResp.facts.eta_reason)}</span>
                <span>Source: {supportResp.source}</span>
                <span>ai_used: {String(supportResp.ai_used)}</span>
              </div>
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
