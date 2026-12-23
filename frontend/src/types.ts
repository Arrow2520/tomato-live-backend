export type DemoPresetName = "quick" | "standard" | "stress";

export type DemoRunStatus =
  | "starting"
  | "running"
  | "stopping"
  | "completed"
  | "failed"
  | "cancelled";

export interface HealthReadyResponse {
  status: string;
  checks?: {
    database?: { status: string };
    redis?: { status: string };
  };
}

export interface DemoPresetInfo {
  name: DemoPresetName;
  label: string;
  description: string;
  riders: number;
  orders: number;
  restaurants: number;
  customers: number;
  rider_capacity: number;
  arrival_window_seconds: number;
  ping_interval_seconds: number;
  timeout_seconds: number;
  sla_window_seconds: number;
}

export interface DemoConfigResponse {
  enabled: boolean;
  default_preset: DemoPresetName;
  max_concurrent_runs: number;
  presets: DemoPresetInfo[];
}

export interface DemoRunCreateResponse {
  run_id: string;
  run_token: string;
  preset: DemoPresetName;
  status: DemoRunStatus;
  created_at: string;
  riders: number;
  orders: number;
  restaurants: number;
  customers: number;
  rider_capacity: number;
}

export interface DemoTimelineItem {
  event: string;
  timestamp: string;
  rider_id?: string;
}

export interface DemoOrderSummary {
  order_id: string;
  restaurant_id: string;
  customer_id: string;
  rider_id: string | null;
  total: number;
  status: string;
  payment_status: string;
  pickup_lat: number;
  pickup_lng: number;
  delivery_lat: number;
  delivery_lng: number;
  batch_id: string | null;
  batch_sequence: number | null;
  ready_to_assign_ms: number | null;
  timeline: DemoTimelineItem[];
}

export interface DemoRiderSummary {
  rider_id: string;
  lat: number;
  lng: number;
  capacity: number;
  active_order_count: number;
  online: boolean;
  last_seen: string | null;
}

export interface DemoEventEnvelope {
  seq: number;
  event_type: string;
  timestamp: string;
  run_id: string;
  data: Record<string, unknown>;
}

export interface DemoAuditSummary {
  checked_at: string;
  scoped: boolean;
  ok: boolean;
  total_violations: number;
  max_rider_capacity_used: number;
  max_rider_capacity_limit: number;
  active_assigned_orders: number;
  unexpired_pending_offers: number;
  checks?: Record<string, { name: string; violation_count: number; samples: string[] }>;
}

export interface DemoBatchSurgeStats {
  batched_offers_total: number;
  batched_offers_accepted: number;
  distinct_batch_ids: number;
  avg_route_km: number | null;
  avg_detour_km: number | null;
  surge_boosted_offers: number;
  max_surge_ratio: number | null;
  max_surge_boost: number | null;
}

export interface DemoCounters {
  orders_target: number;
  orders_created: number;
  orders_paid: number;
  orders_awaiting_prep: number;
  orders_ready_awaiting_rider: number;
  orders_assigned: number;
  orders_picked_up: number;
  orders_delivered: number;
  online_riders: number;
  total_riders: number;
  active_rider_slots: number;
  total_rider_capacity: number;
  orders_per_second: number;
  observed_assign_latency_p50_ms: number | null;
  observed_assign_latency_p95_ms: number | null;
}

export interface DemoRunStatusResponse {
  run_id: string;
  preset: DemoPresetName;
  status: DemoRunStatus;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  elapsed_seconds: number;
  counters: DemoCounters;
  orders: DemoOrderSummary[];
  riders: DemoRiderSummary[];
  recent_events: DemoEventEnvelope[];
  audit_latest: DemoAuditSummary | null;
  batch_surge: DemoBatchSurgeStats | null;
  result: Record<string, unknown> | null;
  error_message: string | null;
}

export interface TrackingSnapshot {
  order_id: string;
  status: string;
  payment_status: string;
  rider_id: string | null;
  lat: number | null;
  lng: number | null;
  rider_online: boolean | null;
  last_seen: string | null;
  eta_seconds: number | null;
  eta_reason: string;
  updated_at: string;
  timestamp: string;
  is_batched?: boolean;
  batch_sequence?: number | null;
}

export interface SupportAskResponse {
  order_id: string;
  answer: string;
  intent: string;
  delay_reason: string;
  delay_detected: boolean | null;
  facts: {
    status: string;
    payment_status: string;
    rider_assigned: boolean;
    rider_online: boolean | null;
    last_seen: string | null;
    eta_seconds: number | null;
    eta_reason: string;
    waiting_seconds: number | null;
    pending_offer_active: boolean;
    diagnostic_is_stale: boolean;
    delay_promise_verified: boolean;
  };
  source: "groq_tool_call" | "deterministic_fallback";
  ai_used: boolean;
  as_of: string;
}
