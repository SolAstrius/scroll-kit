# SPDX-License-Identifier: Apache-2.0
"""Tools for talking to upstreams politely and surviving them. All opt-in."""

from .breaker import HostHealth, HostPool
from .browser import BrowserTransport, browser_client, browser_headers, impersonation_target
from .flaresolverr import FlareSolverr, Solution
from .gate import OutboundGate
from .http import backoff_delay, client, request, user_agent

__all__ = [
    "BrowserTransport", "browser_client", "browser_headers", "impersonation_target",
    "FlareSolverr", "HostHealth", "HostPool", "OutboundGate", "Solution",
    "backoff_delay", "client", "request", "user_agent",
]
