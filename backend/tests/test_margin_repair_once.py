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
from app.margin_repair_once import (
    AUDIT_FILENAME, VERIFIED_ROWS, RepairCompletionError, run_startup_repair, save_audit,
)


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

    async def start_application(self):
        with (
            patch.object(db, "_conn", None),
            patch.object(application.settings, "duckdb_path", str(self.database)),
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

    async def test_startup_applies_once_and_preserves_originals(self):
        before = self.rows()
        self.assertFalse(self.audit.exists())
        api_rows = await self.start_application()
        after = self.rows()
        self.assertEqual(after[0], before[0])
        self.assertEqual([row[-1] for row in after], [row[-1] for row in before])
        manifest = self.audit.read_bytes()
        audit = json.loads(manifest)
        self.assertEqual(audit["state"], "completed")
        for record, api_row, (day, (original, corrected)) in zip(audit["records"], api_rows, VERIFIED_ROWS.items()):
            self.assertEqual(record["date"], day.isoformat())
            self.assertEqual(record["observed_before"], dict(zip(FIELDS, original)))
            self.assertEqual(tuple(api_row[field] for field in FIELDS), corrected)
        await self.start_application()
        self.assertEqual(self.rows(), after)
        self.assertEqual(self.audit.read_bytes(), manifest)
        with duckdb.connect(str(self.database)) as connection:
            update_margin_counts(connection, [
                (day, dict(zip(FIELDS, original))) for day, (original, _) in VERIFIED_ROWS.items()
            ])
        await self.start_application()
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.audit.read_bytes(), manifest)

    async def test_conflict_aborts_all_dates_and_leaves_api_available(self):
        with duckdb.connect(str(self.database)) as connection:
            connection.execute("UPDATE daily_margin SET margin_buy = 99 WHERE date = '2026-12-02'")
        before = self.rows()
        with self.assertLogs(application.logger, level="ERROR") as logged:
            await self.start_application()
        self.assertIn("Margin repair 2026-12-02 aborted", "\n".join(logged.output))
        self.assertEqual(self.rows(), before)
        self.assertFalse(self.audit.exists())

    async def test_partly_corrected_database_aborts_without_changing_any_date(self):
        day = next(iter(VERIFIED_ROWS))
        with duckdb.connect(str(self.database)) as connection:
            update_margin_counts(connection, [(day, dict(zip(FIELDS, VERIFIED_ROWS[day][1])))])
        before = self.rows()
        with duckdb.connect(str(self.database)) as connection:
            with self.assertRaisesRegex(ValueError, "Original values differ"):
                run_startup_repair(connection, self.audit)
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
        manifest = json.loads(self.audit.read_bytes())
        self.assertEqual(manifest["state"], "prepared")
        with duckdb.connect(str(self.database)) as connection:
            self.assertEqual(run_startup_repair(connection, self.audit), 3)
        completed = json.loads(self.audit.read_bytes())
        self.assertEqual(completed["state"], "completed")
        self.assertEqual(completed["records"], manifest["records"])

    async def test_lost_completion_record_recovers_without_replaying_updates(self):
        def fail_on_completion(path, audit):
            if audit["state"] == "completed":
                raise OSError("simulated completion marker failure")
            save_audit(path, audit)

        with duckdb.connect(str(self.database)) as connection:
            with patch("app.margin_repair_once.save_audit", side_effect=fail_on_completion):
                with self.assertRaises(RepairCompletionError):
                    run_startup_repair(connection, self.audit)
        after_commit = self.rows()
        prepared = json.loads(self.audit.read_bytes())
        self.assertEqual(prepared["state"], "prepared")
        with duckdb.connect(str(self.database)) as connection:
            with patch("app.margin_repair_once.update_margin_counts") as update:
                self.assertEqual(run_startup_repair(connection, self.audit), 0)
                update.assert_not_called()
        self.assertEqual(self.rows(), after_commit)
        completed = json.loads(self.audit.read_bytes())
        self.assertEqual(completed["state"], "completed")
        self.assertEqual(completed["records"], prepared["records"])

    async def test_conflicting_audit_blocks_writes(self):
        before = self.rows()
        self.audit.write_text('{"operation":"different","records":[]}', encoding="utf-8")
        with duckdb.connect(str(self.database)) as connection:
            with self.assertRaisesRegex(ValueError, "Existing audit record does not match"):
                run_startup_repair(connection, self.audit)
        self.assertEqual(self.rows(), before)
