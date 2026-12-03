import { useCallback, useEffect, useRef, useState } from "react";
import { dispose, init, LoadDataType } from "klinecharts";
import type { Chart, KLineData } from "klinecharts";

import { fetchKline } from "../api/client";
import { MINUTE_PAGE_DAYS } from "../hooks/useKlineData";
import { marketDateKey } from "../lib/marketTime";
import { setupChartExtensions } from "../lib/chartExtensions";
import { loadOverlays, saveOverlays, StoredOverlay } from "../store/overlays";
import type { DailyBar, LatestMinute, MinuteBar, Period, RealtimeMessage } from "../types";

export interface ChartHandle {
  clearAll: () => void;
}

interface ChartProps {
  period: Period;
  bars: (DailyBar | MinuteBar)[];
  loading: boolean;
  realtimeMessages: RealtimeMessage[];
  reconnects: number;
  onLatestMinute: (bar: LatestMinute | null) => void;
  activeTool: string | null;
  onToolConsumed: () => void;
  clearSignal: number;
  redUp: boolean;
}

const CHART_ID = "taiex-chart";
let uid = 0;

function chartBar(bar: DailyBar | MinuteBar): KLineData {
  const missingVolume = "volume_available" in bar && bar.volume_available === false;
  return { ...bar, volume: missingVolume ? undefined : bar.volume ?? undefined };
}

export function Chart({
  period,
  bars,
  loading,
  realtimeMessages,
  reconnects,
  onLatestMinute,
  activeTool,
  onToolConsumed,
  clearSignal,
  redUp,
}: ChartProps): JSX.Element {
  const chartRef = useRef<Chart | null>(null);
  const wrapperRef = useRef<HTMLDivElement>(null);
  const [containerH, setContainerH] = useState(0);
  const moreHistory = useRef(false);
  const waitingForPrice = useRef(new Map<number, number>());
  const duringLoad = useRef<RealtimeMessage[]>([]);
  const duringReconnect = useRef<RealtimeMessage[] | null>(null);
  const historyRequest = useRef<AbortController | null>(null);
  const overlaysRef = useRef<StoredOverlay[]>([]);
  const periodRef = useRef(period);
  periodRef.current = period;
  const activeToolRef = useRef<string | null>(activeTool);
  activeToolRef.current = activeTool;
  const eraserActiveRef = useRef(false);
  eraserActiveRef.current = activeTool === "eraser";
  const progressIdRef = useRef<string | null>(null);

  const handleOverlayClick = useCallback((id: string) => () => {
    if (!eraserActiveRef.current) return;
    const chart = chartRef.current;
    if (!chart) return;
    chart.removeOverlay(id);
    overlaysRef.current = overlaysRef.current.filter((o) => o.id !== id);
    saveOverlays(overlaysRef.current);
  }, []);

  const restoreOverlays = useCallback((chart: Chart) => {
    overlaysRef.current = loadOverlays();
    for (const ov of overlaysRef.current) {
      chart.createOverlay({
        id: ov.id,
        name: ov.name,
        points: ov.points,
        mode: "normal",
        lock: false,
        extendData: ov.id,
        onClick: handleOverlayClick(ov.id),
      } as never);
    }
  }, [handleOverlayClick]);

  const startDrawing = useCallback(
    (tool: string) => {
      const chart = chartRef.current;
      if (!chart) return;
      const id = `ov_${Date.now()}_${uid++}`;
      const createdId = chart.createOverlay({
        id,
        name: tool,
        onDrawEnd: (event: { overlay?: { points?: unknown[] } }) => {
          const pts = event?.overlay?.points ?? [];
          if (pts.length > 0) {
            overlaysRef.current.push({ id, name: tool, points: pts });
            saveOverlays(overlaysRef.current);
          }
          progressIdRef.current = null;
          // 工具仍選取中 → 接著畫下一條（微任務延後，避開 klinecharts 當下事件）
          if (activeToolRef.current === tool) {
            queueMicrotask(() => startDrawing(tool));
          }
          return false;
        },
        onClick: handleOverlayClick(id),
      } as never);
      if (createdId !== null) {
        progressIdRef.current = id;
      } else {
        onToolConsumed();
      }
    },
    [onToolConsumed, handleOverlayClick],
  );

  useEffect(() => {
    setupChartExtensions();
    const chart = init(CHART_ID);
    if (!chart) return;
    chartRef.current = chart;
    chart.setTimezone("Asia/Taipei");

    chart.setStyles({
      candle: {
        type: "candle_solid",
        tooltip: { showRule: "follow_cross" },
      },
      indicator: {
        lastValueMark: { show: false },
      },
      grid: { show: false },
    } as never);

    chart.createIndicator("VOL", false, { id: "vol_pane", height: 120, dragEnabled: true } as never);
    chart.createIndicator("FOREIGN_FUTURE", false, { id: "ff_pane", height: 100, dragEnabled: true } as never);
    chart.createIndicator("PUT_CALL_RATIO", false, { id: "pcr_pane", height: 100, dragEnabled: true } as never);
    chart.createIndicator("OPTION_OI", false, { id: "oi_pane", height: 100, dragEnabled: true } as never);
    chart.createIndicator("MARGIN_PURCHASE", false, { id: "margin_buy_pane", height: 100, dragEnabled: true } as never);
    chart.createIndicator("MARGIN_SHORTSALE", false, { id: "margin_short_pane", height: 100, dragEnabled: true } as never);

    restoreOverlays(chart);

    return () => {
      dispose(CHART_ID);
      chartRef.current = null;
    };
  }, [restoreOverlays]);

  // 追蹤圖表容器高度
  useEffect(() => {
    const el = wrapperRef.current;
    if (!el) return;
    const update = () => setContainerH(el.clientHeight);
    update();
    const ro = new ResizeObserver(update);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  // 大盤 K 線佔約 1/3：6 個副圖平分其餘 2/3
  useEffect(() => {
    const chart = chartRef.current;
    if (!chart || containerH === 0) return;
    const subH = Math.max(70, Math.round(((containerH - 30) * 2) / 3 / 6));
    for (const id of ["vol_pane", "ff_pane", "pcr_pane", "oi_pane", "margin_buy_pane", "margin_short_pane"]) {
      chart.setPaneOptions({ id, height: subH } as never);
    }
  }, [containerH]);

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;
    const up = redUp ? "#ef5350" : "#26a69a";
    const down = redUp ? "#26a69a" : "#ef5350";
    chart.setStyles({
      candle: {
        bar: {
          upColor: up,
          downColor: down,
          noChangeColor: "#888888",
          upBorderColor: up,
          downBorderColor: down,
          noChangeBorderColor: "#888888",
          upWickColor: up,
          downWickColor: down,
          noChangeWickColor: "#888888",
        },
      },
      indicator: {
        bars: [{ upColor: up, downColor: down, noChangeColor: "#888888" }],
      },
    } as never);
  }, [redUp]);

  const reportLatestMinute = useCallback((bar?: KLineData) => {
    onLatestMinute(bar ? { timestamp: bar.timestamp, volumeAvailable: bar.volume != null } : null);
  }, [onLatestMinute]);

  const mergeBars = useCallback((messages: RealtimeMessage[], snapshot: MinuteBar[] = []) => {
    const chart = chartRef.current;
    if (!chart || periodRef.current !== "minute") return;
    const existing = chart.getDataList();
    const tail = existing[existing.length - 1]?.timestamp ?? 0;
    const oldest = existing[0]?.timestamp ?? 0;
    const byTime = new Map(existing.map((bar) => [bar.timestamp, bar]));
    const changed = new Set<number>();

    for (const bar of snapshot) {
      byTime.set(bar.timestamp, chartBar(bar));
      waitingForPrice.current.delete(bar.timestamp);
      changed.add(bar.timestamp);
    }

    for (const message of messages) {
      for (const update of message.updates ?? [message]) {
        const ts = update.timestamp;
        if (!Number.isFinite(ts) || ts < oldest) continue;
        const previous = byTime.get(ts);
        if (message.type === "volume") {
          if (update.volume === undefined) continue;
          if (previous) {
            if (previous.volume === update.volume) continue;
            byTime.set(ts, { ...previous, volume: update.volume });
            changed.add(ts);
          } else {
            waitingForPrice.current.set(ts, update.volume);
          }
          continue;
        }
        const { open, high, low, close } = update;
        if (open === undefined || high === undefined || low === undefined || close === undefined) continue;
        byTime.set(ts, {
          timestamp: ts, open, high, low, close,
          volume: waitingForPrice.current.get(ts) ?? update.volume ?? previous?.volume,
        });
        waitingForPrice.current.delete(ts);
        changed.add(ts);
      }
    }
    const oldestPending = (existing[existing.length - 1]?.timestamp ?? Date.now()) - 24 * 60 * 60 * 1000;
    for (const ts of waitingForPrice.current.keys()) {
      if (ts < oldestPending) waitingForPrice.current.delete(ts);
    }

    const updates = [...changed].sort((a, b) => a - b);
    if (updates.length === 0) return;
    if (updates.length > 1 || updates[0] < tail) {
      const range = chart.getVisibleRange();
      const anchor = range.to < existing.length ? existing[Math.max(0, range.to - 1)]?.timestamp : undefined;
      const sorted = [...byTime.values()].sort((a, b) => a.timestamp - b.timestamp);
      // A history request belongs to the pre-reset chart. Keep its result out of the new data.
      historyRequest.current?.abort();
      chart.applyNewData(sorted, moreHistory.current);
      if (anchor !== undefined) chart.scrollToTimestamp(anchor);
    } else {
      chart.updateData(byTime.get(updates[0])!);
    }
    reportLatestMinute(byTime.get(Math.max(tail, updates[updates.length - 1])));
  }, [reportLatestMinute]);

  useEffect(() => {
    waitingForPrice.current.clear();
    duringLoad.current = [];
    duringReconnect.current = null;
    return () => historyRequest.current?.abort();
  }, [period]);

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;
    chart.overrideIndicator({ name: "VOL", shortName: period === "minute" ? "成交量（交易單位）" : "成交量（股）" }, "vol_pane");
    chart.setLoadDataCallback(({ type, data, callback }) => {
      if (type !== LoadDataType.Forward || period !== "minute" || !data || !moreHistory.current) {
        callback([], false);
        return;
      }
      const cutoff = Date.parse(marketDateKey(data.timestamp)) - 24 * 60 * 60 * 1000;
      const controller = new AbortController();
      historyRequest.current = controller;
      fetchKline("minute", {
        days: MINUTE_PAGE_DAYS,
        end: new Date(cutoff).toISOString().slice(0, 10),
        signal: controller.signal,
      }).then(({ bars: earlier }) => {
        if (controller.signal.aborted || periodRef.current !== period) return;
        moreHistory.current = earlier.length > 0;
        callback(earlier.map(chartBar), moreHistory.current);
      }).catch(() => {
        if (!controller.signal.aborted && periodRef.current === period) callback([], true);
      }).finally(() => {
        if (historyRequest.current === controller) historyRequest.current = null;
      });
    });
  }, [period]);

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;
    moreHistory.current = !loading && period === "minute" && bars.length > 0;
    const chartBars = bars.map(chartBar);
    chart.applyNewData(chartBars, moreHistory.current);
    reportLatestMinute(!loading && period === "minute" ? chartBars[chartBars.length - 1] : undefined);
    if (!loading && period === "minute") {
      const buffered = duringLoad.current;
      duringLoad.current = [];
      mergeBars(buffered);
    }
  }, [bars, loading, mergeBars, period, reportLatestMinute]);

  useEffect(() => {
    if (period !== "minute" || realtimeMessages.length === 0) return;
    if (loading) {
      duringLoad.current.push(...realtimeMessages);
      return;
    }
    duringReconnect.current?.push(...realtimeMessages);
    mergeBars(realtimeMessages);
  }, [mergeBars, period, realtimeMessages, loading]);

  useEffect(() => {
    if (period !== "minute" || reconnects === 0) return;
    const controller = new AbortController();
    const current = chartRef.current?.getDataList() ?? [];
    const last = current[current.length - 1];
    const captured: RealtimeMessage[] = [];
    duringReconnect.current = captured;
    fetchKline("minute", {
      start: last ? marketDateKey(last.timestamp) : undefined,
      days: last ? undefined : MINUTE_PAGE_DAYS,
      signal: controller.signal,
    }).then(({ bars: recovered }) => {
      if (!controller.signal.aborted) mergeBars(captured, recovered as MinuteBar[]);
    }).catch((error: unknown) => {
      if (!controller.signal.aborted) console.warn("Minute history refresh failed after reconnect", error);
    }).finally(() => {
      if (duringReconnect.current === captured) duringReconnect.current = null;
    });
    return () => controller.abort();
  }, [mergeBars, period, reconnects]);

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;
    if (!activeTool) {
      if (progressIdRef.current) {
        chart.removeOverlay(progressIdRef.current);
        progressIdRef.current = null;
      }
      return;
    }
    // 橡皮擦：不畫新線，僅啟用「點擊既有線刪除」
    if (activeTool === "eraser") return;
    startDrawing(activeTool);
  }, [activeTool, startDrawing]);

  useEffect(() => {
    if (clearSignal === 0) return;
    chartRef.current?.removeOverlay();
    progressIdRef.current = null;
    overlaysRef.current = [];
    saveOverlays([]);
  }, [clearSignal]);

  return (
    <div ref={wrapperRef} style={{ position: "relative", width: "100%", height: "100%" }}>
      <div id={CHART_ID} style={{ width: "100%", height: "100%" }} />
      {loading && (
        <div
          style={{
            position: "absolute",
            top: 12,
            right: 12,
            background: "rgba(0,0,0,0.6)",
            color: "#fff",
            padding: "4px 12px",
            borderRadius: 4,
            fontSize: 13,
          }}
        >
          載入中…
        </div>
      )}
    </div>
  );
}
