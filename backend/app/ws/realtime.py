from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from fastapi import WebSocket

logger = logging.getLogger(__name__)


class ConnectionManager:
    def __init__(self) -> None:
        self.active: set[WebSocket] = set()
        self.accepting = 0
        self.broadcast_lock = asyncio.Lock()

    async def connect(self, ws: WebSocket, limit: int) -> bool:
        if limit and len(self.active) + self.accepting >= limit:
            await ws.close(code=1013)
            return False
        self.accepting += 1
        try:
            await ws.accept()
            self.active.add(ws)
        finally:
            self.accepting -= 1
        logger.debug("WS clients: %d", len(self.active))
        return True

    def disconnect(self, ws: WebSocket) -> None:
        self.active.discard(ws)

    async def _send(self, ws: WebSocket, text: str) -> None:
        try:
            await asyncio.wait_for(ws.send_text(text), timeout=2)
        except Exception:
            try:
                await asyncio.wait_for(ws.close(code=1013), timeout=1)
            except Exception:
                pass
            finally:
                self.disconnect(ws)

    async def broadcast(self, data: dict[str, Any]) -> None:
        if not self.active:
            return
        text = json.dumps(data, separators=(",", ":"))
        async with self.broadcast_lock:
            await asyncio.gather(*(self._send(ws, text) for ws in self.active))


manager = ConnectionManager()
