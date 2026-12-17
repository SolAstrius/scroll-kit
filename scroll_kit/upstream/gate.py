# SPDX-License-Identifier: Apache-2.0
"""One outbound budget per upstream, held by the service rather than its callers.

A token bucket for the steady rate (with a burst allowance), a concurrency cap,
a bounded queue that refuses immediately when full, and a cooldown the upstream
sets: a 429 or a challenge stands the whole service down, not the one request
that drew it. A caller that ignores pacing is exactly the one that gets
everybody challenged, so pacing cannot live in the callers.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from contextlib import asynccontextmanager
from typing import Any

from ..errors import Throttled

log = logging.getLogger("scroll_kit.upstream")


class _Bucket:
    def __init__(self, rate: float, burst: float):
        self._rate = max(rate, 0.01)
        self._cap = max(burst, 1.0)
        self._tokens = self._cap
        self._at = time.monotonic()
        self._lock = asyncio.Lock()

    async def take(self, cost: float, deadline: float) -> None:
        while True:
            async with self._lock:
                now = time.monotonic()
                self._tokens = min(self._cap, self._tokens + (now - self._at) * self._rate)
                self._at = now
                if self._tokens >= cost:
                    self._tokens -= cost
                    return
                wait = (cost - self._tokens) / self._rate
            if time.monotonic() + wait > deadline:
                raise Throttled(f"rate limit: {wait:.1f}s for {cost:.0f} token(s) exceeds the wait budget",
                                retry_after=wait)
            await asyncio.sleep(min(wait, 0.5))


class OutboundGate:
    def __init__(self, name: str = "upstream", *, rate: float = 1.0, burst: float = 5.0,
                 max_concurrency: int = 4, max_queue: int = 64, max_wait: float = 30.0,
                 cooldown_base: float = 15.0, cooldown_max: float = 300.0):
        self.name = name
        self._bucket = _Bucket(rate, burst)
        self._sem = asyncio.Semaphore(max(1, max_concurrency))
        self._max_queue = max(1, max_queue)
        self._max_wait = max(1.0, max_wait)
        self._base, self._max = cooldown_base, cooldown_max
        self._until = 0.0
        self._streak = 0
        self._last_penalty = 0.0
        self.admitted = self.refused = self.penalties = self.in_flight = self.waiting = 0

    def cooldown_remaining(self) -> float:
        return max(0.0, self._until - time.monotonic())

    @asynccontextmanager
    async def slot(self, cost: float = 1.0):
        """Hold one outbound request. Raises Throttled when refused."""
        if self.waiting >= self._max_queue:
            self.refused += 1
            raise Throttled(f"{self.name}: outbound queue full ({self.waiting} waiting)",
                            retry_after=self.cooldown_remaining() or 5.0)
        self.waiting += 1
        deadline = time.monotonic() + self._max_wait
        try:
            while (left := self.cooldown_remaining()) > 0:
                if time.monotonic() + left > deadline:
                    self.refused += 1
                    raise Throttled(f"{self.name} cooling down for another {left:.0f}s", retry_after=left)
                await asyncio.sleep(min(left, 1.0))
            try:
                await asyncio.wait_for(self._sem.acquire(), timeout=max(0.01, deadline - time.monotonic()))
            except TimeoutError:
                self.refused += 1
                raise Throttled(f"{self.name}: no free slot within {self._max_wait:.0f}s", retry_after=5.0) from None
            try:
                await self._bucket.take(cost, deadline)
            except Throttled:
                self._sem.release()
                self.refused += 1
                raise
        finally:
            self.waiting -= 1
        self.admitted += 1
        self.in_flight += 1
        try:
            yield
        finally:
            self.in_flight -= 1
            self._sem.release()

    def penalize(self, reason: str) -> float:
        """The upstream pushed back. One penalty per round, however many requests saw it."""
        now = time.monotonic()
        if self.cooldown_remaining() > 0:
            return self.cooldown_remaining()
        if now - self._last_penalty > self._max:
            self._streak = 0
        self._streak += 1
        self._last_penalty = now
        delay = min(self._base * 2 ** (self._streak - 1), self._max) * (1.0 + random.uniform(0.0, 0.25))
        self._until = now + delay
        self.penalties += 1
        log.warning("backing off %s for %.0fs after %s (penalty %d in a row)", self.name, delay, reason, self._streak)
        return delay

    def succeeded(self) -> None:
        if self._streak:
            self._streak -= 1

    def snapshot(self) -> dict[str, Any]:
        return {"name": self.name, "admitted": self.admitted, "refused": self.refused,
                "penalties": self.penalties, "in_flight": self.in_flight, "waiting": self.waiting,
                "cooldown_remaining_s": round(self.cooldown_remaining(), 1), "penalty_streak": self._streak}
