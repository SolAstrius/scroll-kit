# SPDX-License-Identifier: Apache-2.0
"""A FlareSolverr (Solverr) client: a real browser for pages behind a challenge.

Two ways to use what it returns. ``Solution.html`` is the page the browser ended
on, for pages that are themselves scripts the client must run. ``cookies`` and
``user_agent`` are the clearance, for replaying with httpx -- valid only from the
same egress IP and with exactly that User-Agent.

A named ``session`` keeps a browser profile, so a challenge is cleared once per
domain rather than once per page; Solverr keeps a named session's cookies across
restarts.
"""

from __future__ import annotations

import html as htmllib
import logging
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

from ..errors import Upstream

log = logging.getLogger("scroll_kit.upstream")


@dataclass
class Solution:
    url: str
    status: int
    html: str
    cookies: dict[str, str] = field(default_factory=dict)
    user_agent: str = ""

    @property
    def body(self) -> str:
        """A plain-text or JSON response, unwrapped from the browser's <pre>."""
        m = re.search(r"<pre[^>]*>(.*?)</pre>", self.html, re.S)
        return htmllib.unescape(m.group(1) if m else re.sub(r"<[^>]+>", "", self.html))


class FlareSolverr:
    def __init__(self, url: str, http: httpx.AsyncClient | None = None, proxy: str | None = None):
        self.url = url.rstrip("/")
        self._http = http or httpx.AsyncClient(timeout=httpx.Timeout(180.0, connect=10.0))
        # Chrome knows socks5:// and resolves through the proxy anyway; given
        # socks5h:// it silently loads nothing.
        self.proxy = re.sub(r"^socks(5|4)a?h?://", lambda m: f"socks{m.group(1)}://", proxy) if proxy else None

    async def _call(self, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        if self.proxy and "proxy" not in payload and payload.get("cmd", "").startswith(("request.", "sessions.create")):
            payload = {**payload, "proxy": {"url": self.proxy}}
        try:
            r = await self._http.post(f"{self.url}/v1", json=payload, timeout=timeout)
            r.raise_for_status()
            data = r.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise Upstream(f"FlareSolverr unreachable: {exc}") from exc
        if data.get("status") != "ok":
            raise Upstream(f"FlareSolverr: {data.get('message') or 'error'}")
        return data

    async def get(self, url: str, *, session: str | None = None, max_timeout: float = 60.0) -> Solution:
        payload: dict[str, Any] = {"cmd": "request.get", "url": url, "maxTimeout": int(max_timeout * 1000)}
        if session:
            payload["session"] = session
        return self._solution(url, await self._call(payload, max_timeout + 30))

    async def post(self, url: str, data: str, *, session: str | None = None, max_timeout: float = 60.0) -> Solution:
        payload: dict[str, Any] = {"cmd": "request.post", "url": url, "postData": data,
                                   "maxTimeout": int(max_timeout * 1000)}
        if session:
            payload["session"] = session
        return self._solution(url, await self._call(payload, max_timeout + 30))

    async def create_session(self, name: str) -> None:
        await self._call({"cmd": "sessions.create", "session": name}, 120)

    async def destroy_session(self, name: str) -> None:
        try:
            await self._call({"cmd": "sessions.destroy", "session": name}, 60)
        except Upstream as exc:
            log.info("destroying session %s: %s", name, exc)

    @staticmethod
    def _solution(url: str, data: dict[str, Any]) -> Solution:
        sol = data.get("solution") or {}
        return Solution(
            url=sol.get("url") or url,
            status=int(sol.get("status") or 0),
            html=sol.get("response") or "",
            cookies={c["name"]: c["value"] for c in sol.get("cookies") or [] if "name" in c},
            user_agent=sol.get("userAgent") or "",
        )

    async def aclose(self) -> None:
        await self._http.aclose()
