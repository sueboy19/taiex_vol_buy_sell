export interface DailyBar {
  timestamp: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number | null;
  value: number | null;
  transactions: number | null;
  margin_value: number | null;
  margin_balance: number | null;
  margin_buy: number | null;
  margin_sell: number | null;
  short_balance: number | null;
  short_buy: number | null;
  short_sell: number | null;
  call_vol: number | null;
  put_vol: number | null;
  pcr_vol: number | null;
  call_oi: number | null;
  put_oi: number | null;
  pcr_oi: number | null;
}

export interface MinuteBar {
  timestamp: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  volume_available?: boolean;
}

export interface LatestMinute {
  timestamp: number;
  volumeAvailable: boolean;
}

export interface KlineResponse {
  period: "day" | "minute";
  bars: DailyBar[] | MinuteBar[];
}

export interface RealtimeUpdate {
  timestamp: number;
  open?: number;
  high?: number;
  low?: number;
  close?: number;
  volume?: number;
}

export interface RealtimeMessage extends RealtimeUpdate {
  type: "minute" | "volume";
  updates?: RealtimeUpdate[];
}

export type Period = "day" | "minute";
