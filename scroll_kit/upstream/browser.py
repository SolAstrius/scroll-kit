# SPDX-License-Identifier: Apache-2.0
"""An httpx client that is one browser all the way down.

A User-Agent is one line of what a browser sends. The TLS ClientHello (cipher
and extension lists, key shares, ALPN), the HTTP/2 settings and pseudo-header
order, the client hints and the order of the headers all say which browser and
which version made the connection, and Python's TLS stack says "Python" in every
one of them. An upstream that looks at both sees a Chrome User-Agent on a
handshake Chrome never makes.

``browser_client(user_agent)`` returns an ordinary ``httpx.AsyncClient`` whose
transport makes the connection with curl-impersonate, through ``curl_cffi``
(install ``scroll-kit[browser]``). The handshake is that of the newest Chrome
build curl-impersonate knows that is not newer than the User-Agent's version;
the client hints and header order are derived from the User-Agent itself, so
the three agree. Cookies, redirects, timeouts and retries stay httpx's, and
everything written against ``httpx.AsyncClient`` works unchanged.

Chromium browsers only: the User-Agent has to carry ``Chrome/<version>``.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from typing import Any

import httpx

__all__ = ["BrowserTransport", "browser_client", "browser_headers", "chrome_major", "client_hints",
           "impersonation_target"]

_CHROME = re.compile(r"\bChrome/(\d+)\.")

#: The order Chrome writes a navigation request's headers in. Anything else a
#: caller adds follows, in the order it was given.
HEADER_ORDER = (
    "content-length", "cache-control", "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform", "origin",
    "content-type", "upgrade-insecure-requests", "user-agent", "accept", "sec-fetch-site", "sec-fetch-mode",
    "sec-fetch-user", "sec-fetch-dest", "referer", "accept-encoding", "accept-language", "cookie", "priority",
)
#: Set by the connection itself; a copy from httpx would be wrong or doubled.
_HOP = frozenset({"host", "connection", "content-length", "transfer-encoding", "keep-alive", "proxy-connection"})

_GREASE_CHARS = (" ", "(", ":", "-", ".", "/", ")", ";", "=", "?", "_")
_GREASE_VERSIONS = ("8", "99", "24")
_ORDERS = {2: ((0, 1), (1, 0)),
           3: ((0, 1, 2), (0, 2, 1), (1, 0, 2), (1, 2, 0), (2, 0, 1), (2, 1, 0))}


def chrome_major(user_agent: str) -> int:
    m = _CHROME.search(user_agent)
    if not m:
        raise ValueError(f"not a Chromium User-Agent (no Chrome/<version>): {user_agent!r}")
    return int(m.group(1))


def _platform(user_agent: str) -> str:
    if "Macintosh" in user_agent:
        return "macOS"
    if "Windows" in user_agent:
        return "Windows"
    if "Android" in user_agent:
        return "Android"
    return "Linux"


def client_hints(user_agent: str, brands: tuple[str, ...] = ("Chromium",)) -> dict[str, str]:
    """``sec-ch-ua*`` as Chromium of that version writes them.

    The brand list is the given brands plus one deliberately odd entry, and both
    the odd entry and the order of the list are functions of the major version
    (Chromium's GetGreasedUserAgentBrandVersion). ``brands`` is ("Chromium",)
    for a Chromium build and ("Chromium", "Google Chrome") for Chrome itself.
    """
    major = chrome_major(user_agent)
    grease = f"Not{_GREASE_CHARS[major % 11]}A{_GREASE_CHARS[(major + 1) % 11]}Brand"
    entries = [(grease, _GREASE_VERSIONS[major % 3]), *((b, str(major)) for b in brands)]
    orders = _ORDERS.get(len(entries))
    if orders is None:
        raise ValueError("client hints take one or two brands")
    order = orders[major % len(orders)]
    placed: list[tuple[str, str]] = [("", "")] * len(entries)
    for i, entry in enumerate(entries):
        placed[order[i]] = entry
    return {
        "sec-ch-ua": ", ".join(f'"{name}";v="{version}"' for name, version in placed),
        "sec-ch-ua-mobile": "?1" if "Mobile" in user_agent else "?0",
        "sec-ch-ua-platform": f'"{_platform(user_agent)}"',
    }


def browser_headers(user_agent: str, *, brands: tuple[str, ...] = ("Chromium",),
                    accept_language: str = "en-US,en;q=0.9") -> dict[str, str]:
    """What Chrome sends with a page it was told to open."""
    return {
        **client_hints(user_agent, brands),
        "upgrade-insecure-requests": "1",
        "user-agent": user_agent,
        "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,"
                  "application/signed-exchange;v=b3;q=0.7",
        "sec-fetch-site": "none",
        "sec-fetch-mode": "navigate",
        "sec-fetch-user": "?1",
        "sec-fetch-dest": "document",
        "accept-encoding": "gzip, deflate, br, zstd",
        "accept-language": accept_language,
        "priority": "u=0, i",
    }


def impersonation_target(user_agent: str, available: list[str] | None = None) -> str:
    """The curl-impersonate build whose handshake to use for this User-Agent.

    The newest desktop Chrome target that is not newer than the User-Agent's
    version, in its macOS variant when there is one and the User-Agent is a
    Mac's. A handshake changes far less often than the version number, so the
    nearest older build is normally the same handshake.
    """
    if available is None:
        from curl_cffi.requests.impersonate import BrowserType

        available = [b.value for b in BrowserType]
    major = chrome_major(user_agent)
    mac = "Macintosh" in user_agent
    found: dict[int, dict[bool, str]] = {}
    for name in available:
        m = re.fullmatch(r"chrome(\d+)(_macos)?", name)
        if m:
            found.setdefault(int(m.group(1)), {})[bool(m.group(2))] = name
    if not found:
        raise ValueError("curl_cffi offers no Chrome target")
    older = [v for v in found if v <= major]
    version = max(older) if older else min(found)
    variants = found[version]
    return variants.get(mac) or variants.get(False) or variants[True]


class _Body(httpx.AsyncByteStream):
    def __init__(self, response: Any):
        self._response = response

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._response.aiter_content():
            yield chunk

    async def aclose(self) -> None:
        await self._response.aclose()


class BrowserTransport(httpx.AsyncBaseTransport):
    """Carries httpx requests over curl-impersonate, as one Chrome build."""

    def __init__(self, target: str, *, proxy: str | None = None, verify: bool = True):
        try:
            from curl_cffi.requests import AsyncSession
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError("a browser client needs curl_cffi: install scroll-kit[browser]") from exc
        self.target = target
        self.proxy = proxy
        self.verify = verify
        self._session = AsyncSession()

    @staticmethod
    def ordered(headers: httpx.Headers) -> list[tuple[str, str]]:
        """The request's headers in Chrome's order, without the ones the connection writes."""
        given = [(k.lower(), v) for k, v in headers.multi_items() if k.lower() not in _HOP]
        rank = {name: i for i, name in enumerate(HEADER_ORDER)}
        known = sorted((kv for kv in given if kv[0] in rank), key=lambda kv: rank[kv[0]])
        return known + [kv for kv in given if kv[0] not in rank]

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        from curl_cffi import CurlError
        from curl_cffi.requests import exceptions as cx

        body = await request.aread()
        t = request.extensions.get("timeout") or {}
        timeout = (t.get("connect") or 30.0, t.get("read") or 30.0)
        try:
            resp = await self._session.request(
                request.method, str(request.url), headers=self.ordered(request.headers), data=body or None,
                impersonate=self.target, default_headers=False, allow_redirects=False, discard_cookies=True,
                stream=True, timeout=timeout, proxy=self.proxy, verify=self.verify,
            )
        except cx.Timeout as exc:
            raise httpx.ReadTimeout(str(exc), request=request) from exc
        except (cx.ConnectionError, cx.ProxyError, cx.SSLError, cx.DNSError) as exc:
            raise httpx.ConnectError(str(exc), request=request) from exc
        except (cx.RequestException, CurlError) as exc:
            raise httpx.ReadError(str(exc), request=request) from exc
        # curl has already undone the content coding; httpx must not try again.
        headers = [(k, v) for k, v in resp.headers.multi_items()
                   if k.lower() not in ("content-encoding", "content-length")]
        version = {2: b"HTTP/2", 3: b"HTTP/3"}.get(getattr(resp, "http_version", 0), b"HTTP/1.1")
        return httpx.Response(resp.status_code, headers=headers, stream=_Body(resp),
                              extensions={"http_version": version}, request=request)

    async def aclose(self) -> None:
        await self._session.close()


def browser_client(
    user_agent: str,
    *,
    brands: tuple[str, ...] = ("Chromium",),
    accept_language: str = "en-US,en;q=0.9",
    timeout: float = 30.0,
    connect: float = 10.0,
    proxy: str | None = None,
    follow_redirects: bool = True,
    headers: dict[str, str] | None = None,
) -> httpx.AsyncClient:
    """An AsyncClient that presents as the Chromium browser ``user_agent`` names, on every layer.

    ``headers`` replaces or adds default headers, for what differs between
    builds of one version (a build with JPEG XL on lists image/jxl in ``accept``).
    """
    return httpx.AsyncClient(
        headers={**browser_headers(user_agent, brands=brands, accept_language=accept_language),
                 **{k.lower(): v for k, v in (headers or {}).items()}},
        transport=BrowserTransport(impersonation_target(user_agent), proxy=proxy),
        timeout=httpx.Timeout(timeout, connect=connect),
        follow_redirects=follow_redirects,
    )
