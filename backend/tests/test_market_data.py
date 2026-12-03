import asyncio
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, patch

import duckdb
import httpx

from app import aggregator, db, http_util, scheduler, twse_client, yahoo_client
from app.config import TWSE_MARGIN_FIELDS
from app.main import app
from app.models import to_ms
from app.ws.realtime import ConnectionManager


DAY = date(2026, 12, 2)
OPEN = datetime(2026, 12, 2, 1)
AFTER_CLOSE = datetime(2026, 12, 2, 21, 30)
COUNTS = dict(zip(TWSE_MARGIN_FIELDS, (7, 8, 9, 10, 11, 0)))


def bar(ts, close=101):
    return {"ts": ts, "open": 100, "high": 105, "low": 98, "close": close}


class MarketDatabaseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.connection = duckdb.connect(":memory:")
        self.connection.execute(db.SCHEMA_SQL)
        self.connection_patch = patch.object(db, "_conn", self.connection)
        self.connection_patch.start()

    def tearDown(self):
        self.connection_patch.stop()
        self.connection.close()

    async def test_legacy_rows_are_read_once_without_being_deleted(self):
        self.connection.executemany(
            "INSERT INTO minute_kline VALUES (?, 100, 105, 98, ?, 0)",
            [(OPEN, 101), (OPEN + timedelta(seconds=25), 102), (OPEN + timedelta(seconds=55), 103)],
        )
        earlier = OPEN - timedelta(days=2)
        db.upsert_minute_kline([bar(earlier)])
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            latest = await client.get("/api/kline", params={"period": "minute", "days": 1})
            history = await client.get("/api/kline", params={"period": "minute", "days": 1, "end": "2026-12-01"})
            invalid = await client.get("/api/kline", params={"period": "minute", "days": 21})
        self.assertEqual(latest.status_code, 200)
        self.assertEqual(latest.json()["volume_unit"], "trading_units")
        self.assertEqual([(r["timestamp"], r["close"]) for r in latest.json()["bars"]], [(to_ms(OPEN), 101)])
        self.assertEqual([r["timestamp"] for r in history.json()["bars"]], [to_ms(earlier)])
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM minute_kline").fetchone(), (4,))

    async def test_volume_survives_price_refresh_replay_and_outdated_reports(self):
        samples = [(OPEN, 0), (OPEN + timedelta(seconds=55), 180), (OPEN + timedelta(minutes=1), 240)]
        volumes = aggregator.compute_minute_volumes(samples, OPEN)
        self.assertEqual([row["volume"] for row in volumes], [180, 60])
        db.upsert_minute_volumes(volumes)
        self.assertEqual(db.upsert_minute_volumes(volumes), [])
        self.assertEqual(db.upsert_minute_volumes([
            {"ts": OPEN, "sample_ts": OPEN + timedelta(seconds=50), "volume": 100},
        ]), [])
        db.upsert_minute_kline([bar(OPEN)])
        self.assertEqual(db.upsert_minute_kline([bar(OPEN)]), [])
        db.upsert_minute_kline([bar(OPEN, 104)])
        self.assertEqual([(r["close"], r["volume"]) for r in db.get_minute_kline(day=DAY)], [(104, 180)])
        db.upsert_daily_kline([{"date": DAY, "open": 100, "high": 105, "low": 98, "close": 104}])
        self.assertEqual(db.get_dates_missing_minute_volume(DAY), [DAY])
        closing = OPEN + timedelta(hours=4, minutes=30)
        db.upsert_minute_volumes([{"ts": closing, "sample_ts": closing, "volume": 1}])
        self.assertEqual(db.get_dates_missing_minute_volume(DAY), [])

    async def test_postclose_minute_volume_retries_until_the_final_sample(self):
        closing = OPEN + timedelta(hours=4, minutes=30)
        partial = [(OPEN, 0), (OPEN + timedelta(seconds=55), 25)]
        report = AsyncMock(side_effect=[
            [],
            partial,
            partial + [(closing - timedelta(seconds=5), 100), (closing, 100)],
        ])
        broadcast = AsyncMock()
        with (
            patch.object(scheduler, "now_tw", return_value=AFTER_CLOSE),
            patch.object(twse_client, "fetch_intraday_5min", report),
            patch.object(scheduler.manager, "broadcast", broadcast),
        ):
            for _ in range(2):
                await scheduler.job_postclose_minute_volume()
                self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM minute_volume").fetchone(), (0,))
                broadcast.assert_not_awaited()
            await scheduler.job_postclose_minute_volume()
            await scheduler.job_postclose_minute_volume()
        self.assertIsNone(db.get_latest_daily_date())
        self.assertTrue(db.has_closing_minute_volume(DAY))
        self.assertEqual(db.get_minute_volumes([OPEN, closing]), {OPEN: 25, closing: 0})
        self.assertEqual(report.await_count, 3)
        self.assertTrue(all(call.args == (DAY,) for call in report.await_args_list))
        broadcast.assert_awaited_once()
        self.assertEqual(broadcast.await_args.args[0]["volume"], 0)

    async def test_minute_volume_backfill_checks_today_without_a_daily_bar(self):
        with (
            patch.object(scheduler, "now_tw", return_value=AFTER_CLOSE),
            patch.object(scheduler, "finalize_minute_volume", AsyncMock()) as finalize,
        ):
            await scheduler.backfill_minute_volume()
        self.assertIsNone(db.get_latest_daily_date())
        finalize.assert_awaited_once_with(DAY, publish=True)

    async def test_historical_margin_only_uses_same_day_and_preserves_zero(self):
        old_day = DAY - timedelta(days=1)
        db.upsert_daily_kline([
            {"date": day, "open": 100, "high": 105, "low": 98, "close": 104} for day in (old_day, DAY)
        ])
        db.upsert_daily_margin([{"date": DAY, "margin_balance": 222, "short_balance": 0}])
        db.upsert_daily_margin([{"date": DAY, "margin_balance": 333, "margin_value": 456}], fill_missing=True)
        old, current = db.get_merged_daily()
        self.assertIsNone(old["margin_balance"])
        self.assertEqual(current["margin_balance"], 222)
        self.assertEqual(current["short_balance"], 0)
        self.assertEqual(current["margin_value"], 456)

    async def test_daily_failure_does_not_skip_other_sources(self):
        daily_values = AsyncMock(return_value=[{"date": DAY, "volume": 250}])
        with (
            patch.object(scheduler, "is_trading_day", return_value=True),
            patch.object(scheduler, "now_tw", return_value=OPEN),
            patch.object(scheduler, "_daily_prices", AsyncMock(side_effect=ValueError("invalid source data"))),
            patch.object(scheduler.twse_client, "fetch_daily_volume", daily_values),
            patch.object(scheduler.twse_client, "fetch_daily_margin", AsyncMock(return_value=[])),
            patch.object(scheduler.twse_client, "recent_margin_trading_dates", AsyncMock(return_value=[])),
            patch.object(scheduler, "_daily_future", AsyncMock(return_value=[])),
            patch.object(scheduler, "_daily_pcr", AsyncMock(return_value=[])),
            self.assertLogs(scheduler.logger, level="WARNING"),
        ):
            await scheduler.job_daily_fetch()
        self.assertEqual(self.connection.execute("SELECT volume FROM daily_volume").fetchone(), (250,))

    async def test_backfill_reconciles_margin_even_when_daily_kline_exists(self):
        db.upsert_daily_kline([{"date": DAY, "open": 100, "high": 105, "low": 98, "close": 104}])
        db.upsert_daily_margin([{"date": DAY, "margin_buy": 123, "margin_value": 456}])
        full_daily = AsyncMock()
        backfill_jobs = {
            name: AsyncMock() for name in (
                "backfill_minute_kline", "backfill_daily_kline_yahoo", "backfill_minute_volume",
                "backfill_volume_finmind", "backfill_margin_finmind",
                "backfill_foreign_future_taifex", "backfill_pcr_taifex",
            )
        }
        with (
            patch.object(scheduler, "now_tw", return_value=AFTER_CLOSE),
            patch.object(scheduler, "is_market_open", return_value=False),
            patch.object(scheduler, "is_after_close", return_value=True),
            patch.object(scheduler, "is_trading_day", return_value=True),
            patch.object(scheduler, "job_daily_fetch", full_daily),
            patch.multiple(scheduler, **backfill_jobs),
            patch.object(twse_client, "recent_margin_trading_dates", AsyncMock(return_value=[])),
            patch.object(twse_client, "fetch_daily_margin", AsyncMock(return_value=[{"date": DAY, **COUNTS}])),
        ):
            await scheduler.job_backfill_check()
        full_daily.assert_not_awaited()
        row = db.fetchone_dict("SELECT * FROM daily_margin WHERE date = ?", [DAY])
        self.assertEqual({field: row[field] for field in COUNTS}, COUNTS)
        self.assertEqual(row["margin_value"], 456)

    async def test_late_margin_report_is_retried_and_identical_row_is_not_updated(self):
        daily_report = AsyncMock(side_effect=[[], [{"date": DAY, **COUNTS}], [{"date": DAY, **COUNTS}]])
        with (
            patch.object(twse_client, "recent_margin_trading_dates", AsyncMock(return_value=[])),
            patch.object(twse_client, "fetch_daily_margin", daily_report),
            self.assertLogs(scheduler.logger, level="INFO") as logged,
        ):
            await scheduler.reconcile_recent_twse_margin(DAY)
            self.assertIsNone(db.fetchone_dict("SELECT * FROM daily_margin WHERE date = ?", [DAY]))
            await scheduler.reconcile_recent_twse_margin(DAY)
            await scheduler.reconcile_recent_twse_margin(DAY)
        self.assertEqual(daily_report.await_count, 3)
        self.assertEqual(sum("2026-12-02: updated" in line for line in logged.output), 1)
        self.assertEqual(sum("2026-12-02: unchanged" in line for line in logged.output), 1)

    async def test_pending_historical_dates_are_protected_from_both_margin_sources(self):
        protected = DAY - timedelta(days=1)
        db.upsert_daily_kline([{"date": protected, "open": 100, "high": 105, "low": 98, "close": 104}])
        db.upsert_daily_margin([{"date": protected, "margin_buy": 99}])
        fetch = AsyncMock(return_value=[])
        finmind = AsyncMock()
        with (
            patch.object(scheduler, "_blocked_margin_dates", frozenset({protected})),
            patch.object(twse_client, "recent_margin_trading_dates", AsyncMock(return_value=[protected])),
            patch.object(twse_client, "fetch_daily_margin", fetch),
            patch.object(scheduler.finmind_client, "fetch_market_margin", finmind),
        ):
            await scheduler.reconcile_recent_twse_margin(DAY)
            await scheduler.backfill_margin_finmind()
        fetch.assert_awaited_once_with(DAY)
        finmind.assert_not_awaited()
        row = db.fetchone_dict("SELECT margin_buy, margin_value FROM daily_margin WHERE date = ?", [protected])
        self.assertEqual(row, {"margin_buy": 99, "margin_value": None})


class MarketSourceTests(unittest.IsolatedAsyncioTestCase):
    async def test_margin_report_from_previous_day_is_rejected_and_logged(self):
        response = {"stat": "OK", "date": "20261201", "tables": []}
        with (
            patch.object(twse_client, "_get_json", AsyncMock(return_value=response)),
            self.assertLogs(twse_client.logger, level="WARNING") as logs,
        ):
            self.assertEqual(await twse_client.fetch_daily_margin(DAY), [])
        self.assertIn("report date mismatch (20261201)", "\n".join(logs.output))

    async def test_margin_report_missing_one_side_is_rejected(self):
        response = {"stat": "OK", "date": "20261202", "tables": [{
            "fields": ["項目", "買進", "賣出", "今日餘額"],
            "data": [["融資(交易單位)", "1", "2", "3"]],
        }]}
        with (
            patch.object(twse_client, "_get_json", AsyncMock(side_effect=[
                response, {"stat": "OK", "date": "20261202", "tables": 1},
            ])),
            self.assertLogs(twse_client.logger, level="WARNING") as logs,
        ):
            self.assertEqual(await twse_client.fetch_daily_margin(DAY), [])
            self.assertEqual(await twse_client.fetch_daily_margin(DAY), [])
        self.assertEqual(sum("incomplete six-field report" in line for line in logs.output), 2)

    async def test_margin_distinguishes_closure_unpublished_and_upstream_failure(self):
        generic_no_data = {"stat": "很抱歉，沒有符合條件的資料"}
        holiday = date(2026, 12, 25)
        calendar = {
            "date": "20260101", "stat": "ok",
            "data": [["2026-12-25", "行憲紀念日", "依規定放假1日。"]],
        }
        with (
            patch.object(twse_client, "_market_closures_by_year", {}),
            patch.object(twse_client, "_calendar_retry_after", {}),
            patch.object(twse_client, "_get_json", AsyncMock(side_effect=[
                generic_no_data, calendar, generic_no_data, RuntimeError("TWSE offline"),
            ])) as fetch,
            self.assertLogs(twse_client.logger, level="INFO") as logs,
        ):
            self.assertEqual(await twse_client.fetch_daily_margin(holiday), [])
            self.assertEqual(await twse_client.fetch_daily_margin(DAY), [])
            self.assertEqual(await twse_client.fetch_daily_margin(DAY), [])
            self.assertEqual(await twse_client.fetch_daily_margin(date(2026, 10, 23)), [])
        self.assertEqual(fetch.await_count, 4)
        for message in ("market closed", "report not published or unavailable", "upstream failure"):
            self.assertIn(message, "\n".join(logs.output))

    async def test_recent_margin_dates_are_bounded_and_use_the_exchange_calendar(self):
        before = date(2026, 12, 29)
        holiday = date(2026, 12, 25)
        with patch.object(twse_client, "_get_calendar_closures", AsyncMock(return_value=frozenset({holiday}))):
            days = await twse_client.recent_margin_trading_dates(before, 5)
        self.assertEqual(days, [date(2026, 12, day) for day in (28, 24, 23, 22, 21)])

    async def test_dated_twse_volume_and_missing_minute(self):
        report = {
            "date": "20261202", "stat": "OK", "fields": ["累積成交數量", "時間"],
            "data": [["1,620", "09:00:05"], ["", "09:00:10"], ["2,000", "09:02:00"], ["2,400", "09:03:00"]],
        }
        with patch.object(twse_client, "_get_json", AsyncMock(return_value=report)):
            samples = await twse_client.fetch_intraday_5min(DAY)
            self.assertEqual(await twse_client.fetch_intraday_5min(DAY - timedelta(days=1)), [])
        self.assertEqual(samples[0], (OPEN + timedelta(seconds=5), 1620))
        self.assertEqual([r["volume"] for r in aggregator.compute_minute_volumes(samples, OPEN)], [1620, 400])

    async def test_margin_quantities_are_distinct_from_currency(self):
        report = {
            "date": "20261202", "stat": "OK", "tables": [{
                "fields": ["項目", "買進", "賣出", "今日餘額"],
                "data": [
                    ["融資(交易單位)", "454,722", "529,349", "8,626,386"],
                    ["融券(交易單位)", "15,352", "29,276", "202,320"],
                    ["融資金額(仟元)", "29,393,215", "28,746,638", "434,179,602"],
                ],
            }],
        }
        with patch.object(twse_client, "_get_json", AsyncMock(return_value=report)):
            result = await twse_client.fetch_daily_margin(DAY)
            self.assertEqual(await twse_client.fetch_daily_margin(DAY - timedelta(days=1)), [])
        self.assertEqual(result[0]["margin_balance"], 8626386)
        self.assertEqual(result[0]["short_balance"], 202320)

    async def test_intraminute_yahoo_samples_merge(self):
        payload = {"chart": {"result": [{
            "timestamp": [to_ms(OPEN) // 1000 + i for i in (55, 0, 25, 60)],
            "indicators": {"quote": [{"open": [101, 100, 101, 105], "high": [106, 102, 104, 105],
                                       "low": [99, 98, 100, 104], "close": [105, 101, 104, 104]}]},
        }]}}
        with patch.object(yahoo_client, "_get_json", AsyncMock(return_value=payload)):
            candles = await yahoo_client.fetch_intraday_minute_kline()
        self.assertEqual(candles[0], {"ts": OPEN, "open": 100, "high": 106, "low": 98, "close": 105})
        self.assertEqual(len(candles), 2)

    async def test_upstream_failure_stays_with_its_host_and_omits_credentials(self):
        gate = asyncio.Event()
        blocked = asyncio.Event()

        async def respond(request):
            if request.url.host == "slow.invalid":
                blocked.set()
                await gate.wait()
                return httpx.Response(503)
            return httpx.Response(200, json={"ok": True})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with patch.object(http_util, "_client", client):
                first = asyncio.create_task(http_util.throttled_get_json(
                    "https://slow.invalid/", {"token": "secret-value"}, max_retries=1,
                ))
                await asyncio.wait_for(blocked.wait(), 1)
                try:
                    data = await asyncio.wait_for(http_util.throttled_get_json("https://fast.invalid/"), 1)
                    self.assertEqual(data, {"ok": True})
                finally:
                    gate.set()
                with self.assertRaisesRegex(RuntimeError, "^upstream slow.invalid: HTTP 503$"):
                    await first


class WebSocketTests(unittest.IsolatedAsyncioTestCase):
    async def test_connection_cap_reserves_pending_handshakes(self):
        gate = asyncio.Event()
        first = AsyncMock()
        first.accept.side_effect = gate.wait
        second = AsyncMock()
        manager = ConnectionManager()
        pending = asyncio.create_task(manager.connect(first, 1))
        await asyncio.sleep(0)
        self.assertFalse(await manager.connect(second, 1))
        second.close.assert_awaited_once_with(code=1013)
        gate.set()
        self.assertTrue(await pending)
        await manager.broadcast({"type": "volume", "timestamp": 1, "volume": 10})
        first.send_text.assert_awaited_once()
