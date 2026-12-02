import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import duckdb
import httpx

from app import db
from app import main as application
from app.margin_repair import FIELDS, update_margin_counts
from app.margin_repair_once import AUDIT_FILENAME, VERIFIED_ROWS, run_startup_repair


class StartupMarginRepairTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "taiex.duckdb"
        self.audit = Path(directory.name) / AUDIT_FILENAME
        self.other_day = date(2026, 11, 27)
        with duckdb.connect(str(self.database)) as connection:
            connection.execute(db.SCHEMA_SQL)
            connection.executemany(
                f"INSERT INTO daily_margin (date, {', '.join(FIELDS)}, margin_value)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [(day, *before, 1_000_000 + index)
                 for index, (day, (before, _)) in enumerate(VERIFIED_ROWS.items())]
                + [(self.other_day, 1, 2, 3, 4, 5, 6, 7)],
            )

    def rows(self):
        with duckdb.connect(str(self.database), read_only=True) as connection:
            return connection.execute(
                f"SELECT date, {', '.join(FIELDS)}, margin_value FROM daily_margin ORDER BY date"
            ).fetchall()

    async def start_application(self, enabled):
        with (
            patch.object(db, "_conn", None),
            patch.object(application.settings, "duckdb_path", str(self.database)),
            patch.object(application.settings, "margin_repair_20261202_enabled", enabled),
            patch.object(application, "start_scheduler"),
            patch.object(application, "stop_scheduler"),
        ):
            try:
                async with application.lifespan(application.app):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=application.app), base_url="http://test",
                    ) as client:
                        response = await client.get(
                            "/api/margin", params={"start": "2026-11-30", "end": "2026-12-02"},
                        )
                        response.raise_for_status()
                        return response.json()["rows"]
            finally:
                if db._conn is not None:
                    db.get_conn().close()

    async def test_enabled_startup_applies_once_and_preserves_originals(self):
        before = self.rows()
        await self.start_application(False)
        self.assertEqual(self.rows(), before)
        self.assertFalse(self.audit.exists())
        api_rows = await self.start_application(True)
        after = self.rows()
        self.assertEqual(after[0], before[0])
        self.assertEqual([row[-1] for row in after], [row[-1] for row in before])
        manifest = self.audit.read_bytes()
        audit = json.loads(manifest)
        for record, api_row, (day, (original, corrected)) in zip(audit["records"], api_rows, VERIFIED_ROWS.items()):
            self.assertEqual(record["date"], day.isoformat())
            self.assertEqual(record["observed_before"], dict(zip(FIELDS, original)))
            self.assertEqual(tuple(api_row[field] for field in FIELDS), corrected)
        await self.start_application(True)
        self.assertEqual(self.rows(), after)
        self.assertEqual(self.audit.read_bytes(), manifest)

    async def test_conflict_aborts_all_dates_and_leaves_api_available(self):
        with duckdb.connect(str(self.database)) as connection:
            connection.execute("UPDATE daily_margin SET margin_buy = 99 WHERE date = '2026-12-02'")
        before = self.rows()
        with self.assertLogs(application.logger, level="ERROR") as logged:
            await self.start_application(True)
        self.assertIn("Margin repair 2026-12-02 aborted", "\n".join(logged.output))
        self.assertEqual(self.rows(), before)
        self.assertFalse(self.audit.exists())

    async def test_mid_transaction_failure_rolls_back_and_allows_retry(self):
        before = self.rows()

        def fail_after_first(connection, changes):
            update_margin_counts(connection, changes[:1])
            raise RuntimeError("simulated write failure")

        with duckdb.connect(str(self.database)) as connection:
            with patch("app.margin_repair_once.update_margin_counts", side_effect=fail_after_first):
                with self.assertRaisesRegex(RuntimeError, "simulated write failure"):
                    run_startup_repair(connection, self.audit)
        self.assertEqual(self.rows(), before)
        manifest = self.audit.read_bytes()
        with duckdb.connect(str(self.database)) as connection:
            self.assertEqual(run_startup_repair(connection, self.audit), 3)
        self.assertEqual(self.audit.read_bytes(), manifest)

    async def test_conflicting_audit_blocks_writes(self):
        before = self.rows()
        self.audit.write_text('{"operation":"different","records":[]}', encoding="utf-8")
        with duckdb.connect(str(self.database)) as connection:
            with self.assertRaisesRegex(ValueError, "Existing audit record does not match"):
                run_startup_repair(connection, self.audit)
        self.assertEqual(self.rows(), before)
