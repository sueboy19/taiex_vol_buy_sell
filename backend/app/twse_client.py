from __future__ import annotations

import logging
from datetime import date, datetime, time, timezone
from typing import Any

from . import http_util
from .config import settings
from .market_time import market_timezone, now_tw

logger = logging.getLogger(__name__)

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; taiex-chart/1.0)",
    "Accept": "application/json",
}


async def _get_json(url: str, params: dict[str, str] | None = None) -> Any:
    return await http_util.throttled_get_json(url, params, headers=_HEADERS)


def _parse_date(val: Any) -> date | None:
    """解析 TWSE 日期字串。

    TWSE OpenAPI 回傳民國年格式（YYYMMDD 或 YYY/MM/DD），
    例如 1150601 / 115/06/01 表示民國115年 = 西元 2026 年。
    同時相容西元年格式（YYYYMMDD / YYYY/MM/DD / YYYY-MM-DD）。
    """
    if not val:
        return None
    s = str(val).strip()
    digits = s.replace("/", "").replace("-", "")
    if len(digits) == 7:
        try:
            return date(int(digits[:3]) + 1911, int(digits[3:5]), int(digits[5:7]))
        except ValueError:
            return None
    if len(digits) == 8:
        try:
            return date(int(digits[:4]), int(digits[4:6]), int(digits[6:8]))
        except ValueError:
            return None
    for fmt in ("%Y/%m/%d", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


async def fetch_daily_kline(target_date: date | None = None) -> list[dict[str, Any]]:
    """發行量加權股價指數歷史資料（日 OHLC）。

    Endpoint: /indicesReport/MI_5MINS_HIST
    """
    url = f"{settings.twse_openapi_base}/indicesReport/MI_5MINS_HIST"
    params = {"date": (target_date or now_tw().date()).strftime("%Y%m%d")}
    try:
        data = await _get_json(url, params)
    except Exception:
        logger.exception("fetch_daily_kline failed")
        return []

    if not isinstance(data, list):
        return []
    rows: list[dict[str, Any]] = []
    for item in data:
        try:
            d = _parse_date(item["Date"])
            if d is None:
                continue
            rows.append(
                {
                    "date": d,
                    "open": float(str(item["OpeningIndex"]).replace(",", "")),
                    "high": float(str(item["HighestIndex"]).replace(",", "")),
                    "low": float(str(item["LowestIndex"]).replace(",", "")),
                    "close": float(str(item["ClosingIndex"]).replace(",", "")),
                }
            )
        except (KeyError, ValueError, TypeError):
            continue
    return rows


async def fetch_daily_volume(target_date: date | None = None) -> list[dict[str, Any]]:
    """集中市場每日市場成交資訊（成交量/值/筆數）。

    Endpoint: /exchangeReport/FMTQIK
    """
    url = f"{settings.twse_openapi_base}/exchangeReport/FMTQIK"
    params = {"date": (target_date or now_tw().date()).strftime("%Y%m%d")}
    try:
        data = await _get_json(url, params)
    except Exception:
        logger.exception("fetch_daily_volume failed")
        return []

    if not isinstance(data, list):
        return []
    rows: list[dict[str, Any]] = []
    for item in data:
        try:
            d = _parse_date(item["Date"])
            if d is None:
                continue
            rows.append(
                {
                    "date": d,
                    "volume": int(str(item.get("TradeVolume", "0")).replace(",", "")),
                    "value": int(str(item.get("TradeValue", "0")).replace(",", "")),
                    "transactions": int(
                        str(item.get("Transaction", "0")).replace(",", "")
                    ),
                }
            )
        except (KeyError, ValueError, TypeError):
            continue
    return rows


async def fetch_daily_margin(target_date: date | None = None) -> list[dict[str, Any]]:
    """Read date-verified market totals, including the exchange's own adjustments."""
    day = target_date or now_tw().date()
    date_key = day.strftime("%Y%m%d")
    url = f"{settings.twse_report_base}/marginTrading/MI_MARGN"
    try:
        report = await _get_json(url, {"date": date_key, "selectType": "ALL", "response": "json"})
    except Exception:
        logger.exception("TWSE margin report failed for %s", day)
        return []
    if not isinstance(report, dict) or report.get("stat") != "OK" or report.get("date") != date_key:
        return []

    columns = ("項目", "買進", "賣出", "今日餘額")
    for table in report.get("tables") or []:
        fields = table.get("fields") or []
        if not all(column in fields for column in columns):
            continue
        kind, buy, sell, balance = (fields.index(column) for column in columns)
        results: dict[str, Any] = {"date": day}
        for row in table.get("data") or []:
            try:
                label = str(row[kind]).strip()
                prefix = {"融資(交易單位)": "margin", "融券(交易單位)": "short"}.get(label)
                if prefix is not None:
                    amounts = [int(str(row[index]).replace(",", "")) for index in (buy, sell, balance)]
                    results.update({f"{prefix}_{field}": value for field, value in
                                    zip(("buy", "sell", "balance"), amounts)})
            except (IndexError, TypeError, ValueError):
                continue
        if len(results) > 1:
            return [results]
    return []


async def fetch_intraday_5min(day: date) -> list[tuple[datetime, int]]:
    """Fetch the dated TWSE report and verify the response date before using it."""
    url = f"{settings.twse_report_base}/afterTrading/MI_5MINS"
    date_key = day.strftime("%Y%m%d")
    try:
        report = await _get_json(url, {"date": date_key, "response": "json"})
    except Exception:
        logger.exception("TWSE intraday volume failed for %s", day)
        return []
    if not isinstance(report, dict) or report.get("stat") != "OK" or report.get("date") != date_key:
        return []

    fields = report.get("fields") or []
    try:
        time_column = fields.index("時間")
        volume_column = fields.index("累積成交數量")
    except ValueError:
        logger.warning("TWSE intraday volume report schema changed")
        return []
    samples = []
    for row in report.get("data") or []:
        try:
            clock = time.fromisoformat(str(row[time_column]))
            units = int(str(row[volume_column]).replace(",", ""))
        except (IndexError, TypeError, ValueError):
            continue
        if units >= 0 and time(9) <= clock <= time(13, 30):
            ts = datetime.combine(day, clock, market_timezone).astimezone(timezone.utc)
            samples.append((ts.replace(tzinfo=None), units))
    return samples
