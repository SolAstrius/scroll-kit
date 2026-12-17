# SPDX-License-Identifier: Apache-2.0
"""``serve(resolver)``: the HTTP surface every source service shares.

    GET  /health                    status, outbox and job counters
    GET  /manifest                  namespaces, formats, capabilities, versions
    GET  /search                    when the resolver implements search
    POST /download/{id}             fetch if needed; link + summary
    GET  /jobs/{job_id}             a background fetch or maintenance pass
    GET  /download/jobs/{job_id}    the same, under the path mcp-gateway polls
    POST /maintenance/{task}        rebuild | verify, as a job
    GET  /urn/{id}/urls             I2Ls: every held form
    GET  /urn/{id}/resource         I2R: the bytes (redirect past stream_limit)
    GET  /urn/{id}/metadata         I2C
    GET  /urn/{id}/canonical        I2N
    GET  /urn/{id}/info             record, identifiers, relations, files, extra
    GET  /urn/{id}/children         when the resolver implements children
    GET  /urn/{id}                  I2L

Suffix routes are registered before the catch-all, because ``{id:path}`` is
greedy. Resolver routes (``Resolver.routes``) go in between. Every suffix is
lowercase; native names are not, which is what keeps /urn/urn:x:Foo/urls from
being read as the name "Foo/urls".
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import APIRouter, FastAPI, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse

from . import telemetry
from .errors import NotSupported, Pending, ScrollError
from .jobs import DONE, ERROR
from .records import Held
from .resolver import Resolver, content_type_for

log = logging.getLogger("scroll_kit.app")


def _held_body(resolver: Resolver, held: Held, fmt: str | None = None) -> dict[str, Any]:
    url, fmt = resolver.link(held, fmt or held.wanted)
    return {**held.summary(), "url": url, "format": fmt, "formats": sorted(held.objects)}


def serve(resolver: Resolver) -> FastAPI:
    s = resolver.settings
    telemetry.init(resolver.service, resolver.version, s.otel_endpoint)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await resolver.start()
        flusher = asyncio.create_task(resolver.library.run_flusher(s.outbox_interval_s))
        log.info("%s %s up: %s", resolver.service, resolver.version, ", ".join(resolver.capabilities()))
        try:
            yield
        finally:
            flusher.cancel()
            with contextlib.suppress(BaseException):
                await flusher
            await resolver.stop()

    app = FastAPI(title=resolver.service, version=resolver.version, lifespan=lifespan)
    app.state.resolver = resolver
    telemetry.instrument(app)

    @app.exception_handler(ScrollError)
    async def _scroll_error(request: Request, exc: ScrollError) -> JSONResponse:
        headers = {"Retry-After": str(max(1, int(exc.retry_after)))} if exc.retry_after else None
        if exc.status >= 500:
            log.warning("%s %s: %s", request.method, request.url.path, exc.detail)
        return JSONResponse(status_code=exc.status, content={"detail": exc.body()}, headers=headers)

    @app.exception_handler(Pending)
    async def _pending(request: Request, exc: Pending) -> JSONResponse:
        return JSONResponse(status_code=202, content={"status": "fetching", "urn": exc.urn, **exc.job.as_dict()},
                            headers={"Retry-After": "5"})

    @app.exception_handler(httpx.HTTPError)
    async def _upstream(request: Request, exc: httpx.HTTPError) -> JSONResponse:
        log.warning("upstream error on %s: %s", request.url.path, exc)
        return JSONResponse(status_code=502, content={"detail": {
            "error": "upstream_error", "detail": f"upstream request failed: {type(exc).__name__}: {exc}"[:300]}})

    r = APIRouter()

    @r.api_route("/health", methods=["GET", "HEAD"])
    @r.api_route("/healthz", methods=["GET", "HEAD"], include_in_schema=False)
    async def health() -> dict[str, Any]:
        lib = resolver.library.stats() if resolver.library else {}
        return {"status": "ok", "service": resolver.service, "version": resolver.version,
                "outbox": lib, "jobs": resolver.jobs.stats(), **resolver.health_extra()}

    @r.get("/manifest")
    async def manifest() -> dict[str, Any]:
        return resolver.manifest()

    # Registered whatever the capabilities, so an unsupported one answers
    # not_supported instead of falling through to the catch-all as a bad name.
    @r.get("/search")
    async def search(request: Request, q: str = "", limit: int = Query(20, ge=1, le=200)) -> dict[str, Any]:
        params = {k: v for k, v in request.query_params.items() if k not in ("q", "limit")}
        page = await resolver.search(q, limit=limit, params=params)
        out: dict[str, Any] = {"results": page.results, "query": q,
                               "total": page.total if page.total is not None else len(page.results)}
        if page.notice:
            out["notice"] = page.notice
        return out

    @r.post("/download/{id:path}")
    async def download(id: str, refresh: bool = False, format: str | None = None) -> dict[str, Any]:
        urn = resolver.parse(id)
        fmt = resolver.form_for(urn, format)
        held = await resolver.resolve(urn, refresh=refresh, fmt=fmt)
        return _held_body(resolver, held, fmt)

    # The second path is the one mcp-gateway already polls for its native
    # sources, so a kit service needs only to be listed there. A finished fetch
    # carries the link at the top level as well as under "result", which is
    # where that poll reads it.
    @r.get("/jobs/{job_id}")
    @r.get("/download/jobs/{job_id}", include_in_schema=False)
    async def job(job_id: str) -> JSONResponse:
        j = resolver.jobs.get(job_id)
        if j is None:
            raise ScrollError(f"unknown or expired job {job_id}", status=404, code="not_found")
        if j.status == ERROR:
            exc = j.exc
            if isinstance(exc, ScrollError):
                return JSONResponse(status_code=exc.status, content={"detail": exc.body(), **j.as_dict()})
            return JSONResponse(status_code=500, content=j.as_dict())
        if j.status == DONE:
            body: dict[str, Any] = j.as_dict()
            if isinstance(j.result, Held):
                held_body = _held_body(resolver, j.result)
                body = {**held_body, **body, "result": held_body}
            elif hasattr(j.result, "as_dict"):
                body["result"] = j.result.as_dict()
            return JSONResponse(status_code=200, content=body)
        return JSONResponse(status_code=202, content=j.as_dict(), headers={"Retry-After": "5"})

    @r.post("/maintenance/{task}", status_code=202)
    async def maintenance(task: str, force: bool = False, limit: int | None = Query(None, ge=1),
                          concurrency: int | None = Query(None, ge=1, le=32)) -> dict[str, Any]:
        if task == "rebuild":
            work = lambda p: resolver.rebuild(force=force, limit=limit, progress=p, concurrency=concurrency)  # noqa: E731
        elif task == "verify":
            work = lambda p: resolver.verify(limit=limit, progress=p, concurrency=concurrency)  # noqa: E731
        else:
            raise NotSupported(f"no maintenance task {task!r}; rebuild or verify")
        resolver.meta_prefix()  # refuse now rather than inside the job
        return resolver.jobs.submit(f"maintenance:{task}", work).as_dict()

    resolver.routes(r)

    @r.api_route("/urn/{id:path}/urls", methods=["GET", "HEAD"])
    async def i2ls(id: str) -> dict[str, Any]:
        held = await resolver.resolve(resolver.parse(id))
        return {"urn": held.urn, "urls": [resolver.link(held, f)[0] for f in sorted(held.objects)],
                "formats": sorted(held.objects)}

    @r.api_route("/urn/{id:path}/resource", methods=["GET", "HEAD"], response_model=None)
    async def i2r(id: str, format: str | None = None) -> StreamingResponse | RedirectResponse:
        urn = resolver.parse(id)
        fmt = resolver.form_for(urn, format)
        held = await resolver.resolve(urn, fmt=fmt)
        url, fmt = resolver.link(held, fmt)
        key = held.objects[fmt]
        info = await resolver.store.head(key)
        if info is None or info.size > resolver.stream_limit:
            return RedirectResponse(url, status_code=302)
        ext = key.rsplit(".", 1)[-1]
        name = resolver.parse(held.urn).filename(ext)
        return StreamingResponse(resolver.store.chunks(key), media_type=info.content_type or content_type_for(ext),
                                 headers={"Content-Disposition": f'attachment; filename="{name}"',
                                          "Content-Length": str(info.size), "X-URN": held.urn})

    @r.api_route("/urn/{id:path}/metadata", methods=["GET", "HEAD"])
    async def i2c(id: str) -> dict[str, Any]:
        held = await resolver.resolve(resolver.parse(id))
        return {**held.summary(), "content_type": content_type_for(held.format)}

    @r.api_route("/urn/{id:path}/canonical", methods=["GET", "HEAD"])
    async def i2n(id: str) -> dict[str, Any]:
        urn = await resolver.canonicalize(resolver.parse(id))
        return {"input_urn": id, "canonical_urn": urn.canonical()}

    @r.api_route("/urn/{id:path}/info", methods=["GET", "HEAD"])
    async def info(id: str, refresh: bool = False) -> dict[str, Any]:
        held = await resolver.resolve(resolver.parse(id), refresh=refresh)
        return {
            **held.summary(),
            "record": held.record.model_dump(mode="json", exclude_none=True),
            "identifiers": [i.model_dump() for i in held.identifiers],
            "relations": [x.model_dump(mode="json", exclude_none=True) for x in held.relations],
            "files": [f.model_dump(mode="json", exclude_none=True) for f in held.files],
            "formats": sorted(held.objects),
            "fetched_at": held.fetched_at.isoformat(),
            "meta_version": held.meta_version,
            "extra": held.extra,
        }

    @r.api_route("/urn/{id:path}/children", methods=["GET", "HEAD"])
    async def children(id: str, limit: int = Query(50, ge=1, le=500),
                       offset: int = Query(0, ge=0)) -> dict[str, Any]:
        urn = await resolver.canonicalize(resolver.parse(id))
        page = await resolver.children(urn, limit=limit, offset=offset)
        return {"urn": urn.canonical(), "total": page.total, "limit": limit, "offset": offset,
                "children": page.children}

    @r.api_route("/urn/{id:path}", methods=["GET", "HEAD"], response_model=None)
    async def i2l(id: str, redirect: bool = False, format: str | None = None,
                  refresh: bool = False) -> dict[str, Any] | RedirectResponse:
        urn = resolver.parse(id)
        fmt = resolver.form_for(urn, format)
        held = await resolver.resolve(urn, refresh=refresh, fmt=fmt)
        body = _held_body(resolver, held, fmt)
        if redirect:
            return RedirectResponse(body["url"], status_code=302)
        return body

    app.include_router(r)
    return app


def run(resolver: Resolver) -> None:
    """Serve with uvicorn on the configured host and port."""
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    uvicorn.run(serve(resolver), host=resolver.settings.host, port=resolver.settings.port, log_level="info")
