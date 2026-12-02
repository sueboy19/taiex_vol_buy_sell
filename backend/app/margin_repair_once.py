"""Startup-only repair for the three verified margin and short-sale records."""

from __future__ import annotations

import json
import os
from datetime import date, datetime, timezone
from pathlib import Path

from .margin_repair import FIELDS, read_baseline, update_margin_counts

AUDIT_FILENAME = "margin-repair-2026-12-02.json"

# Field order is defined by FIELDS in margin_repair.
VERIFIED_ROWS = {
    date(2026, 11, 30): (
        (246029, 335093, 8724920, 11214, 23760, 184790),
        (464785, 456573, 8711811, 25992, 30915, 188175),
    ),
    date(2026, 12, 1): (
        (464785, 456573, 8711811, 25992, 30915, 188175),
        (482103, 480771, 8706209, 20889, 24374, 190624),
    ),
    date(2026, 12, 2): (
        (482103, 480771, 8706209, 20889, 24374, 190624),
        (454722, 529349, 8626386, 15352, 29276, 202320),
    ),
}


def save_originals(path: Path, records: list[dict]) -> None:
    audit = {
        "operation": "margin-repair-2026-12-02",
        "prepared_at_utc": datetime.now(timezone.utc).isoformat(),
        "records": records,
    }
    try:
        with path.open("x", encoding="utf-8") as output:
            json.dump(audit, output, ensure_ascii=False, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
    except FileExistsError:
        with path.open("r+", encoding="utf-8") as existing:
            previous = json.load(existing)
            if (
                not isinstance(previous, dict)
                or previous.get("operation") != audit["operation"]
                or previous.get("records") != records
            ):
                raise ValueError(f"Existing audit record does not match this repair: {path}")
            os.fsync(existing.fileno())

    # On Linux, the new directory entry must also be durable before committing the repair.
    if os.name == "posix":
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def run_startup_repair(connection, audit_path: Path) -> int:
    """Verify all three dates, preserve originals, and commit the repair as a unit."""
    first, last = min(VERIFIED_ROWS), max(VERIFIED_ROWS)
    connection.execute("BEGIN")
    try:
        current = read_baseline(connection, first, last)
        records = []
        changes = []
        targets = {}
        for day, (original, corrected) in VERIFIED_ROWS.items():
            before = dict(zip(FIELDS, original))
            after = dict(zip(FIELDS, corrected))
            actual = current.get(day)
            if actual != before and actual != after:
                raise ValueError(f"{day}: row is missing or differs from the verified original and target.")
            targets[day] = after
            records.append({
                "date": day.isoformat(),
                "original_verified": before,
                "observed_before": actual,
                "twse": after,
            })
            if actual == before:
                changes.append((day, after))

        if changes:
            save_originals(audit_path, records)
            update_margin_counts(connection, changes)
            updated = read_baseline(connection, first, last)
            if any(updated.get(day) != target for day, target in targets.items()):
                raise ValueError("Readback did not match all three TWSE rows.")
        connection.execute("COMMIT")
        return len(changes)
    except BaseException:
        connection.execute("ROLLBACK")
        raise
