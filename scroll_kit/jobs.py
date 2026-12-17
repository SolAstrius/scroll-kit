# SPDX-License-Identifier: Apache-2.0
"""Background work with singleflight, a slot limit and progress a poll can read.

A fetch that outlives the caller's patience becomes a job: the request answers
202 with a job id, the work continues, and the result lands in storage either
way. Concurrent requests for one key share one job. Jobs past the slot limit are
accepted and wait, saying so, rather than being refused.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger("scroll_kit.jobs")

RUNNING, DONE, ERROR = "running", "done", "error"


class Progress:
    """What a job is doing now, and the trail of what it ran into on the way.

    ``progress(stage="asking_upstream", attempt=2)`` says where it is;
    ``progress.note("mirror 1: HTTP 503")`` says why it is still there. A stage
    is dropped once bytes arrive without one, so a streaming job never reads as
    stuck in its last named stage.
    """

    TRAIL = 8

    def __init__(self) -> None:
        self.started = time.monotonic()
        self.state: dict[str, Any] = {}
        self.trail: list[str] = []

    def __call__(self, **fields: Any) -> None:
        if "stage" not in fields and "downloaded_bytes" in fields:
            self.state.pop("stage", None)
        if "stage" in fields:
            self.state["stage_at_s"] = int(time.monotonic() - self.started)
        self.state.update(fields)
        done, total = self.state.get("downloaded_bytes"), self.state.get("total_bytes")
        if done is not None and total:
            self.state["percent"] = round(100.0 * done / total, 1)

    def note(self, text: str) -> None:
        self.trail.append(f"+{int(time.monotonic() - self.started)}s {text}")
        del self.trail[: -self.TRAIL]

    def snapshot(self) -> dict[str, Any]:
        return {**self.state, **({"trail": list(self.trail)} if self.trail else {})}


@dataclass
class Job:
    id: str
    key: str
    status: str = RUNNING
    created: float = field(default_factory=time.monotonic)
    updated: float = field(default_factory=time.monotonic)
    progress: Progress = field(default_factory=Progress)
    task: asyncio.Task | None = None
    result: Any = None
    exc: BaseException | None = None

    @property
    def elapsed_ms(self) -> int:
        end = time.monotonic() if self.status == RUNNING else self.updated
        return int((end - self.created) * 1000)

    def as_dict(self) -> dict[str, Any]:
        out = {"job_id": self.id, "key": self.key, "status": self.status,
               "elapsed_ms": self.elapsed_ms, "progress": self.progress.snapshot(),
               "poll": f"/jobs/{self.id}"}
        if self.status == ERROR and self.exc is not None:
            out["error"] = f"{type(self.exc).__name__}: {self.exc}"[:500]
        return out


class Jobs:
    def __init__(self, max_concurrent: int = 8, retention_s: float = 900.0):
        self._by_id: dict[str, Job] = {}
        self._running: dict[str, Job] = {}
        self._slots = asyncio.Semaphore(max(1, max_concurrent))
        self._limit = max(1, max_concurrent)
        self._retention = retention_s
        self._waiting = 0

    def submit(self, key: str, work: Callable[[Progress], Awaitable[Any]]) -> Job:
        """The running job for ``key``, or a new one running ``work(progress)``."""
        self._evict()
        if (job := self._running.get(key)) is not None:
            return job
        job = Job(id=secrets.token_urlsafe(12), key=key)
        job.task = asyncio.create_task(self._run(job, work))
        self._by_id[job.id] = job
        self._running[key] = job
        return job

    async def _run(self, job: Job, work: Callable[[Progress], Awaitable[Any]]) -> None:
        try:
            if self._slots.locked():
                self._waiting += 1
                job.progress(stage="waiting_for_slot", queued_behind=self._waiting, slots=self._limit)
                try:
                    await self._slots.acquire()
                finally:
                    self._waiting -= 1
            else:
                await self._slots.acquire()
            try:
                job.result = await work(job.progress)
            finally:
                self._slots.release()
            job.status = DONE
        except BaseException as exc:  # noqa: BLE001 -- recorded, mapped by the caller
            job.exc = exc
            job.status = ERROR
            if not isinstance(exc, asyncio.CancelledError):
                log.info("job %s (%s) failed: %s", job.id, job.key, exc)
        finally:
            job.updated = time.monotonic()
            if self._running.get(job.key) is job:
                del self._running[job.key]

    def get(self, job_id: str) -> Job | None:
        return self._by_id.get(job_id)

    def running(self, key: str) -> Job | None:
        return self._running.get(key)

    async def wait(self, job: Job, timeout: float | None) -> Job:
        """Wait up to ``timeout``; never cancels the job."""
        if job.task is not None and not job.task.done():
            await asyncio.wait({job.task}, timeout=timeout)
        return job

    def _evict(self) -> None:
        now = time.monotonic()
        for jid in [j for j, job in self._by_id.items()
                    if job.status != RUNNING and now - job.updated > self._retention]:
            del self._by_id[jid]

    def stats(self) -> dict[str, int]:
        return {"running": len(self._running), "waiting": self._waiting, "slots": self._limit}

    async def shutdown(self) -> None:
        tasks = [j.task for j in self._running.values() if j.task and not j.task.done()]
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(BaseException):
                await t
