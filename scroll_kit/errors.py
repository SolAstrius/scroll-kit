# SPDX-License-Identifier: Apache-2.0
"""Errors that know their own HTTP answer.

Every service used to map its own exceptions to status codes with an isinstance
ladder, and the ladders disagreed. Here the status and the RFC 2483 error
category are properties of the error, and one handler in ``app`` renders all of
them in the shape the gateway already reads::

    {"detail": {"error": "<code>", "detail": "<text>", "urn": "<urn>", ...}}
"""

from __future__ import annotations

from typing import Any


class ScrollError(Exception):
    status: int = 500
    code: str = "internal_error"

    def __init__(
        self,
        detail: str = "",
        *,
        urn: str | None = None,
        status: int | None = None,
        code: str | None = None,
        retry_after: float | None = None,
        **extra: Any,
    ):
        super().__init__(detail or self.code)
        self.detail = detail or self.code
        self.urn = urn
        if status is not None:
            self.status = status
        if code is not None:
            self.code = code
        self.retry_after = retry_after
        self.extra = extra

    def body(self) -> dict[str, Any]:
        out: dict[str, Any] = {"error": self.code, "detail": self.detail}
        if self.urn:
            out["urn"] = self.urn
        if self.retry_after is not None:
            out["retry_after"] = round(self.retry_after, 1)
        out.update({k: v for k, v in self.extra.items() if v is not None})
        return out


class Malformed(ScrollError):
    """The identifier cannot be parsed."""

    status, code = 400, "malformed_uri"


class WrongResolver(ScrollError):
    """A valid URN in a namespace this service does not own. The gateway routes on it."""

    status, code = 421, "wrong_resolver"


class NotFound(ScrollError):
    status, code = 404, "not_found"


class NotSupported(ScrollError):
    """The service has no such capability (search, children, a format)."""

    status, code = 404, "not_supported"


class Conflict(ScrollError):
    """Well-formed, but not something this route can answer (a BCP number is a set, not a file)."""

    status, code = 409, "conflict"


class Gone(ScrollError):
    status, code = 410, "gone"


class AccessDenied(ScrollError):
    status, code = 403, "access_denied"


class QuotaExceeded(ScrollError):
    status, code = 429, "quota_exceeded"


class Upstream(ScrollError):
    """The upstream failed or answered something unusable."""

    status, code = 502, "upstream_error"


class Unavailable(ScrollError):
    status, code = 503, "unavailable"


class Throttled(Unavailable):
    """Refused by our own pacing, not by the upstream. Carries when to come back."""

    code = "throttled"

    def __init__(self, detail: str = "", *, retry_after: float = 1.0, **kw: Any):
        super().__init__(detail, retry_after=max(0.1, retry_after), **kw)


class Pending(Exception):
    """A fetch still running after the synchronous budget; rendered as 202."""

    def __init__(self, job: Any, urn: str):
        super().__init__(f"fetch of {urn} in progress ({job.id})")
        self.job = job
        self.urn = urn
