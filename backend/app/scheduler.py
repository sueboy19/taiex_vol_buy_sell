from __future__ import annotations

import asyncio
import logging
from datetime import date, time, timedelta
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from . import aggregator, db, finmind_client, taifex_client, twse_client, yahoo_client
from .config import (
    TWSE_MARGIN_FIELDS,
    TWSE_MARGIN_KNOWN_CLOSED_DATES,
    TWSE_MARGIN_LOOKBACK_TRADING_DAYS,
    settings,
)
from .market_time import is_after_close, is_market_open, is_trading_day, now_tw
from .models import to_ms
from .ws.realtime import manager

logger = logging.getLogger(__name__)
_scheduler: AsyncIOScheduler | None = None
_tz = ZoneInfo(settings.tz_name)
_margin_reconcile_lock = asyncio.Lock()
_closing_volume_lock = asyncio.Lock()
_blocked_margin_dates: frozenset[date] = frozenset()

INTRADAY_JOBS = ("intraday_index", "intraday_volume")
CLOSING_VOLUME_RETRY_TIMES = (time(13, 35), time(13, 45), time(14))


def _parse_times(spec: str) -> list[time]:
    """解析 'HH:MM,HH:MM' 字串為 time 清單，忽略空白與無效項。"""
    out: list[time] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            h, m = part.split(":")
            out.append(time(int(h), int(m)))
        except ValueError:
            logger.warning("invalid daily_fetch_retry_times entry: %r", part)
    return out


async def job_intraday_index() -> None:
    today = now_tw().date()
    bars = await yahoo_client.fetch_intraday_minute_kline()
    start = db.market_day_start(today)
    bars = [bar for bar in bars if start <= bar["ts"] < start + timedelta(days=1)]
    changed = await asyncio.to_thread(db.upsert_minute_kline, bars)
    if not changed:
        return
    volumes = await asyncio.to_thread(db.get_minute_volumes, [bar["ts"] for bar in changed])
    updates = [
        {"timestamp": to_ms(bar["ts"]), "open": bar["open"], "high": bar["high"],
         "low": bar["low"], "close": bar["close"],
         **({"volume": volumes[bar["ts"]]} if bar["ts"] in volumes else {})}
        for bar in sorted(changed, key=lambda row: row["ts"])
    ]
    latest = updates[-1]
    await manager.broadcast({"type": "minute", **latest, "updates": updates})


async def store_intraday_volume(day: date, *, publish: bool = False, require_close: bool = False) -> None:
    samples = await twse_client.fetch_intraday_5min(day)
    session_start = db.market_day_start(day) + timedelta(hours=9)
    rows = aggregator.compute_minute_volumes(samples, session_start)
    if require_close:
        close = session_start + timedelta(hours=4, minutes=30)
        if not rows or rows[-1]["sample_ts"] != close:
            logger.info("TWSE closing minute volume %s pending: waiting for the 13:30 sample", day)
            return
    changed = await asyncio.to_thread(db.upsert_minute_volumes, rows)
    if require_close:
        logger.info("TWSE closing minute volume %s: %d rows changed", day, len(changed))
    if publish and changed:
        updates = [
            {"timestamp": to_ms(row["ts"]), "volume": row["volume"]}
            for row in sorted(changed, key=lambda row: row["ts"])
        ]
        await manager.broadcast({"type": "volume", **updates[-1], "updates": updates})


async def job_intraday_volume() -> None:
    await store_intraday_volume(now_tw().date(), publish=True)


async def finalize_minute_volume(day: date, *, publish: bool = False) -> None:
    async with _closing_volume_lock:
        if not await asyncio.to_thread(db.has_closing_minute_volume, day):
            await store_intraday_volume(day, publish=publish, require_close=True)


async def job_postclose_minute_volume() -> None:
    now = now_tw()
    if is_after_close(now) and is_trading_day(now):
        await finalize_minute_volume(now.date(), publish=True)


async def _daily_prices(today: date) -> list:
    official = await twse_client.fetch_daily_kline(today)
    if any(bar["date"] == today for bar in official):
        return official
    current = await asyncio.to_thread(db.get_latest_daily_date)
    if current is not None and current >= today:
        return official
    yahoo = await yahoo_client.fetch_daily_kline_yahoo("5d")
    return official + [bar for bar in yahoo if bar["date"] == today]


async def _daily_future(today: date) -> list:
    item = await taifex_client.fetch_foreign_future_oi(today)
    return [item] if item else []


async def _daily_pcr(today: date) -> list:
    return await taifex_client.fetch_put_call_ratio(today - timedelta(days=6), today)


async def _store_daily_source(name, fetch, write, today: date) -> None:
    try:
        rows = await fetch(today)
        if not rows:
            logger.warning("%s returned no data for %s", name, today)
            return
        await asyncio.to_thread(write, rows)
        latest = max(row["date"] for row in rows)
        logger.info("%s: %d rows, latest date %s (requested %s)", name, len(rows), latest, today)
    except Exception:
        logger.exception("%s failed for %s", name, today)


async def reconcile_recent_twse_margin(today: date) -> None:
    if _margin_reconcile_lock.locked():
        logger.info("TWSE margin reconciliation already running")
        return
    async with _margin_reconcile_lock:
        recent = await twse_client.recent_margin_trading_dates(today, TWSE_MARGIN_LOOKBACK_TRADING_DAYS)
        for day in (today, *recent):
            if day in _blocked_margin_dates:
                logger.info("TWSE margin %s skipped: historical repair not completed", day)
                continue
            rows = await twse_client.fetch_daily_margin(day)
            if not rows:
                continue
            if len(rows) != 1 or rows[0].get("date") != day or any(
                type(rows[0].get(field)) is not int or rows[0][field] < 0 for field in TWSE_MARGIN_FIELDS
            ):
                logger.warning("TWSE margin %s skipped: unexpected date or incomplete row", day)
                continue
            updated = await asyncio.to_thread(db.reconcile_twse_margin, rows[0])
            logger.info("TWSE margin %s: %s", day, "updated" if updated else "unchanged")


async def job_daily_fetch() -> None:
    """Run independent data sources even if one of them fails."""
    if not is_trading_day():
        return
    today = now_tw().date()
    sources = (
        ("daily K-line", _daily_prices, db.upsert_daily_kline),
        ("daily volume", twse_client.fetch_daily_volume, db.upsert_daily_volume),
        ("foreign futures", _daily_future, db.upsert_daily_foreign_future),
        ("put/call ratio", _daily_pcr, db.upsert_daily_pcr),
    )
    jobs = [_store_daily_source(name, fetch, write, today) for name, fetch, write in sources]
    jobs.append(_run_backfill(reconcile_recent_twse_margin, today))
    await asyncio.gather(*jobs)


async def _run_backfill(job, *args, **kwargs) -> None:
    try:
        await job(*args, **kwargs)
    except Exception:
        logger.exception("%s failed", job.__name__)


async def backfill_foreign_future_taifex() -> None:
    """以期交所回填外資台指期貨未平倉口數歷史（每日一次請求，節流）。

    守衛：若與日線相比無缺漏，直接跳過。
    """
    rows = await asyncio.to_thread(
        db.fetchall_dict,
        """
        SELECT k.date
        FROM daily_kline k
        LEFT JOIN daily_foreign_future f ON k.date = f.date
        WHERE f.date IS NULL
        ORDER BY k.date DESC
        LIMIT ?
        """,
        [settings.taifex_backfill_days],
    )
    if not rows:
        logger.info("foreign future history already complete, skip TAIFEX")
        return
    total = 0
    for r in rows:
        d = r["date"]
        ff = await taifex_client.fetch_foreign_future_oi(d)
        if ff:
            await asyncio.to_thread(db.upsert_daily_foreign_future, [ff])
            total += 1
    logger.info("TAIFEX foreign future backfilled: %d rows", total)


async def backfill_pcr_taifex() -> None:
    """以期交所 CSV 回填臺指選擇權 Put/Call 比歷史。

    守衛：若與日線相比無缺漏，直接跳過；區間超過 30 日時自動分段（期交所限制）。
    """
    missing = await asyncio.to_thread(db.get_missing_pcr_dates, limit=settings.pcr_backfill_days)
    if not missing:
        logger.info("pcr history already complete, skip TAIFEX")
        return
    missing_set = set(missing)
    start_all, end_all = min(missing), max(missing)

    chunk_days = 30  # 期交所限制：查詢區間不可超過 30 日
    total = 0
    cur = start_all
    while cur <= end_all:
        seg_end = min(cur + timedelta(days=chunk_days - 1), end_all)
        has_gap = any(
            cur + timedelta(days=i) in missing_set
            for i in range((seg_end - cur).days + 1)
        )
        if has_gap:
            rows = await taifex_client.fetch_put_call_ratio(cur, seg_end)
            if rows:
                await asyncio.to_thread(db.upsert_daily_pcr, rows)
                total += len(rows)
        cur = seg_end + timedelta(days=1)
    logger.info(
        "TAIFEX pcr backfilled: %d rows (%s ~ %s)", total, start_all, end_all
    )


def _add_intraday_jobs() -> None:
    """動態加入盤中 interval jobs。"""
    assert _scheduler is not None
    if _scheduler.get_job("intraday_index") is None:
        _scheduler.add_job(
            job_intraday_index,
            "interval",
            seconds=settings.intraday_index_interval_sec,
            id="intraday_index",
            max_instances=1,
            replace_existing=True,
        )
    if _scheduler.get_job("intraday_volume") is None:
        _scheduler.add_job(
            job_intraday_volume,
            "interval",
            seconds=settings.intraday_volume_interval_sec,
            id="intraday_volume",
            max_instances=1,
            replace_existing=True,
        )
    logger.info("Intraday jobs started (market session open)")


def _remove_intraday_jobs() -> None:
    """動態移除盤中 interval jobs。"""
    assert _scheduler is not None
    for job_id in INTRADAY_JOBS:
        if _scheduler.get_job(job_id) is not None:
            _scheduler.remove_job(job_id)
    logger.info("Intraday jobs stopped (market session closed)")


def job_market_open() -> None:
    """開盤（09:00）：加入盤中 jobs。"""
    if is_trading_day():
        _add_intraday_jobs()


def job_market_close() -> None:
    """收盤（13:30）：移除盤中 jobs。"""
    _remove_intraday_jobs()


_backfill_lock = asyncio.Lock()


async def job_backfill_check() -> None:
    """Keep one backfill active and isolate failures between data sources."""
    if is_market_open():
        _add_intraday_jobs()
    if _backfill_lock.locked():
        return
    async with _backfill_lock:
        if is_after_close() and is_trading_day():
            today = now_tw().date()
            last = await asyncio.to_thread(db.get_latest_daily_date)
            if last is None or last < today:
                await _run_backfill(job_daily_fetch)
            else:
                await _run_backfill(reconcile_recent_twse_margin, today)
        await _run_backfill(backfill_minute_kline)
        await _run_backfill(backfill_daily_kline_yahoo)
        await _run_backfill(backfill_minute_volume)
        await _run_backfill(backfill_volume_finmind)
        await _run_backfill(backfill_margin_finmind)
        await _run_backfill(backfill_foreign_future_taifex)
        await _run_backfill(backfill_pcr_taifex)


async def backfill_minute_kline() -> None:
    bars = await yahoo_client.fetch_intraday_minute_kline("5d")
    if bars:
        changed = await asyncio.to_thread(db.upsert_minute_kline, bars)
        logger.info("minute K-line backfill: %d changed of %d", len(changed), len(bars))


async def backfill_minute_volume() -> None:
    now = now_tw()
    if is_after_close(now) and is_trading_day(now):
        await _run_backfill(finalize_minute_volume, now.date(), publish=True)
    days = await asyncio.to_thread(db.get_dates_missing_minute_volume, now.date() - timedelta(days=1))
    for day in days:
        await _run_backfill(finalize_minute_volume, day)


async def backfill_daily_kline_yahoo() -> None:
    """以 Yahoo 回填日線歷史（一次抓 5 年）。

    守衛：若 daily_kline 最早日期已早於一年前，代表歷史足夠，直接跳過。
    """
    earliest = await asyncio.to_thread(db.get_earliest_daily_date)
    threshold = now_tw().date() - timedelta(days=365)
    if earliest is not None and earliest <= threshold:
        logger.info("daily kline history sufficient (earliest=%s), skip Yahoo", earliest)
        return
    bars = await yahoo_client.fetch_daily_kline_yahoo("5y")
    if bars:
        await asyncio.to_thread(db.upsert_daily_kline, bars, replace_existing=False)
        logger.info("Yahoo daily kline backfilled: %d rows (earliest now %s)", len(bars), bars[0]["date"])


async def backfill_volume_finmind() -> None:
    """以 FinMind（TAIEX）回填大盤成交量歷史。

    守衛：若 daily_kline 的日期皆已有成交量，直接跳過（不呼叫 FinMind）。
    TAIEX 為單列/日，無 500 列截斷問題，可一次抓整段。
    """
    missing = await asyncio.to_thread(db.get_missing_volume_dates)
    if not missing:
        logger.info("volume history already complete, skip FinMind")
        return
    start, end = min(missing), max(missing)
    rows = await finmind_client.fetch_market_volume(start, end)
    if rows:
        missing_set = set(missing)
        missing_rows = [row for row in rows if row["date"] in missing_set]
        await asyncio.to_thread(db.upsert_daily_volume, missing_rows, replace_existing=False)
        logger.info(
            "FinMind volume backfill candidates: %d rows (%s ~ %s)", len(missing_rows), start, end
        )
    else:
        logger.warning("FinMind volume backfill returned no rows for %s ~ %s", start, end)


async def backfill_margin_finmind() -> None:
    """以 FinMind 回填全市場融資融券歷史（分段避開單次 500 列上限）。

    守衛：若 daily_kline 的日期皆已有融資融券，直接跳過（不呼叫 FinMind）。
    只抓「含有缺失日期」的區段，已完整的區段不重複請求。
    """
    missing = await asyncio.to_thread(db.get_missing_margin_dates, limit=10000)
    protected = _blocked_margin_dates | TWSE_MARGIN_KNOWN_CLOSED_DATES
    missing = [day for day in missing if day not in protected]
    if not missing:
        logger.info("margin history already complete, skip FinMind")
        return
    missing_set = set(missing)
    start_all, end_all = min(missing), max(missing)

    chunk_days = 150  # 每段約 150 日 × 3 名稱 ≈ 450 列 < FinMind 500 列上限
    total = 0
    cur = start_all
    while cur <= end_all:
        seg_end = min(cur + timedelta(days=chunk_days - 1), end_all)
        # 此區段含有缺失日期才抓
        has_gap = any(
            cur + timedelta(days=i) in missing_set
            for i in range((seg_end - cur).days + 1)
        )
        if has_gap:
            rows = await finmind_client.fetch_market_margin(cur, seg_end)
            missing_rows = [row for row in rows if row["date"] in missing_set]
            if missing_rows:
                await asyncio.to_thread(db.upsert_daily_margin, missing_rows, fill_missing=True)
                total += len(missing_rows)
        cur = seg_end + timedelta(days=1)
    logger.info(
        "FinMind margin backfill done: %d rows (%s ~ %s)", total, start_all, end_all
    )


def start_scheduler(*, blocked_margin_dates: frozenset[date] = frozenset()) -> None:
    global _scheduler, _blocked_margin_dates
    if _scheduler is not None:
        return
    _blocked_margin_dates = blocked_margin_dates
    _scheduler = AsyncIOScheduler(timezone=_tz)

    # 開盤加入 jobs
    _scheduler.add_job(
        job_market_open,
        "cron",
        hour=9,
        minute=0,
        second=0,
        day_of_week="mon-fri",
        id="market_open",
    )
    # 收盤移除 jobs
    _scheduler.add_job(
        job_market_close,
        "cron",
        hour=13,
        minute=30,
        second=0,
        day_of_week="mon-fri",
        id="market_close",
    )
    # 收盤後抓日資料
    _scheduler.add_job(
        job_daily_fetch,
        "cron",
        hour=settings.daily_fetch_hour,
        minute=settings.daily_fetch_minute,
        day_of_week="mon-fri",
        id="daily_fetch",
    )
    # 晚間重試：TWSE 日線/成交量盤後才陸續公布，13:35 常抓不到當日。
    # job_daily_fetch 為 INSERT OR REPLACE（冪等），多次執行安全。
    for i, hhmm in enumerate(_parse_times(settings.daily_fetch_retry_times)):
        _scheduler.add_job(
            job_daily_fetch,
            "cron",
            hour=hhmm.hour,
            minute=hhmm.minute,
            day_of_week="mon-fri",
            id=f"daily_fetch_retry_{i}",
        )
    for hhmm in CLOSING_VOLUME_RETRY_TIMES:
        _scheduler.add_job(
            job_postclose_minute_volume,
            "cron",
            hour=hhmm.hour,
            minute=hhmm.minute,
            day_of_week="mon-fri",
            id=f"postclose_minute_volume_{hhmm:%H%M}",
        )
    # 啟動時檢查當前狀態
    _scheduler.add_job(
        job_backfill_check,
        "date",
        run_date=now_tw(),
        id="backfill_init",
    )
    # 每日收盤後再跑一次缺口回填（FinMind 融資市值/成交量等只有這裡會補；
    # 僅靠啟動時跑一次，容器長期不重啟會造成市值凍結、單日漏抓永不補）
    _scheduler.add_job(
        job_backfill_check,
        "cron",
        hour=21,
        minute=30,
        day_of_week="mon-fri",
        id="backfill_daily",
    )

    _scheduler.start()
    logger.info("Scheduler started")


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
        logger.info("Scheduler stopped")
