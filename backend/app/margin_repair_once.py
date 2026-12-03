"""Startup-only repair batches for verified margin and short-sale records."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path

from .margin_repair import FIELDS, read_baseline, update_margin_counts

AUDIT_FILENAME = "margin-repair-2026-12-02.json"
OPERATION = "margin-repair-2026-12-02"
HISTORICAL_AUDIT_FILENAME = "margin-repair-2026-12-03-historical.json"
HISTORICAL_OPERATION = "margin-repair-2026-12-03-historical"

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

# The targets were rechecked against date-verified TWSE MI_MARGN reports on 2026-12-03.
HISTORICAL_VERIFIED_ROWS = {
    date(2026, 11, 6): (
        (455932, 518105, 9440455, 26042, 58165, 277051),
        (560405, 928520, 9037948, 56554, 58327, 242766),
    ),
    date(2026, 11, 13): (
        (435089, 497809, 9016207, 29846, 32055, 210522),
        (374161, 355423, 9021098, 22702, 24779, 208773),
    ),
    date(2026, 11, 16): (
        (374161, 355423, 9021098, 22702, 24779, 208773),
        (448529, 459314, 8993806, 31095, 40344, 217384),
    ),
    date(2026, 11, 17): (
        (448529, 459314, 8993806, 31095, 40344, 217384),
        (393982, 392712, 8986689, 35877, 35065, 207959),
    ),
    date(2026, 11, 18): (
        (393982, 392712, 8986689, 35877, 35065, 207959),
        (421112, 302127, 9092268, 37005, 28420, 193544),
    ),
    date(2026, 11, 19): (
        (421112, 302127, 9092268, 37005, 28420, 193544),
        (494619, 625396, 8947619, 25452, 47343, 209819),
    ),
    date(2026, 11, 20): (
        (494619, 625396, 8947619, 25452, 47343, 209819),
        (564938, 1068300, 8398744, 31761, 36002, 199791),
    ),
    date(2026, 11, 24): (
        (633467, 473176, 8530233, 47929, 29143, 172957),
        (1701243, 248616, 9964974, 14004, 30431, 186613),
    ),
    date(2026, 11, 25): (
        (1701243, 248616, 9964974, 14004, 30431, 186613),
        (502030, 1175561, 9383491, 29654, 16511, 169365),
    ),
    date(2026, 11, 26): (
        (502030, 1175561, 9383491, 29654, 16511, 169365),
        (397740, 940477, 8826430, 14033, 22816, 173621),
    ),
    date(2026, 11, 27): (
        (397740, 940477, 8826430, 14033, 22816, 173621),
        (246029, 335093, 8724920, 11214, 23760, 184790),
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
    return _run_repair(connection, audit_path, OPERATION, VERIFIED_ROWS)


def run_historical_startup_repair(connection, audit_path: Path) -> int:
    return _run_repair(connection, audit_path, HISTORICAL_OPERATION, HISTORICAL_VERIFIED_ROWS)


def _run_repair(connection, audit_path: Path, operation: str, verified_rows: dict) -> int:
    """Verify all dates, preserve originals, and commit the repair as a unit."""
    originals = {day: dict(zip(FIELDS, values[0])) for day, values in verified_rows.items()}
    targets = {day: dict(zip(FIELDS, values[1])) for day, values in verified_rows.items()}
    records = [
        {
            "date": day.isoformat(),
            "original_verified": originals[day],
            "observed_before": originals[day],
            "twse": targets[day],
        }
        for day in verified_rows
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
            or audit.get("operation") != operation
            or audit.get("state", "prepared") not in ("prepared", "completed")
            or audit.get("records") not in (records, records_already_correct)
        ):
            raise ValueError(f"Existing audit record does not match this repair: {audit_path}")
        if audit.get("state") == "completed":
            return 0

    first, last = min(verified_rows), max(verified_rows)
    connection.execute("BEGIN")
    try:
        baseline = read_baseline(connection, first, last)
        current = {day: baseline.get(day) for day in verified_rows}
        already_correct = current == targets
        if not already_correct and current != originals:
            mismatched = ", ".join(str(day) for day, before in originals.items() if current[day] != before)
            raise ValueError(f"Original values differ for {mismatched}; all {len(verified_rows)} dates were left unchanged.")
        if audit is None:
            audit = {
                "operation": operation,
                "state": "prepared",
                "prepared_at_utc": datetime.now(timezone.utc).isoformat(),
                "records": records_already_correct if already_correct else records,
            }
        if not already_correct:
            if audit["records"] != records:
                raise ValueError("Saved original values do not match the repair rows.")
            # Preserve and sync the original values before changing the database.
            save_audit(audit_path, audit)
            update_margin_counts(connection, list(targets.items()))
            updated = read_baseline(connection, first, last)
            if any(updated.get(day) != target for day, target in targets.items()):
                raise ValueError("Readback did not match all TWSE rows.")
        connection.execute("COMMIT")
    except BaseException:
        connection.execute("ROLLBACK")
        raise

    audit.update(state="completed", completed_at_utc=datetime.now(timezone.utc).isoformat())
    try:
        save_audit(audit_path, audit)
    except OSError as exc:
        raise RepairCompletionError("The repair rows match TWSE, but the completion record could not be saved.") from exc
    return 0 if already_correct else len(targets)
