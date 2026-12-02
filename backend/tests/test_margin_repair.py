import tempfile
import unittest
from datetime import date
from pathlib import Path

import duckdb

from app.db import SCHEMA_SQL
from app.margin_repair import FIELDS, compare, read_baseline, repair_copy, validated_values


FIRST = date(2026, 11, 30)
SECOND = date(2026, 12, 1)
THIRD = date(2026, 12, 2)


class MarginRepairTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.source = Path(self.directory.name) / "backup.duckdb"
        self.destination = Path(self.directory.name) / "repaired.duckdb"
        with duckdb.connect(str(self.source)) as connection:
            connection.execute(SCHEMA_SQL)
            for day, value in ((FIRST, 10), (SECOND, 20)):
                connection.execute(
                    "INSERT INTO daily_margin VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [day, *[value] * 6, value * 1000],
                )
            connection.execute("INSERT INTO daily_kline VALUES (?, 10, 15, 9, 13)", [THIRD])

    def baseline(self, path):
        with duckdb.connect(str(path), read_only=True) as connection:
            return read_baseline(connection, FIRST, THIRD)

    def test_only_explicit_rows_and_columns_change_in_new_copy(self):
        original_bytes = self.source.read_bytes()
        reference = {day: dict.fromkeys(FIELDS, 11) for day in (FIRST, SECOND, THIRD)}
        comparison = compare(self.baseline(self.source), reference)
        self.assertEqual(
            [item["status"] for item in comparison],
            ["different", "different", "missing_local"],
        )
        self.assertEqual(repair_copy(self.source, self.destination, comparison, {FIRST}), 1)
        self.assertEqual(self.source.read_bytes(), original_bytes)
        repaired = self.baseline(self.destination)
        self.assertEqual(repaired[FIRST], dict.fromkeys(FIELDS, 11))
        self.assertEqual(repaired[SECOND], dict.fromkeys(FIELDS, 20))
        self.assertIsNone(repaired[THIRD])
        with duckdb.connect(str(self.destination), read_only=True) as connection:
            self.assertEqual(connection.execute("SELECT margin_value FROM daily_margin ORDER BY date").fetchall(),
                             [(10000,), (20000,)])
            self.assertEqual(connection.execute("SELECT close FROM daily_kline").fetchall(), [(13,)])

    def test_unverified_dates_and_existing_outputs_are_never_overwritten(self):
        reference = {FIRST: dict.fromkeys(FIELDS, 11)}
        comparison = compare(self.baseline(self.source), reference)
        self.assertEqual(comparison[1]["status"], "missing_twse")
        with self.assertRaisesRegex(ValueError, "verified TWSE"):
            repair_copy(self.source, self.destination, comparison, {FIRST, SECOND})
        self.assertFalse(self.destination.exists())
        self.destination.write_bytes(b"existing file")
        with self.assertRaises(FileExistsError):
            repair_copy(self.source, self.destination, comparison, {FIRST})
        self.assertEqual(self.destination.read_bytes(), b"existing file")

    def test_stale_comparison_fails_before_copy(self):
        comparison = compare(self.baseline(self.source), {FIRST: dict.fromkeys(FIELDS, 11)})
        with duckdb.connect(str(self.source)) as connection:
            connection.execute("UPDATE daily_margin SET margin_buy = 99 WHERE date = ?", [FIRST])
        with self.assertRaisesRegex(ValueError, "changed after comparison"):
            repair_copy(self.source, self.destination, comparison, {FIRST})
        self.assertFalse(self.destination.exists())

    def test_reference_requires_six_nonnegative_integers(self):
        self.assertEqual(validated_values(dict.fromkeys(FIELDS, 0)), dict.fromkeys(FIELDS, 0))
        self.assertIsNone(validated_values(dict.fromkeys(FIELDS, True)))
        self.assertIsNone(validated_values({FIELDS[0]: 1}))
