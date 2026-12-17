# SPDX-License-Identifier: Apache-2.0
"""Per-host circuit breakers and rotation over a set of interchangeable hosts.

A host that has failed ``threshold`` times in a row is left alone for
``cooldown`` seconds, then let through one probe at a time; the probe's success
closes it, its failure reopens it for a full cooldown. Without this, a render of
thirty tiles against a dead host spends three attempts on each before learning
what the first five already said.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

log = logging.getLogger("scroll_kit.upstream")


class HostHealth:
    def __init__(self, host: str, threshold: int = 3, cooldown: float = 300.0,
                 clock: Callable[[], float] = time.monotonic):
        self.host = host
        self.threshold = max(1, threshold)
        self.cooldown = cooldown
        self._clock = clock
        self.consecutive_failures = 0
        self.opened_at: float | None = None
        self.probing = False
        self.successes = 0
        self.failures = 0
        self.last_failure_class = ""

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        return "half_open" if self._clock() - self.opened_at >= self.cooldown else "open"

    def available(self) -> bool:
        st = self.state
        return st == "closed" or (st == "half_open" and not self.probing)

    def reopens_in(self) -> float:
        if self.opened_at is None:
            return 0.0
        return max(0.0, self.cooldown - (self._clock() - self.opened_at))

    def begin(self) -> None:
        if self.state == "half_open":
            self.probing = True

    def success(self) -> None:
        self.successes += 1
        self.consecutive_failures = 0
        self.opened_at = None
        self.probing = False

    def failure(self, failure_class: str = "") -> None:
        self.failures += 1
        self.last_failure_class = failure_class
        self.consecutive_failures += 1
        was_probe, self.probing = self.probing, False
        if was_probe or self.consecutive_failures >= self.threshold:
            if self.opened_at is None or was_probe:
                log.warning("circuit OPEN for %s after %d consecutive failures (last: %s)",
                            self.host, self.consecutive_failures, failure_class)
            self.opened_at = self._clock()

    def snapshot(self) -> dict:
        return {"state": self.state, "consecutive_failures": self.consecutive_failures,
                "successes": self.successes, "failures": self.failures,
                "last_failure_class": self.last_failure_class, "reopens_in_s": round(self.reopens_in(), 1)}


class HostPool:
    """Ordered hosts with rotation; ``pick`` skips open circuits."""

    def __init__(self, hosts: list[str], threshold: int = 3, cooldown: float = 300.0,
                 clock: Callable[[], float] = time.monotonic):
        self.hosts = [h.strip().lower() for h in hosts if h and h.strip()]
        self._threshold, self._cooldown, self._clock = threshold, cooldown, clock
        self.health = {h: HostHealth(h, threshold, cooldown, clock) for h in self.hosts}
        self._cursor = 0

    def get(self, host: str) -> HostHealth:
        if host not in self.health:
            self.health[host] = HostHealth(host, self._threshold, self._cooldown, self._clock)
        return self.health[host]

    def pick(self, avoid: str | None = None) -> str | None:
        """The next usable host in rotation, preferring one other than ``avoid``."""
        n = len(self.hosts)
        fallback = None
        for i in range(n):
            host = self.hosts[(self._cursor + i) % n]
            if not self.health[host].available():
                continue
            if host == avoid and n > 1:
                fallback = fallback or host
                continue
            self._cursor = (self._cursor + i + 1) % n
            return host
        return fallback

    def soonest_reopen(self) -> float:
        waits = [h.reopens_in() for h in self.health.values() if h.state == "open"]
        return min(waits) if waits else 0.0

    def snapshot(self) -> dict:
        return {h: s.snapshot() for h, s in self.health.items()}
