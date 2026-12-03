import { useEffect, useState } from "react";

import { isMarketOpen, marketDateKey } from "../lib/marketTime";
import type { LatestMinute } from "../types";

const taipeiTime = new Intl.DateTimeFormat("zh-TW", {
  timeZone: "Asia/Taipei",
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
});

export function MinuteStatus({ latest }: { latest: LatestMinute | null }): JSX.Element {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 15_000);
    return () => window.clearInterval(timer);
  }, []);

  const inSession = isMarketOpen(new Date(now));
  const sessionDate = marketDateKey(now);
  const latestDate = latest && marketDateKey(latest.timestamp);
  const sameDay = latestDate === sessionDate;
  let timing = "";
  if (latest && inSession) {
    if (!sameDay) {
      timing = "今日指數尚未更新";
    } else {
      const minutes = Math.max(0, Math.floor((now - latest.timestamp) / 60_000));
      timing = minutes === 0 ? "落後不到 1 分鐘" : `約落後 ${minutes} 分鐘`;
    }
  }

  return (
    <div style={{
      display: "flex", flexWrap: "wrap", gap: "4px 16px", padding: "5px 12px",
      color: "#d1d5db", background: "#1e1e1e", borderBottom: "1px solid #333", fontSize: 12,
    }}>
      <span>
        指數來源 Yahoo Finance
        {latest ? ` · 最新分 K ${sameDay ? "" : `${latestDate} `}${taipeiTime.format(latest.timestamp)}（台北）` : " · 尚無分 K 資料"}
        {timing && ` · ${timing}`}
      </span>
      {(!latest?.volumeAvailable || (inSession && !sameDay)) && (
        <span style={{ color: "#fbbf24" }}>
          {latest && inSession && !sameDay ? "今日成交量缺資料" : "最新分 K 成交量缺資料"}
        </span>
      )}
    </div>
  );
}
