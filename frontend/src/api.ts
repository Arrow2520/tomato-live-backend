import type {
  DemoConfigResponse,
  DemoPresetName,
  DemoRunCreateResponse,
  DemoRunStatusResponse,
  HealthReadyResponse,
  SupportAskResponse,
} from "./types";

const RAW_BASE = (import.meta.env.VITE_API_BASE_URL as string | undefined) || "http://127.0.0.1:8002";
export const API_BASE_URL = RAW_BASE.replace(/\/+$/, "");

export class ApiError extends Error {
  status: number;
  code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

async function parseJsonOrThrow<T>(resp: Response): Promise<T> {
  let body: unknown = null;
  try {
    body = await resp.json();
  } catch {
    body = null;
  }
  if (!resp.ok) {
    const errObj =
      body && typeof body === "object" && "error" in body
        ? (body as { error?: { code?: string; message?: string } }).error
        : undefined;
    throw new ApiError(
      resp.status,
      errObj?.code || `HTTP_${resp.status}`,
      errObj?.message || `Request failed with status ${resp.status}.`
    );
  }
  return body as T;
}

export async function fetchHealthReady(): Promise<HealthReadyResponse> {
  const resp = await fetch(`${API_BASE_URL}/health/ready`, {
    method: "GET",
    headers: { Accept: "application/json" },
  });
  return parseJsonOrThrow<HealthReadyResponse>(resp);
}

export async function fetchDemoConfig(): Promise<DemoConfigResponse> {
  const resp = await fetch(`${API_BASE_URL}/api/demo/config`, {
    method: "GET",
    headers: { Accept: "application/json" },
  });
  return parseJsonOrThrow<DemoConfigResponse>(resp);
}

export async function launchDemoRun(
  preset: DemoPresetName,
  seed = 42
): Promise<DemoRunCreateResponse> {
  const resp = await fetch(`${API_BASE_URL}/api/demo/runs`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify({ preset, seed }),
  });
  return parseJsonOrThrow<DemoRunCreateResponse>(resp);
}

export async function fetchDemoRunStatus(
  runId: string,
  runToken: string
): Promise<DemoRunStatusResponse> {
  const resp = await fetch(`${API_BASE_URL}/api/demo/runs/${encodeURIComponent(runId)}`, {
    method: "GET",
    headers: {
      Accept: "application/json",
      "X-Demo-Run-Token": runToken,
    },
  });
  return parseJsonOrThrow<DemoRunStatusResponse>(resp);
}

export async function stopDemoRun(runId: string, runToken: string): Promise<void> {
  const resp = await fetch(`${API_BASE_URL}/api/demo/runs/${encodeURIComponent(runId)}/stop`, {
    method: "POST",
    headers: {
      Accept: "application/json",
      "X-Demo-Run-Token": runToken,
    },
  });
  await parseJsonOrThrow<unknown>(resp);
}

export async function askDemoSupport(
  runId: string,
  runToken: string,
  orderId: string,
  question: string
): Promise<SupportAskResponse> {
  const resp = await fetch(
    `${API_BASE_URL}/api/demo/runs/${encodeURIComponent(runId)}/orders/${encodeURIComponent(orderId)}/support`,
    {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
        "X-Demo-Run-Token": runToken,
      },
      body: JSON.stringify({ question }),
    }
  );
  return parseJsonOrThrow<SupportAskResponse>(resp);
}

export interface ParsedSseMessage {
  event: string;
  data: string;
}

/**
 * Authenticated streaming SSE client using `fetch` so secrets/tokens stay in
 * request headers (`X-Demo-Run-Token`) and never appear in URL query strings.
 */
export async function streamAuthenticatedSse(
  url: string,
  runToken: string,
  signal: AbortSignal,
  onEvent: (msg: ParsedSseMessage) => void
): Promise<void> {
  const resp = await fetch(url, {
    method: "GET",
    headers: {
      Accept: "text/event-stream",
      "X-Demo-Run-Token": runToken,
    },
    signal,
  });
  if (!resp.ok) {
    throw new ApiError(resp.status, `SSE_HTTP_${resp.status}`, `Stream returned HTTP ${resp.status}.`);
  }
  if (!resp.body) {
    throw new ApiError(500, "NO_STREAM_BODY", "Response body stream is unavailable.");
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });

      let sepIdx = buffer.indexOf("\n\n");
      while (sepIdx !== -1) {
        const rawBlock = buffer.slice(0, sepIdx);
        buffer = buffer.slice(sepIdx + 2);

        let eventName = "message";
        const dataLines: string[] = [];
        for (const rawLine of rawBlock.split("\n")) {
          const line = rawLine.replace(/\r$/, "");
          if (!line || line.startsWith(":")) continue;
          if (line.startsWith("event:")) {
            eventName = line.slice(6).trim();
          } else if (line.startsWith("data:")) {
            dataLines.push(line.slice(5).trimStart());
          }
        }
        if (dataLines.length > 0) {
          onEvent({ event: eventName, data: dataLines.join("\n") });
        }
        sepIdx = buffer.indexOf("\n\n");
      }
    }
  } finally {
    await reader.cancel().catch(() => {});
  }
}
