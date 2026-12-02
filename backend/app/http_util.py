from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx

from .config import settings

logger = logging.getLogger(__name__)

_locks: dict[str, asyncio.Lock] = {}
_client: httpx.AsyncClient | None = None
_last: dict[str, float] = {}


async def throttled_get_json(
    url: str,
    params: dict[str, str] | None = None,
    *,
    headers: dict[str, str] | None = None,
    min_interval: float | None = None,
    max_retries: int = 4,
    timeout: float | None = None,
) -> Any:
    return await _request(url, params=params, headers=headers, as_json=True,
                          min_interval=min_interval, max_retries=max_retries, timeout=timeout)


async def throttled_post_text(
    url: str,
    form: dict[str, str] | None = None,
    *,
    headers: dict[str, str] | None = None,
    min_interval: float | None = None,
    max_retries: int = 4,
    timeout: float | None = None,
) -> str:
    return await _request(url, form=form, headers=headers, as_json=False,
                          min_interval=min_interval, max_retries=max_retries, timeout=timeout)


async def close_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None
    _locks.clear()
    _last.clear()


async def _request(
    url: str,
    *,
    params: dict[str, str] | None = None,
    form: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    as_json: bool = True,
    min_interval: float | None = None,
    max_retries: int = 4,
    timeout: float | None = None,
) -> Any:
    """Reuse connections and keep retry delays local to the upstream host."""
    global _client
    host = httpx.URL(url).host
    interval = settings.http_min_interval_sec if min_interval is None else min_interval
    to = settings.http_timeout_sec if timeout is None else timeout
    if _client is None:
        _client = httpx.AsyncClient(follow_redirects=True)

    async with _locks.setdefault(host, asyncio.Lock()):
        reason = "request did not run"
        for attempt in range(max_retries):
            delay = interval - (time.monotonic() - _last.get(host, 0.0))
            if delay > 0:
                await asyncio.sleep(delay)
            _last[host] = time.monotonic()
            try:
                if form is not None:
                    response = await _client.post(url, data=form, headers=headers, timeout=to)
                else:
                    response = await _client.get(url, params=params, headers=headers, timeout=to)
            except httpx.RequestError as exc:
                reason = type(exc).__name__
            else:
                if response.is_success:
                    return response.json() if as_json else response.text
                reason = f"HTTP {response.status_code}"
                if response.status_code != 429 and response.status_code < 500:
                    break

            if attempt + 1 < max_retries:
                wait = min(2 ** attempt, 30)
                logger.warning("upstream %s: %s, retry in %.1fs", host, reason, wait)
                await asyncio.sleep(wait)

    # Avoid logging full request URLs, which can contain upstream API credentials.
    raise RuntimeError(f"upstream {host}: {reason}")
