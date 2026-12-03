from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware

from . import db, http_util
from .config import settings
from .margin_repair_once import (
    AUDIT_FILENAME,
    HISTORICAL_AUDIT_FILENAME,
    HISTORICAL_VERIFIED_ROWS,
    RepairCompletionError,
    run_historical_startup_repair,
    run_startup_repair,
)
from .routes import kline, margin, volume
from .scheduler import start_scheduler, stop_scheduler
from .ws.realtime import manager

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
logging.getLogger("apscheduler.executors.default").setLevel(logging.WARNING)
logging.getLogger("apscheduler.scheduler").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


def _try_margin_repair(label: str, audit_path: Path, repair) -> bool:
    try:
        changed = repair(db.get_conn(), audit_path)
        logger.info("Margin repair %s: %d rows updated", label, changed)
        return True
    except RepairCompletionError:
        logger.exception("Margin repair %s: data verified, completion record not saved", label)
    except Exception:
        logger.exception("Margin repair %s aborted", label)
    return False


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    logger.info("DuckDB initialized at %s", settings.duckdb_path)
    blocked_margin_dates = frozenset(HISTORICAL_VERIFIED_ROWS)
    if settings.duckdb_path != ":memory:":
        database = Path(settings.duckdb_path)
        _try_margin_repair("2026-12-02", database.with_name(AUDIT_FILENAME), run_startup_repair)
        if _try_margin_repair(
            "2026-12-03 historical", database.with_name(HISTORICAL_AUDIT_FILENAME), run_historical_startup_repair,
        ):
            blocked_margin_dates = frozenset()
    start_scheduler(blocked_margin_dates=blocked_margin_dates)
    try:
        yield
    finally:
        stop_scheduler()
        await http_util.close_client()


app = FastAPI(title="TAIEX Chart API", version="1.0.0", lifespan=lifespan)


def _cors_origins() -> list[str]:
    return [o.strip() for o in settings.cors_origins.split(",") if o.strip()] or ["*"]


def origin_allowed(origin: str | None, host: str | None = None) -> bool:
    """WebSocket 的來源檢查；"*" 時放行（唯讀公開資料）。

    同源（前端與 WS 同一站台、經 nginx/Cloudflare/Traefik 同域代理）一律放行，
    跨站則需符合白名單——可相容 CORS_ORIGINS 與實際網域格式不一致的情況
    （如帶 www、port 或路徑差異）。
    """
    origins = _cors_origins()
    if "*" in origins:
        return True
    # 限制明確白名單時，缺少 Origin（非瀏覽器客戶端）一律拒絕
    if origin is None:
        return False
    origin = origin.rstrip("/")
    if origin in [o.rstrip("/") for o in origins]:
        return True
    origin_host = origin.split("://", 1)[-1].lower()
    req_host = (host or "").split(":", 1)[0].lower()
    return bool(origin_host) and bool(req_host) and origin_host == req_host


app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),
    # 本 API 無 cookie/session 認證；"*" 時不得允許 credentials（規範亦禁止）
    allow_credentials="*" not in _cors_origins(),
    allow_methods=["GET"],
    allow_headers=["*"],
)

app.include_router(kline.router)
app.include_router(volume.router)
app.include_router(margin.router)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.websocket("/ws/realtime")
async def ws_realtime(ws: WebSocket):
    if not origin_allowed(ws.headers.get("origin"), ws.headers.get("host")):
        await ws.close(code=1008)
        return
    if not await manager.connect(ws, settings.ws_max_connections):
        return
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(ws)
