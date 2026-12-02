import { useEffect, useState } from "react";

import { fetchKline } from "../api/client";
import type { DailyBar, MinuteBar, Period } from "../types";

interface State {
  period: Period;
  bars: (DailyBar | MinuteBar)[];
  loading: boolean;
  error: string | null;
}

export const MINUTE_PAGE_DAYS = 3;
const EMPTY_BARS: State["bars"] = [];

export function useKlineData(period: Period): State {
  const [state, setState] = useState<State>({ period, bars: EMPTY_BARS, loading: true, error: null });

  useEffect(() => {
    const controller = new AbortController();
    setState({ period, bars: EMPTY_BARS, loading: true, error: null });

    fetchKline(period, {
      days: period === "minute" ? MINUTE_PAGE_DAYS : undefined,
      signal: controller.signal,
    }).then(({ bars }) => {
      if (!controller.signal.aborted) setState({ period, bars, loading: false, error: null });
    }).catch((error: unknown) => {
      if (!controller.signal.aborted) {
        setState({ period, bars: EMPTY_BARS, loading: false, error: String(error) });
      }
    });
    return () => controller.abort();
  }, [period]);

  return state.period === period ? state : { period, bars: EMPTY_BARS, loading: true, error: null };
}
