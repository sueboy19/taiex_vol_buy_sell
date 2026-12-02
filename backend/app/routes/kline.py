from __future__ import annotations

from datetime import date, datetime, timezone

from fastapi import APIRouter, HTTPException, Query

from .. import db
from ..models import dict_to_daily_bar, dict_to_minute_bar

router = APIRouter(prefix="/api", tags=["kline"])


@router.get("/kline")
def get_kline(
    period: str = Query("day", pattern="^(day|minute)$"),
    date: date | None = Query(None, alias="date"),
    start: date | None = Query(None),
    end: date | None = Query(None),
    days: int | None = Query(None, ge=1, le=20),
):
    if start is not None and end is not None and start > end:
        raise HTTPException(status_code=422, detail="start must be on or before end")
    if period == "minute":
        rows = db.get_minute_kline(day=date, start=start, end=end, days=days)
        return {
            "period": "minute",
            "volume_unit": "trading_units",
            "bars": [dict_to_minute_bar(r).model_dump() for r in rows],
        }
    else:
        rows = db.get_merged_daily(start=start, end=end)
        return {"period": "day", "bars": [dict_to_daily_bar(r).model_dump() for r in rows]}


@router.get("/status")
def data_status():
    return {
        name: value.replace(tzinfo=timezone.utc).isoformat() if isinstance(value, datetime) else value
        for name, value in db.get_data_freshness().items()
    }
