from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta, timezone
from time import monotonic
from typing import Any

from . import http_util
from .config import TWSE_MARGIN_FIELDS, TWSE_MARGIN_KNOWN_CLOSED_DATES, TWSE_MARGIN_LOOKBACK_MAX_DAYS, settings
from .market_time import market_timezone, now_tw

logger = logging.getLogger(__name__)
_market_closures_by_year: dict[int, frozenset[date]] = {}
_calendar_retry_after: dict[int, float] = {}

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


async def _get_calendar_closures(year: int) -> frozenset[date]:
    if year not in _market_closures_by_year:
        if monotonic() < _calendar_retry_after.get(year, 0):
            return frozenset()
        first_day = f"{year}0101"
        url = f"{settings.twse_report_base}/holidaySchedule/holidaySchedule"
        try:
            calendar = await _get_json(url, {"date": first_day, "response": "json"})
            if (
                not isinstance(calendar, dict)
                or str(calendar.get("stat")).lower() != "ok"
                or calendar.get("date") != first_day
                or not isinstance(calendar.get("data"), list)
            ):
                logger.warning("TWSE market calendar unavailable for %s", year)
                _calendar_retry_after[year] = monotonic() + 300
                return frozenset()
            closures = set()
            for row in calendar["data"]:
                if not isinstance(row, list) or len(row) < 3 or not all(isinstance(value, str) for value in row[:3]):
                    continue
                calendar_day = _parse_date(row[0])
                name, notes = row[1:3]
                if calendar_day is not None and calendar_day.year == year and (
                    "無交易" in name
                    or ("交易日" not in name and any(word in notes for word in ("放假", "補假", "休市")))
                ):
                    closures.add(calendar_day)
            _market_closures_by_year[year] = frozenset(closures)
        except Exception:
            logger.exception("TWSE market calendar upstream failure for %s", year)
            _calendar_retry_after[year] = monotonic() + 300
            return frozenset()
    return _market_closures_by_year[year]


async def recent_margin_trading_dates(today: date, limit: int) -> list[date]:
    """Select previous sessions from the exchange calendar independently of K-line data."""
    closures = {today.year: await _get_calendar_closures(today.year)}
    days = []
    for offset in range(1, TWSE_MARGIN_LOOKBACK_MAX_DAYS + 1):
        if len(days) >= limit:
            break
        candidate = today - timedelta(days=offset)
        if candidate.weekday() >= 5 or candidate in TWSE_MARGIN_KNOWN_CLOSED_DATES:
            continue
        if candidate.year not in closures:
            closures[candidate.year] = await _get_calendar_closures(candidate.year)
        if candidate not in closures[candidate.year]:
            days.append(candidate)
    return days


async def fetch_daily_margin(target_date: date | None = None) -> list[dict[str, Any]]:
    """Read date-verified market totals, including the exchange's own adjustments."""
    day = target_date or now_tw().date()
    if day in TWSE_MARGIN_KNOWN_CLOSED_DATES or day in _market_closures_by_year.get(day.year, ()):
        logger.info("TWSE margin %s: market closed", day)
        return []
    date_key = day.strftime("%Y%m%d")
    url = f"{settings.twse_report_base}/marginTrading/MI_MARGN"
    try:
        report = await _get_json(url, {"date": date_key, "selectType": "ALL", "response": "json"})
    except Exception:
        logger.exception("TWSE margin %s: upstream failure", day)
        return []
    if not isinstance(report, dict):
        logger.warning("TWSE margin %s: invalid upstream response", day)
        return []
    status, reported_date = report.get("stat"), report.get("date")
    if reported_date is not None and reported_date != date_key:
        logger.warning("TWSE margin %s: report date mismatch (%s)", day, reported_date)
        return []
    if status != "OK":
        status_text = str(status)
        if "休市" in status_text or "無交易" in status_text:
            logger.info("TWSE margin %s: market closed", day)
        elif any(word in status_text for word in ("沒有符合條件的資料", "尚未公布", "尚未發布")):
            if day.weekday() >= 5 or day in await _get_calendar_closures(day.year):
                logger.info("TWSE margin %s: market closed", day)
            else:
                logger.info("TWSE margin %s: report not published or unavailable", day)
        else:
            logger.warning("TWSE margin %s: upstream failure (%s)", day, status)
        return []
    if reported_date != date_key:
        logger.warning("TWSE margin %s: report date missing", day)
        return []

    columns = ("項目", "買進", "賣出", "今日餘額")
    tables = report.get("tables")
    for table in tables if isinstance(tables, list) else ():
        if not isinstance(table, dict):
            continue
        fields = table.get("fields") or []
        rows = table.get("data")
        if not isinstance(rows, list) or not isinstance(fields, list) or not all(column in fields for column in columns):
            continue
        kind, buy, sell, balance = (fields.index(column) for column in columns)
        results: dict[str, Any] = {"date": day}
        seen = set()
        for row in rows:
            if not isinstance(row, list):
                continue
            try:
                label = str(row[kind]).strip()
                prefix = {"融資(交易單位)": "margin", "融券(交易單位)": "short"}.get(label)
                if prefix is not None:
                    if prefix in seen:
                        results = {}
                        break
                    seen.add(prefix)
                    amounts = [int(str(row[index]).replace(",", "")) for index in (buy, sell, balance)]
                    if any(amount < 0 for amount in amounts):
                        continue
                    results.update({f"{prefix}_{field}": value for field, value in
                                    zip(("buy", "sell", "balance"), amounts)})
            except (IndexError, TypeError, ValueError):
                continue
        if all(field in results for field in TWSE_MARGIN_FIELDS):
            return [results]
    logger.warning("TWSE margin %s: incomplete six-field report", day)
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
