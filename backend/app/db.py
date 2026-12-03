from __future__ import annotations

import threading
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

import duckdb

from .config import TWSE_MARGIN_FIELDS, settings
from .market_time import market_timezone

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS daily_kline (
    date DATE PRIMARY KEY,
    open DOUBLE,
    high DOUBLE,
    low DOUBLE,
    close DOUBLE
);

CREATE TABLE IF NOT EXISTS daily_volume (
    date DATE PRIMARY KEY,
    volume BIGINT,
    value BIGINT,
    transactions INT
);

CREATE TABLE IF NOT EXISTS daily_margin (
    date DATE PRIMARY KEY,
    margin_balance BIGINT,
    margin_buy BIGINT,
    margin_sell BIGINT,
    short_balance BIGINT,
    short_buy BIGINT,
    short_sell BIGINT,
    margin_value BIGINT
);

CREATE TABLE IF NOT EXISTS daily_foreign_future (
    date DATE PRIMARY KEY,
    long_oi BIGINT,
    short_oi BIGINT,
    net_oi BIGINT
);

CREATE TABLE IF NOT EXISTS daily_pcr (
    date DATE PRIMARY KEY,
    call_vol BIGINT,
    put_vol BIGINT,
    pcr_vol DOUBLE,
    call_oi BIGINT,
    put_oi BIGINT,
    pcr_oi DOUBLE
);

CREATE TABLE IF NOT EXISTS minute_kline (
    ts TIMESTAMP PRIMARY KEY,
    open DOUBLE,
    high DOUBLE,
    low DOUBLE,
    close DOUBLE,
    volume BIGINT
);

CREATE TABLE IF NOT EXISTS minute_volume (
    ts TIMESTAMP PRIMARY KEY,
    sample_ts TIMESTAMP NOT NULL,
    volume BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS intraday_acc (
    ts TIMESTAMP PRIMARY KEY,
    acc_volume BIGINT,
    acc_value BIGINT
);
"""

_lock = threading.RLock()
_conn: duckdb.DuckDBPyConnection | None = None


def init_db() -> None:
    global _conn
    if _conn is not None:
        return
    _conn = duckdb.connect(settings.duckdb_path)
    _conn.execute(SCHEMA_SQL)
    _conn.execute("ALTER TABLE daily_margin ADD COLUMN IF NOT EXISTS margin_value BIGINT")


def get_conn() -> duckdb.DuckDBPyConnection:
    if _conn is None:
        init_db()
    assert _conn is not None
    return _conn


def execute(sql: str, params: list[Any] | None = None) -> None:
    with _lock:
        get_conn().execute(sql, params or [])


def fetchall(sql: str, params: list[Any] | None = None) -> list[list[Any]]:
    with _lock:
        cur = get_conn().execute(sql, params or [])
        return cur.fetchall()


def fetchall_dict(sql: str, params: list[Any] | None = None) -> list[dict[str, Any]]:
    with _lock:
        cur = get_conn().execute(sql, params or [])
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


def fetchone_dict(sql: str, params: list[Any] | None = None) -> dict[str, Any] | None:
    rows = fetchall_dict(sql, params)
    return rows[0] if rows else None


def upsert_daily_kline(rows: list[dict[str, Any]], *, replace_existing: bool = True) -> int:
    if not rows:
        return 0
    action = "REPLACE" if replace_existing else "IGNORE"
    with _lock:
        conn = get_conn()
        conn.executemany(
            f"""
            INSERT OR {action} INTO daily_kline (date, open, high, low, close)
            VALUES (?, ?, ?, ?, ?)
            """,
            [
                (
                    r["date"],
                    float(r["open"]),
                    float(r["high"]),
                    float(r["low"]),
                    float(r["close"]),
                )
                for r in rows
            ],
        )
    return len(rows)


def upsert_daily_volume(rows: list[dict[str, Any]], *, replace_existing: bool = True) -> int:
    if not rows:
        return 0
    action = "REPLACE" if replace_existing else "IGNORE"
    with _lock:
        conn = get_conn()
        conn.executemany(
            f"""
            INSERT OR {action} INTO daily_volume (date, volume, value, transactions)
            VALUES (?, ?, ?, ?)
            """,
            [
                (
                    r["date"],
                    int(r.get("volume") or 0),
                    int(r.get("value") or 0),
                    int(r.get("transactions") or 0),
                )
                for r in rows
            ],
        )
    return len(rows)


def upsert_daily_margin(rows: list[dict[str, Any]], *, fill_missing: bool = False) -> int:
    if not rows:
        return 0
    columns = ("margin_balance", "margin_buy", "margin_sell", "short_balance",
               "short_buy", "short_sell", "margin_value")
    sources = ("daily_margin", "excluded") if fill_missing else ("excluded", "daily_margin")
    assignments = ", ".join(
        f"{col} = COALESCE({sources[0]}.{col}, {sources[1]}.{col})" for col in columns
    )
    with _lock:
        get_conn().executemany(
            f"""
            INSERT INTO daily_margin (date, {", ".join(columns)})
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(date) DO UPDATE SET {assignments}
            """,
            [(row["date"], *(row.get(column) for column in columns)) for row in rows],
        )
    return len(rows)


def reconcile_twse_margin(row: dict[str, Any]) -> bool:
    columns = ", ".join(TWSE_MARGIN_FIELDS)
    assignments = ", ".join(f"{field} = excluded.{field}" for field in TWSE_MARGIN_FIELDS)
    differences = " OR ".join(
        f"daily_margin.{field} IS DISTINCT FROM excluded.{field}" for field in TWSE_MARGIN_FIELDS
    )
    with _lock:
        changed = get_conn().execute(
            f"""
            INSERT INTO daily_margin (date, {columns}) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(date) DO UPDATE SET {assignments}
            WHERE {differences}
            RETURNING date
            """,
            [row["date"], *(row[field] for field in TWSE_MARGIN_FIELDS)],
        ).fetchone()
    return changed is not None


def upsert_daily_foreign_future(rows: list[dict[str, Any]]) -> int:
    if not rows:
        return 0
    with _lock:
        conn = get_conn()
        conn.executemany(
            """
            INSERT OR REPLACE INTO daily_foreign_future (date, long_oi, short_oi, net_oi)
            VALUES (?, ?, ?, ?)
            """,
            [
                (
                    r["date"],
                    int(r.get("long_oi") or 0),
                    int(r.get("short_oi") or 0),
                    int(r.get("net_oi") or 0),
                )
                for r in rows
            ],
        )
    return len(rows)


def upsert_daily_pcr(rows: list[dict[str, Any]]) -> int:
    if not rows:
        return 0
    with _lock:
        conn = get_conn()
        conn.executemany(
            """
            INSERT INTO daily_pcr (date, call_vol, put_vol, pcr_vol, call_oi, put_oi, pcr_oi)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(date) DO UPDATE SET
                call_vol = COALESCE(excluded.call_vol, daily_pcr.call_vol),
                put_vol  = COALESCE(excluded.put_vol, daily_pcr.put_vol),
                pcr_vol  = COALESCE(excluded.pcr_vol, daily_pcr.pcr_vol),
                call_oi  = COALESCE(excluded.call_oi, daily_pcr.call_oi),
                put_oi   = COALESCE(excluded.put_oi, daily_pcr.put_oi),
                pcr_oi   = COALESCE(excluded.pcr_oi, daily_pcr.pcr_oi)
            """,
            [
                (
                    r["date"],
                    int(r.get("call_vol") or 0) or None,
                    int(r.get("put_vol") or 0) or None,
                    float(r["pcr_vol"]) if r.get("pcr_vol") is not None else None,
                    int(r.get("call_oi") or 0) or None,
                    int(r.get("put_oi") or 0) or None,
                    float(r["pcr_oi"]) if r.get("pcr_oi") is not None else None,
                )
                for r in rows
            ],
        )
    return len(rows)


def upsert_minute_kline(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Write changed OHLC in one statement. TWSE volume has its own write path."""
    if not rows:
        return []
    return fetchall_dict(
        """
        INSERT INTO minute_kline (ts, open, high, low, close, volume)
        SELECT unnest(?::TIMESTAMP[]), unnest(?::DOUBLE[]), unnest(?::DOUBLE[]),
               unnest(?::DOUBLE[]), unnest(?::DOUBLE[]), 0
        ON CONFLICT (ts) DO UPDATE SET
            open = excluded.open, high = excluded.high, low = excluded.low, close = excluded.close
        WHERE minute_kline.open IS DISTINCT FROM excluded.open
           OR minute_kline.high IS DISTINCT FROM excluded.high
           OR minute_kline.low IS DISTINCT FROM excluded.low
           OR minute_kline.close IS DISTINCT FROM excluded.close
        RETURNING ts, open, high, low, close
        """,
        [[r[key] for r in rows] for key in ("ts", "open", "high", "low", "close")],
    )


def upsert_minute_volumes(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not rows:
        return []
    return fetchall_dict(
        """
        INSERT INTO minute_volume (ts, sample_ts, volume)
        SELECT unnest(?::TIMESTAMP[]), unnest(?::TIMESTAMP[]), unnest(?::BIGINT[])
        ON CONFLICT (ts) DO UPDATE SET sample_ts = excluded.sample_ts, volume = excluded.volume
        WHERE excluded.sample_ts >= minute_volume.sample_ts
          AND (excluded.sample_ts <> minute_volume.sample_ts OR excluded.volume <> minute_volume.volume)
        RETURNING ts, volume
        """,
        [[r[key] for r in rows] for key in ("ts", "sample_ts", "volume")],
    )


def market_day_start(day: date) -> datetime:
    if day == date.min:
        return datetime.min
    return datetime.combine(day, time.min, market_timezone).astimezone(timezone.utc).replace(tzinfo=None)


def get_merged_daily(start: date | None = None, end: date | None = None) -> list[dict[str, Any]]:
    sql = """
        SELECT k.date, k.open, k.high, k.low, k.close,
               v.volume, v.value, v.transactions,
               m.margin_balance,
               m.margin_buy,
               m.margin_sell,
               m.short_balance,
               m.short_buy,
               m.short_sell,
               m.margin_value,
               f.long_oi, f.short_oi, f.net_oi,
               p.call_vol, p.put_vol, p.pcr_vol, p.call_oi, p.put_oi, p.pcr_oi
        FROM daily_kline k
        LEFT JOIN daily_volume v ON k.date = v.date
        LEFT JOIN daily_margin m ON k.date = m.date
        LEFT JOIN daily_foreign_future f ON k.date = f.date
        LEFT JOIN daily_pcr p ON k.date = p.date
    """
    params: list[Any] = []
    clauses: list[str] = []
    if start is not None:
        clauses.append("k.date >= ?")
        params.append(start)
    if end is not None:
        clauses.append("k.date <= ?")
        params.append(end)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY k.date"
    return fetchall_dict(sql, params)


def get_minute_kline(
    day: date | None = None, start: date | None = None, end: date | None = None,
    days: int | None = None,
) -> list[dict[str, Any]]:
    if day is not None:
        start = end = day
    clauses: list[str] = []
    params: list[Any] = []
    if start is not None:
        clauses.append("ts >= ?")
        params.append(market_day_start(start))
    if end is not None and end < date.max:
        clauses.append("ts < ?")
        params.append(market_day_start(end + timedelta(days=1)))
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    latest_days = ""
    # Regular Taiwan trading hours and the stored UTC session share their date.
    if days is not None:
        latest_days = """
        , recent_days AS (
            SELECT DISTINCT CAST(ts AS DATE) AS day
            FROM matching ORDER BY day DESC LIMIT ?
        )
        """
        params.append(days)
    day_filter = (
        "WHERE CAST(ts AS DATE) IN (SELECT day FROM recent_days)"
        if days is not None else ""
    )
    # Keep legacy rows on disk. An exact minute takes precedence over older snapshots.
    return fetchall_dict(
        f"""
        WITH matching AS (
            SELECT ts, open, high, low, close, volume FROM minute_kline{where}
        )
        {latest_days}
        , bars AS (
            SELECT date_trunc('minute', ts) AS minute_ts, open, high, low, close, volume
            FROM matching
            {day_filter}
            QUALIFY row_number() OVER (
                PARTITION BY date_trunc('minute', ts)
                ORDER BY (ts = date_trunc('minute', ts)) DESC, ts DESC
            ) = 1
        )
        SELECT b.minute_ts AS ts, b.open, b.high, b.low, b.close,
               COALESCE(v.volume, b.volume, 0) AS volume,
               (v.ts IS NOT NULL OR COALESCE(b.volume, 0) > 0) AS volume_available
        FROM bars b LEFT JOIN minute_volume v ON b.minute_ts = v.ts
        ORDER BY b.minute_ts
        """,
        params,
    )


def has_closing_minute_volume(day: date) -> bool:
    close = market_day_start(day) + timedelta(hours=13, minutes=30)
    return fetchone_dict("SELECT ts FROM minute_volume WHERE ts = ? AND sample_ts = ?", [close, close]) is not None


def get_dates_missing_minute_volume(end: date) -> list[date]:
    rows = fetchall_dict(
        """
        SELECT k.date FROM daily_kline k
        WHERE k.date BETWEEN ? AND ?
          AND NOT EXISTS (
              SELECT 1 FROM minute_volume v
              WHERE v.ts = timezone('UTC', timezone(?, CAST(k.date AS TIMESTAMP) + INTERVAL '13 hours 30 minutes'))
                AND v.sample_ts = v.ts
          )
        ORDER BY k.date DESC LIMIT 5
        """,
        [end - timedelta(days=14), end, market_timezone.key],
    )
    return [row["date"] for row in rows]


def get_minute_volumes(timestamps: list[datetime]) -> dict[datetime, int]:
    rows = fetchall_dict(
        "SELECT ts, volume FROM minute_volume WHERE ts IN (SELECT unnest(?::TIMESTAMP[]))",
        [timestamps],
    )
    return {row["ts"]: row["volume"] for row in rows}


def get_data_freshness() -> dict[str, Any]:
    return fetchone_dict("""
        SELECT (SELECT MAX(ts) FROM minute_kline) AS minute_kline,
               (SELECT MAX(sample_ts) FROM minute_volume) AS minute_volume,
               (SELECT MAX(date) FROM daily_kline) AS daily_kline,
               (SELECT MAX(date) FROM daily_volume) AS daily_volume,
               (SELECT MAX(date) FROM daily_margin WHERE margin_balance IS NOT NULL) AS daily_margin,
               (SELECT MAX(date) FROM daily_margin WHERE margin_value IS NOT NULL) AS margin_value,
               (SELECT MAX(date) FROM daily_foreign_future) AS foreign_futures,
               (SELECT MAX(date) FROM daily_pcr) AS put_call_ratio
    """) or {}


def get_latest_daily_date() -> date | None:
    rows = fetchall("SELECT MAX(date) FROM daily_kline")
    return rows[0][0] if rows and rows[0][0] else None


def get_earliest_daily_date() -> date | None:
    rows = fetchall("SELECT MIN(date) FROM daily_kline")
    return rows[0][0] if rows and rows[0][0] else None


def get_missing_margin_dates(limit: int = 500) -> list[date]:
    """回傳 daily_kline 中缺融資融券資料的日期（最近的優先）。

    缺定義：完全沒有 daily_margin 列，或該列缺 margin_value（融資市值）。
    margin_value 僅 FinMind 提供（TWSE MI_MARGN 無此欄位），若只檢查列存在，
    每日 TWSE 寫入後守衛永遠跳過，市值會凍結在最後一次 FinMind 回填日。
    """
    rows = fetchall_dict(
        """
        SELECT k.date
        FROM daily_kline k
        LEFT JOIN daily_margin m ON k.date = m.date
        WHERE m.date IS NULL OR m.margin_value IS NULL
        ORDER BY k.date DESC
        LIMIT ?
        """,
        [limit],
    )
    return [r["date"] for r in rows]


def get_missing_pcr_dates(limit: int = 5000) -> list[date]:
    """回傳 daily_kline 中尚未有買賣權比資料的日期（最近的優先）。"""
    rows = fetchall_dict(
        """
        SELECT k.date
        FROM daily_kline k
        LEFT JOIN daily_pcr p ON k.date = p.date
        WHERE p.date IS NULL
        ORDER BY k.date DESC
        LIMIT ?
        """,
        [limit],
    )
    return [r["date"] for r in rows]


def get_missing_volume_dates(limit: int = 5000) -> list[date]:
    """回傳 daily_kline 中尚未有成交量資料的日期（最近的優先）。"""
    rows = fetchall_dict(
        """
        SELECT k.date
        FROM daily_kline k
        LEFT JOIN daily_volume v ON k.date = v.date
        WHERE v.date IS NULL
        ORDER BY k.date DESC
        LIMIT ?
        """,
        [limit],
    )
    return [r["date"] for r in rows]


def get_latest_minute_ts() -> datetime | None:
    rows = fetchall("SELECT MAX(ts) FROM minute_kline")
    return rows[0][0] if rows and rows[0][0] else None
