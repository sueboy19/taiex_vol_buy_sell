"""Compare daily margin data with TWSE and repair a separate DuckDB copy."""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

import duckdb

from . import http_util, twse_client

FIELDS = ("margin_buy", "margin_sell", "margin_balance", "short_buy", "short_sell", "short_balance")
COLUMNS = ", ".join(FIELDS)


def read_baseline(connection, start: date, end: date) -> dict[date, dict[str, int | None] | None]:
    rows = connection.execute(
        f"""
        WITH trading_dates AS (
            SELECT date FROM daily_kline WHERE date BETWEEN ? AND ?
            UNION
            SELECT date FROM daily_margin WHERE date BETWEEN ? AND ?
        )
        SELECT d.date, m.date IS NOT NULL, {COLUMNS}
        FROM trading_dates d LEFT JOIN daily_margin m ON d.date = m.date
        ORDER BY d.date
        """,
        [start, end, start, end],
    ).fetchall()
    return {day: dict(zip(FIELDS, values)) if present else None for day, present, *values in rows}


def validated_values(row: Any) -> dict[str, int] | None:
    if not isinstance(row, dict) or any(type(row.get(key)) is not int or row[key] < 0 for key in FIELDS):
        return None
    return {key: row[key] for key in FIELDS}


async def read_twse(days: list[date]) -> dict[date, dict[str, int]]:
    values = {}
    try:
        for day in days:
            rows = await twse_client.fetch_daily_margin(day)
            if len(rows) == 1 and rows[0].get("date") == day:
                row = validated_values(rows[0])
                if row is not None:
                    values[day] = row
    finally:
        await http_util.close_client()
    return values


def load_reference(path: Path) -> dict[date, dict[str, int]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("TWSE reference must be a JSON object keyed by ISO date.")
    reference = {}
    for key, item in raw.items():
        row = validated_values(item)
        if row is None:
            raise ValueError(f"Incomplete or invalid TWSE row for {key}.")
        reference[date.fromisoformat(key)] = row
    return reference


def compare(
    baseline: dict[date, dict[str, int | None] | None],
    reference: dict[date, dict[str, int]],
) -> list[dict]:
    comparison = []
    for day, before in baseline.items():
        after = reference.get(day)
        changed = []
        if after is None:
            status = "missing_twse"
        elif before is None:
            status = "missing_local"
        else:
            changed = [field for field in FIELDS if before[field] != after[field]]
            status = "different" if changed else "match"
        comparison.append({
            "date": day.isoformat(),
            "status": status,
            "before": before,
            "twse": after,
            "different_fields": changed,
        })
    return comparison


def update_margin_counts(connection, rows: list[tuple[date, dict[str, int]]]) -> None:
    assignments = ", ".join(f"{field} = ?" for field in FIELDS)
    connection.executemany(
        f"UPDATE daily_margin SET {assignments} WHERE date = ?",
        [(*(row[field] for field in FIELDS), day) for day, row in rows],
    )


def repair_copy(source: Path, destination: Path, comparison: list[dict], apply_dates: set[date]) -> int:
    """Copy a closed, checkpointed backup and update only the selected dates."""
    if not apply_dates:
        raise ValueError("At least one explicit repair date is required.")
    if Path(f"{destination}.wal").exists():
        raise ValueError("The output path already has a WAL. Choose a new path.")
    by_date = {date.fromisoformat(row["date"]): row for row in comparison}
    selected = []
    for day in sorted(apply_dates):
        item = by_date.get(day)
        if item is None or item["status"] not in ("match", "different"):
            raise ValueError(f"{day}: repair requires a complete local row and a verified TWSE row.")
        selected.append((day, item))

    created = False
    try:
        with duckdb.connect(str(source), read_only=True) as original:
            if Path(f"{source}.wal").exists():
                raise ValueError("The source has a WAL. Use a closed, checkpointed backup.")
            current = read_baseline(original, min(apply_dates), max(apply_dates))
            for day, item in selected:
                if current.get(day) != item["before"]:
                    raise ValueError(f"{day}: the source changed after comparison.")
            with source.open("rb") as source_file, destination.open("xb") as target:
                created = True
                shutil.copyfileobj(source_file, target)

        changes = [(day, item["twse"]) for day, item in selected if item["status"] == "different"]
        if changes:
            with duckdb.connect(str(destination)) as copy:
                copy.execute("BEGIN")
                try:
                    update_margin_counts(copy, changes)
                    updated = read_baseline(copy, min(apply_dates), max(apply_dates))
                    for day, item in selected:
                        if updated.get(day) != item["twse"]:
                            raise ValueError(f"{day}: copy verification failed.")
                    copy.execute("COMMIT")
                except Exception:
                    copy.execute("ROLLBACK")
                    raise
        return len(changes)
    except BaseException:
        if created:
            destination.unlink(missing_ok=True)
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path, help="Input DuckDB backup, always read-only")
    parser.add_argument("--start", required=True, type=date.fromisoformat)
    parser.add_argument("--end", required=True, type=date.fromisoformat)
    parser.add_argument("--report", required=True, type=Path, help="New JSON file for the per-date comparison")
    parser.add_argument("--twse-reference", type=Path, help="Optional trusted reference keyed by ISO date")
    parser.add_argument("--output-db", type=Path, help="New DuckDB path for the repaired copy")
    parser.add_argument("--apply-date", type=date.fromisoformat, action="append", default=[])
    args = parser.parse_args()
    if args.start > args.end:
        parser.error("--start must be on or before --end")
    if bool(args.output_db) != bool(args.apply_date):
        parser.error("--output-db and at least one --apply-date must be provided together")
    if args.report.exists() or (args.output_db and args.output_db.exists()):
        parser.error("report and output database paths must be new")
    if args.output_db and args.report.resolve() == args.output_db.resolve():
        parser.error("report and output database must have separate paths")

    try:
        source = args.database.resolve(strict=True)
        if not source.is_file():
            raise ValueError("The source must be a DuckDB file.")
        with duckdb.connect(str(source), read_only=True) as connection:
            baseline = read_baseline(connection, args.start, args.end)
        if not baseline:
            raise ValueError("The database has no K-line or margin dates in the requested range.")
        reference = load_reference(args.twse_reference) if args.twse_reference else asyncio.run(read_twse(list(baseline)))
        comparison = compare(baseline, reference)
        counts = Counter(item["status"] for item in comparison)
        report = {
            "source_database": str(source),
            "start": args.start.isoformat(),
            "end": args.end.isoformat(),
            "reference": (
                str(args.twse_reference.resolve()) if args.twse_reference
                else "TWSE MI_MARGN date-validated reports"
            ),
            "summary": dict(counts),
            "days": comparison,
        }
        with args.report.open("x", encoding="utf-8") as output:
            json.dump(report, output, ensure_ascii=False, indent=2)
            output.write("\n")
        print("Comparison:", ", ".join(f"{key}={value}" for key, value in sorted(counts.items())))
        if args.output_db:
            changed = repair_copy(source, args.output_db, comparison, set(args.apply_date))
            print(f"Repaired copy: {args.output_db} ({changed} rows updated)")
    except (duckdb.Error, OSError, ValueError) as exc:
        parser.exit(1, f"margin_repair: {exc}\n")


if __name__ == "__main__":
    main()
