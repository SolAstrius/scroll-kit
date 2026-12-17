# SPDX-License-Identifier: Apache-2.0
"""An HTTP client that says who it is, and a request that retries what is worth retrying."""

from __future__ import annotations

import asyncio
import email.utils
import logging
import random
import time
from typing import Any

import httpx

log = logging.getLogger("scroll_kit.upstream")

RETRY_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})


def user_agent(service: str, version: str, contact: str) -> str:
    return f"{service}/{version} (bot; {contact})"


def client(
    service: str,
    version: str,
    contact: str,
    *,
    timeout: float = 30.0,
    connect: float = 10.0,
    proxy: str | None = None,
    headers: dict[str, str] | None = None,
    follow_redirects: bool = True,
) -> httpx.AsyncClient:
    """An AsyncClient with an honest User-Agent. Pass ``headers`` to override it."""
    return httpx.AsyncClient(
        headers={"User-Agent": user_agent(service, version, contact), **(headers or {})},
        timeout=httpx.Timeout(timeout, connect=connect),
        follow_redirects=follow_redirects,
        proxy=proxy,
    )


def backoff_delay(attempt: int, base: float, cap: float, rng: random.Random | None = None) -> float:
    """Exponential with jitter: uniform(c/2, c), c = min(cap, base * 2**(attempt-1))."""
    ceiling = min(cap, base * (2 ** max(0, attempt - 1)))
    return (rng or random).uniform(ceiling / 2, ceiling) if ceiling > 0 else 0.0


def _retry_after(resp: httpx.Response) -> float | None:
    value = resp.headers.get("retry-after")
    if not value:
        return None
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, when.timestamp() - time.time())


async def request(
    http: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    attempts: int = 3,
    retry_status: frozenset[int] = RETRY_STATUS,
    base: float = 0.5,
    cap: float = 30.0,
    max_retry_after: float = 120.0,
    **kw: Any,
) -> httpx.Response:
    """One request with retries on transport errors and transient statuses.

    Every other status is returned for the caller to interpret: a 404 is a fact
    about the request, and retrying a fact only delays the answer. Retry-After
    is honoured up to ``max_retry_after``. After the last attempt the last
    response is returned, or the last transport error raised.
    """
    last: Exception | None = None
    for n in range(1, max(1, attempts) + 1):
        try:
            resp = await http.request(method, url, **kw)
        except httpx.TransportError as exc:
            last = exc
            if n == attempts:
                raise
            await asyncio.sleep(backoff_delay(n, base, cap))
            continue
        if resp.status_code not in retry_status or n == attempts:
            return resp
        wait = _retry_after(resp)
        delay = min(wait, max_retry_after) if wait is not None else backoff_delay(n, base, cap)
        log.info("%s %s answered %d; retrying in %.1fs (%d/%d)", method, url.split("?")[0],
                 resp.status_code, delay, n, attempts)
        await resp.aclose()
        await asyncio.sleep(delay)
    raise last or RuntimeError("unreachable")
