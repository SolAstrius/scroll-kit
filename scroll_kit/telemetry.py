# SPDX-License-Identifier: Apache-2.0
"""Spans with the same names and attributes in every service.

``span("scroll.fetch", **attrs)`` works with or without OpenTelemetry installed;
without it, or without an endpoint configured, it costs nothing. The attribute
names are the fleet's shared vocabulary, so one dashboard reads every source:

    scroll.service  scroll.nid  scroll.urn  scroll.cache (hit|miss|stale|rebuilt|expired)
    scroll.format   scroll.bytes  scroll.upstream_host  scroll.error_code
"""

from __future__ import annotations

import contextlib
import logging
import os
from collections.abc import Iterator
from typing import Any

log = logging.getLogger("scroll_kit.telemetry")

try:
    from opentelemetry import trace as _trace

    _tracer = _trace.get_tracer("scroll_kit")
except ImportError:  # pragma: no cover - depends on the extra
    _trace = None
    _tracer = None


class _Span:
    def __init__(self, inner: Any = None):
        self._inner = inner

    def set(self, key: str, value: Any) -> None:
        if self._inner is not None and value is not None:
            self._inner.set_attribute(key, value)

    def event(self, name: str, **attrs: Any) -> None:
        if self._inner is not None:
            self._inner.add_event(name, {k: v for k, v in attrs.items() if v is not None})

    def error(self, exc: BaseException, code: str | None = None) -> None:
        if self._inner is not None:
            self._inner.record_exception(exc)
            self._inner.set_status(_trace.Status(_trace.StatusCode.ERROR, str(exc)[:200]))
            if code:
                self._inner.set_attribute("scroll.error_code", code)


@contextlib.contextmanager
def span(name: str, **attrs: Any) -> Iterator[_Span]:
    if _tracer is None:
        yield _Span()
        return
    with _tracer.start_as_current_span(name, attributes={k: v for k, v in attrs.items() if v is not None}) as s:
        yield _Span(s)


def init(service: str, version: str, endpoint: str | None) -> bool:
    """Export spans and logs to an OTLP collector. False when not configured or not installed."""
    if not endpoint:
        return False
    try:
        from opentelemetry.exporter.otlp.proto.grpc._log_exporter import OTLPLogExporter
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
        from opentelemetry.instrumentation.botocore import BotocoreInstrumentor
        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
        from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
        from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError:
        log.warning("otel_endpoint is set but scroll-kit[otel] is not installed; no telemetry")
        return False

    env = {"k8s.pod.name": "K8S_POD_NAME", "k8s.namespace.name": "K8S_NAMESPACE", "k8s.node.name": "K8S_NODE_NAME"}
    resource = Resource.create({"service.name": service, "service.version": version,
                                **{a: os.environ[e] for a, e in env.items() if e in os.environ}})
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, insecure=True)))
    _trace.set_tracer_provider(provider)
    HTTPXClientInstrumentor().instrument()
    BotocoreInstrumentor().instrument()

    # Spans carry status codes; why an upstream refused is only ever in the logs.
    logs = LoggerProvider(resource=resource)
    logs.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter(endpoint=endpoint, insecure=True)))
    logging.getLogger().addHandler(LoggingHandler(level=logging.INFO, logger_provider=logs))
    for noisy in ("opentelemetry", "httpx", "httpcore", "botocore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    global _tracer
    _tracer = _trace.get_tracer("scroll_kit")
    return True


def instrument(app: Any) -> None:
    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    except ImportError:
        return
    FastAPIInstrumentor.instrument_app(app)
