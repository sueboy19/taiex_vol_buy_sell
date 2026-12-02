import type { KlineResponse, Period } from "../types";

interface KlineOptions {
  days?: number;
  start?: string;
  end?: string;
  signal?: AbortSignal;
}

export async function fetchKline(period: Period, options: KlineOptions = {}): Promise<KlineResponse> {
  const params = new URLSearchParams({ period });
  if (options.days !== undefined) params.set("days", String(options.days));
  if (options.start) params.set("start", options.start);
  if (options.end) params.set("end", options.end);
  const resp = await fetch(`/api/kline?${params}`, { signal: options.signal });
  if (!resp.ok) throw new Error(`fetchKline failed: ${resp.status}`);
  return resp.json();
}

export function getWsUrl(): string {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  return `${proto}://${location.host}/ws/realtime`;
}
