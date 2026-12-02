"""Startup-only repair for the three verified margin and short-sale records."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path

from .margin_repair import FIELDS, read_baseline, update_margin_counts

AUDIT_FILENAME = "margin-repair-2026-12-02.json"
OPERATION = "margin-repair-2026-12-02"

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


class RepairCompletionError(RuntimeError):
    """Data is correct, but the completion record could not be saved."""


def save_audit(path: Path, audit: dict) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}-", delete=False,
        ) as output:
            temporary = Path(output.name)
            json.dump(audit, output, ensure_ascii=False, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def run_startup_repair(connection, audit_path: Path) -> int:
    """Verify all three dates, preserve originals, and commit the repair as a unit."""
    originals = {day: dict(zip(FIELDS, values[0])) for day, values in VERIFIED_ROWS.items()}
    targets = {day: dict(zip(FIELDS, values[1])) for day, values in VERIFIED_ROWS.items()}
    records = [
        {
            "date": day.isoformat(),
            "original_verified": originals[day],
            "observed_before": originals[day],
            "twse": targets[day],
        }
        for day in VERIFIED_ROWS
    ]
    records_already_correct = [dict(record, observed_before=record["twse"]) for record in records]
    audit = None
    try:
        with audit_path.open(encoding="utf-8") as saved:
            audit = json.load(saved)
    except FileNotFoundError:
        pass
    else:
        if (
            not isinstance(audit, dict)
            or audit.get("operation") != OPERATION
            or audit.get("state", "prepared") not in ("prepared", "completed")
            or audit.get("records") not in (records, records_already_correct)
        ):
            raise ValueError(f"Existing audit record does not match this repair: {audit_path}")
        if audit.get("state") == "completed":
            return 0

    first, last = min(VERIFIED_ROWS), max(VERIFIED_ROWS)
    connection.execute("BEGIN")
    try:
        baseline = read_baseline(connection, first, last)
        current = {day: baseline.get(day) for day in VERIFIED_ROWS}
        already_correct = current == targets
        if not already_correct and current != originals:
            mismatched = ", ".join(str(day) for day, before in originals.items() if current[day] != before)
            raise ValueError(f"Original values differ for {mismatched}; all three dates were left unchanged.")
        if audit is None:
            audit = {
                "operation": OPERATION,
                "state": "prepared",
                "prepared_at_utc": datetime.now(timezone.utc).isoformat(),
                "records": records_already_correct if already_correct else records,
            }
        if not already_correct:
            if audit["records"] != records:
                raise ValueError("Saved original values do not match the three rows.")
            # Preserve and sync the original values before changing the database.
            save_audit(audit_path, audit)
            update_margin_counts(connection, list(targets.items()))
            updated = read_baseline(connection, first, last)
            if any(updated.get(day) != target for day, target in targets.items()):
                raise ValueError("Readback did not match all three TWSE rows.")
        connection.execute("COMMIT")
    except BaseException:
        connection.execute("ROLLBACK")
        raise

    audit.update(state="completed", completed_at_utc=datetime.now(timezone.utc).isoformat())
    try:
        save_audit(audit_path, audit)
    except OSError as exc:
        raise RepairCompletionError("The three rows match TWSE, but the completion record could not be saved.") from exc
    return 0 if already_correct else len(targets)
