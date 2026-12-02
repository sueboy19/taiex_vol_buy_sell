from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any


def compute_minute_volumes(
    samples: list[tuple[datetime, int]], market_open: datetime,
) -> list[dict[str, Any]]:
    """Difference the last cumulative observation in each minute of one session."""
    minute_ends: dict[datetime, tuple[datetime, int]] = {}
    for ts, volume in sorted(samples):
        minute = ts.replace(second=0, microsecond=0)
        minute_ends[minute] = (ts, volume)

    rows = []
    previous_minute, previous_volume = market_open - timedelta(minutes=1), 0
    for minute, (sample_ts, cumulative) in minute_ends.items():
        if minute - previous_minute == timedelta(minutes=1) and cumulative >= previous_volume:
            rows.append({"ts": minute, "sample_ts": sample_ts, "volume": cumulative - previous_volume})
        previous_minute, previous_volume = minute, cumulative
    return rows
