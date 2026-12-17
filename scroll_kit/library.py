# SPDX-License-Identifier: Apache-2.0
"""The one way a source service reaches the catalogue.

Writes are ``ingest`` bundles to library-svc. A bundle that cannot be delivered
-- library-svc down, the endpoint not deployed yet, a timeout -- is written to
the object store under ``outbox/<service>/`` and replayed by ``run_flusher``, so
an outage costs latency, never data, and a fetch never fails because the
catalogue is unreachable.

A bundle library-svc rejects as invalid (4xx other than the transient ones)
goes to ``outbox/<service>/rejected/``, where a person can look at it; retrying
it unchanged would only be rejected again.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import logging
from typing import Any
from urllib.parse import quote

import httpx

from .records import Ingest
from .store import Store

log = logging.getLogger("scroll_kit.library")

INGEST_PATH = "/api/ingest/v1"
#: Statuses that mean "not now" rather than "not this".
TRANSIENT = {404, 405, 408, 409, 425, 429}


class Library:
    def __init__(
        self,
        base_url: str,
        *,
        service: str,
        store: Store | None = None,
        token: str | None = None,
        outbox_prefix: str = "outbox",
        http: httpx.AsyncClient | None = None,
    ):
        self.service = service
        self.store = store
        self._outbox = f"{outbox_prefix.strip('/')}/{service}/"
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._own = http is None
        self._http = http or httpx.AsyncClient(base_url=base_url.rstrip("/"), headers=headers,
                                               timeout=httpx.Timeout(30.0, connect=5.0))
        self.delivered = 0
        self.queued = 0
        self.rejected = 0

    async def aclose(self) -> None:
        if self._own:
            await self._http.aclose()

    # -- writes -------------------------------------------------------------------

    async def _post(self, body: dict) -> int:
        """Status of one delivery attempt; 0 for a transport failure."""
        try:
            r = await self._http.post(INGEST_PATH, json=body)
        except httpx.HTTPError as exc:
            log.info("ingest transport failure: %s", exc)
            return 0
        if r.status_code >= 400:
            log.info("ingest answered %d: %s", r.status_code, r.text[:300])
        return r.status_code

    async def ingest(self, bundle: Ingest, attempts: int = 3) -> bool:
        """Deliver, or queue for later. True only when delivered. Never raises."""
        body = bundle.model_dump(mode="json", exclude_none=True)
        status = 0
        for n in range(attempts):
            status = await self._post(body)
            if 200 <= status < 300:
                self.delivered += 1
                return True
            if status and status < 500 and status not in TRANSIENT:
                break
            if n + 1 < attempts:
                await asyncio.sleep(0.5 * 2 ** n)
        await self._park(body, rejected=bool(status) and status < 500 and status not in TRANSIENT)
        return False

    async def _park(self, body: dict, *, rejected: bool) -> None:
        if self.store is None:
            log.error("ingest of %s lost: no store for the outbox", body.get("urn"))
            return
        stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%S%f")
        digest = hashlib.sha256(str(body.get("urn")).encode()).hexdigest()[:12]
        key = f"{self._outbox}{'rejected/' if rejected else ''}{stamp}-{digest}.json"
        try:
            await self.store.put_json(key, body)
        except Exception as exc:  # noqa: BLE001
            log.error("ingest of %s lost: outbox write failed: %s", body.get("urn"), exc)
            return
        if rejected:
            self.rejected += 1
            log.warning("ingest of %s rejected; kept at %s", body.get("urn"), key)
        else:
            self.queued += 1

    async def flush(self, limit: int = 200) -> tuple[int, int]:
        """Replay the outbox, oldest first. Returns (sent, still waiting)."""
        if self.store is None:
            return 0, 0
        keys = [k async for k in self.store.keys(self._outbox) if "/rejected/" not in k]
        keys.sort()
        sent = 0
        for key in keys[:limit]:
            body = await self.store.get_json(key)
            if body is None:
                continue
            status = await self._post(body)
            if 200 <= status < 300:
                await self.store.delete(key)
                sent += 1
                self.delivered += 1
            elif status and status < 500 and status not in TRANSIENT:
                await self.store.put_json(key.replace(self._outbox, f"{self._outbox}rejected/", 1), body)
                await self.store.delete(key)
                self.rejected += 1
            else:
                break  # library-svc still unavailable; keep order, try next round
        return sent, len(keys) - sent

    async def run_flusher(self, interval: float) -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                sent, left = await self.flush()
                if sent or left:
                    log.info("outbox: delivered %d, %d waiting", sent, left)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("outbox flush failed: %s", exc)

    def stats(self) -> dict[str, int]:
        return {"delivered": self.delivered, "queued": self.queued, "rejected": self.rejected}

    # -- reads --------------------------------------------------------------------

    async def get(self, path: str, **params: Any) -> Any | None:
        """GET a library-svc API path. None on 404; raises on other failures."""
        r = await self._http.get(path, params={k: v for k, v in params.items() if v is not None})
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    async def book(self, urn: str) -> dict | None:
        return await self.get(f"/api/books/{quote(urn.removeprefix('urn:'), safe='/:')}")

    async def identity(self, ref: str) -> dict | None:
        return await self.get(f"/api/identity/{quote(ref, safe='/:')}")

    async def links(self, **params: Any) -> list | dict | None:
        return await self.get("/api/links", **params)
