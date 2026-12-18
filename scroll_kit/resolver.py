# SPDX-License-Identifier: Apache-2.0
"""The resolver: what a source service is, as one class.

A service subclasses ``Resolver`` and supplies what only it knows -- how to
parse its names and how to fetch from its upstream. Everything every service
used to write for itself is here, once:

* the cache: a held, fresh copy is served without asking the upstream;
* storage: raw bytes, text, content and extra forms under keys derived from the
  URN's stem, with digests computed on the way in;
* the record of what is held (``meta/<stem>.json``), versioned by
  ``meta_version`` so a parser change re-derives held copies from their bytes
  through ``describe`` instead of refetching them;
* expiry (``ttl_s``) with a stale copy served when the refetch fails;
* re-pinning: an asked spelling that turns out to be another name is recorded
  as an alias of the canonical one;
* ingest: record, identifiers, relations and file digests go to library-svc
  (queued in the outbox when it is unreachable);
* singleflight per URN, and background jobs when ``sync_timeout`` is set;
* maintenance over everything held: ``rebuild`` and ``verify``.

Subclass hooks, all optional except ``fetch``::

    parse(raw) -> U                         default: urn_type.parse
    canonicalize(urn) -> U                  default: the alias learned for this spelling
    fetch(urn, progress) -> Fetched         the upstream
    describe(urn, meta) -> Fetched | None   re-derive from held bytes, no network
    urn_from_meta(key, meta) -> U | None    for meta written before the kit
    search(q, limit=, params=) -> SearchPage
    form_for(urn, asked) -> str | None      which format a request wants (default: ?format=)
    fetch_form(urn, held, fmt, progress)    another format of a held copy, on demand
    children(urn, limit=, offset=) -> ChildrenPage
    routes(router)                          extra routes, registered before the catch-all
    start() / stop()                        own clients; call super()
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Generic, TypeVar

import httpx

from . import registry, telemetry
from .errors import Malformed, NotSupported, ScrollError, Upstream, WrongResolver
from .jobs import DONE, ERROR, Jobs, Progress
from .library import Library
from .records import FileRef, Held, Identifier, Ingest, Record, Relation
from .settings import KitSettings
from .store import Digests, Missing, S3Store, Store
from .upstream.http import client as http_client
from .urn import RegistryUrn, Urn

if TYPE_CHECKING:
    from fastapi import APIRouter

log = logging.getLogger("scroll_kit.resolver")

U = TypeVar("U", bound=Urn)

CONTENT_TYPES = {
    "pdf": "application/pdf", "epub": "application/epub+zip", "djvu": "image/vnd.djvu",
    "txt": "text/plain; charset=utf-8", "html": "text/html; charset=utf-8", "xml": "application/xml",
    "json": "application/json", "fb2": "application/x-fictionbook+xml", "mobi": "application/x-mobipocket-ebook",
    "png": "image/png", "jpg": "image/jpeg", "tif": "image/tiff", "zip": "application/zip",
}


def content_type_for(fmt: str) -> str:
    return CONTENT_TYPES.get(fmt.lower(), "application/octet-stream")


@dataclass
class Extra:
    """A further form of the thing, stored at ``<name>/<stem>.<ext>``.

    ``data`` is bytes, a file on disk, or None when the object is already at its
    key (written through a spool, or held from before and only re-described);
    ``stored`` then carries its digests if they are known. ``raw`` is for
    another format of the primary object itself, which lives beside it at
    ``raw/<stem>.<ext>`` rather than under a directory of its own name.
    """

    data: bytes | Path | None
    ext: str
    content_type: str | None = None
    raw: bool = False
    stored: Digests | None = None


@dataclass
class Fetched(Generic[U]):
    """What ``fetch`` or ``describe`` hands back.

    ``body`` is the primary object: bytes, a file on disk, or None when the
    resolver already wrote it to ``urn.raw_key(format)`` (through ``spool`` for a
    large file -- pass the spool's digests as ``stored`` if it has them -- or
    because ``describe`` is re-reading bytes that are already held).
    """

    record: Record
    format: str
    body: bytes | Path | None = None
    stored: Digests | None = None
    content_type: str | None = None
    #: Plain text for text/<stem>.txt, when the service extracts it itself.
    text: str | None = None
    #: Sections for content/<stem>.json, in the shape reader-svc reads.
    content: dict[str, Any] | None = None
    extras: dict[str, Extra] = field(default_factory=dict)
    identifiers: list[Identifier] = field(default_factory=list)
    relations: list[Relation] = field(default_factory=list)
    #: The canonical name, when the upstream says the asked one is another spelling.
    urn: U | None = None
    #: Service-specific facts kept in meta and reported by /info.
    info: dict[str, Any] = field(default_factory=dict)


@dataclass
class SearchPage:
    results: list[dict[str, Any]]
    total: int | None = None
    notice: str | None = None


@dataclass
class ChildrenPage:
    children: list[dict[str, Any]]
    total: int


@dataclass
class Report:
    """What a maintenance pass did."""

    task: str
    counts: dict[str, int] = field(default_factory=dict)
    problems: list[dict[str, Any]] = field(default_factory=list)

    def bump(self, what: str, n: int = 1) -> None:
        self.counts[what] = self.counts.get(what, 0) + n

    def problem(self, **detail: Any) -> None:
        if len(self.problems) < 200:
            self.problems.append(detail)

    def as_dict(self) -> dict[str, Any]:
        return {"task": self.task, "counts": self.counts, "problems": self.problems}


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class Resolver(Generic[U]):
    #: The URN class; a RegistryUrn subclass for a registry-described source.
    urn_type: ClassVar[type[Urn]]
    #: Service name, e.g. "sefaria-dl".
    service: ClassVar[str]
    #: ``books.source`` value.
    source: ClassVar[str]
    version: ClassVar[str] = "0.1.0"
    #: Formats this service can hold, for the manifest.
    formats: ClassVar[tuple[str, ...]] = ()
    #: Bump when fetch/describe start deriving something new.
    meta_version: ClassVar[int] = 1
    #: Seconds a held copy is fresh; None for things that never change.
    ttl_s: ClassVar[float | None] = None
    #: Seconds a request waits before answering 202 with a job; None fetches inline.
    sync_timeout: ClassVar[float | None] = None
    #: Remember asked spellings that turned out to be another name.
    remember_aliases: ClassVar[bool] = False
    #: /resource streams objects up to this size and redirects to a link beyond it.
    stream_limit: ClassVar[int] = 32 * 1024 * 1024
    #: Where meta objects live, for maintenance passes; derived from the registry when None.
    stem_prefix: ClassVar[str | None] = None
    settings_type: ClassVar[type[KitSettings]] = KitSettings

    def __init__(
        self,
        settings: KitSettings | None = None,
        *,
        store: Store | None = None,
        library: Library | None = None,
        http: httpx.AsyncClient | None = None,
    ):
        self.settings = settings or self.settings_type()
        self.store: Store = store  # type: ignore[assignment]  -- set in start() when None
        self.library: Library = library  # type: ignore[assignment]
        self.http: httpx.AsyncClient = http  # type: ignore[assignment]
        #: A client that presents as the browser of ``settings.browser_user_agent``; None when that is unset.
        self.browser: httpx.AsyncClient | None = None
        self.jobs = Jobs(self.settings.max_concurrent_fetches, self.settings.job_retention_s)
        self._owned: list[Any] = []
        self._locks: dict[str, asyncio.Lock] = {}

    # =========================================================================
    # lifecycle
    # =========================================================================

    async def start(self) -> None:
        s = self.settings
        if self.store is None:
            self.store = S3Store.from_settings(s)
            self._owned.append(self.store)
        if self.library is None:
            self.library = Library(s.library_url, service=self.service, store=self.store,
                                   token=s.library_token, outbox_prefix=s.outbox_prefix)
            self._owned.append(self.library)
        if self.http is None:
            self.http = http_client(self.service, self.version, s.contact)
            self._owned.append(self.http)
        if self.browser is None and s.browser_user_agent:
            from .upstream.browser import browser_client

            brands = tuple(b.strip() for b in s.browser_brands.split(",") if b.strip())
            self.browser = browser_client(s.browser_user_agent, brands=brands, headers=s.browser_headers)
            self._owned.append(self.browser)

    async def stop(self) -> None:
        await self.jobs.shutdown()
        for obj in reversed(self._owned):
            with contextlib.suppress(Exception):
                await obj.aclose()
            if obj is self.browser:
                self.browser = None
        self._owned.clear()

    # =========================================================================
    # hooks
    # =========================================================================

    def parse(self, raw: str) -> U:
        return self.urn_type.parse(raw)  # type: ignore[return-value]

    async def canonicalize(self, urn: U) -> U:
        if not self.remember_aliases:
            return urn
        known = await self.store.get_json(urn.alias_key())
        if known and known.get("canonical") and known["canonical"] != urn.canonical():
            try:
                return self.parse(known["canonical"])
            except ScrollError:
                log.warning("alias for %s points at unparseable %r", urn, known["canonical"])
        return urn

    async def fetch(self, urn: U, progress: Progress) -> Fetched[U]:
        raise NotImplementedError

    async def describe(self, urn: U, meta: dict[str, Any] | None) -> Fetched[U] | None:
        """Re-derive from held bytes without the network; None means refetch."""
        return None

    def urn_from_meta(self, key: str, meta: dict[str, Any]) -> U | None:
        raw = meta.get("urn")
        if not raw:
            return None
        try:
            return self.parse(raw)
        except ScrollError:
            return None

    async def search(self, q: str, *, limit: int, params: dict[str, str]) -> SearchPage:
        raise NotSupported(f"{self.service} has no search")

    def form_for(self, urn: U, asked: str | None) -> str | None:
        """The format a request wants: its ?format=, unless the resolver reads more (an r-component)."""
        return asked

    async def fetch_form(self, urn: U, held: Held, fmt: str, progress: Progress) -> Extra | None:
        """Another format of a held copy, fetched when asked for; None when the source has none."""
        return None

    async def children(self, urn: U, *, limit: int, offset: int) -> ChildrenPage:
        raise NotSupported(f"{self.service} has no children for {urn}")

    def routes(self, router: APIRouter) -> None:
        """Add service-specific routes. Called before the /urn/{id} catch-all."""

    def manifest_extra(self) -> dict[str, Any]:
        return {}

    def health_extra(self) -> dict[str, Any]:
        return {}

    # =========================================================================
    # capabilities
    # =========================================================================

    def _overrides(self, name: str) -> bool:
        return getattr(type(self), name) is not getattr(Resolver, name)

    def capabilities(self) -> list[str]:
        caps = ["resolve", "info", "maintenance"]
        if self._overrides("search"):
            caps.append("search")
        if self._overrides("children"):
            caps.append("children")
        if self._overrides("describe"):
            caps.append("rebuild")
        if self._overrides("fetch_form"):
            caps.append("formats_on_demand")
        if self.sync_timeout is not None:
            caps.append("jobs")
        return caps

    def namespaces(self) -> list[str]:
        return [self.urn_type.nid, *self.urn_type.aliases]

    def manifest(self) -> dict[str, Any]:
        from . import __version__

        return {
            "service": self.service,
            "version": self.version,
            "kit": __version__,
            "contract": {"resolver": "scroll-resolver/1", "ingest": "scroll-ingest/1"},
            "namespaces": self.namespaces(),
            "source": self.source,
            "formats": list(self.formats),
            "capabilities": self.capabilities(),
            "meta_version": self.meta_version,
            "ttl_s": self.ttl_s,
            **self.manifest_extra(),
        }

    # =========================================================================
    # the cache
    # =========================================================================

    def _state(self, meta: Any) -> tuple[Held | None, str]:
        """(held, state); state is missing | legacy | outdated | expired | fresh."""
        if not isinstance(meta, dict):
            return None, "missing"
        if meta.get("kit") != 1:
            return None, "legacy"
        try:
            held = Held.from_meta(meta)
        except Exception as exc:  # noqa: BLE001 -- unreadable meta refetches
            log.warning("unreadable kit meta for %s: %s", meta.get("urn"), exc)
            return None, "legacy"
        if held.meta_version != self.meta_version:
            return held, "outdated"
        age = (_now() - held.fetched_at).total_seconds()
        if self.ttl_s is not None and age >= self.ttl_s:
            return held, "expired"
        return held, "fresh"

    async def cached(self, urn: U) -> Held | None:
        """A fresh held copy, or None. Never touches the upstream."""
        urn = await self.canonicalize(urn)
        held, state = self._state(await self.store.get_json(urn.meta_key()))
        return held if state == "fresh" else None

    async def ensure(self, urn: U, *, refresh: bool = False, progress: Progress | None = None,
                     fmt: str | None = None) -> Held:
        """A held copy of ``urn``, fetching it if there is no usable one.

        ``fmt`` names a format the caller wants; one the copy lacks is fetched
        through ``fetch_form`` and added to it, under the same lock.
        """
        progress = progress or Progress()
        urn = await self.canonicalize(urn)
        name = urn.canonical()
        async with self._urn_lock(name):
            held = await self._ensure_locked(urn, name, refresh, progress)
            if fmt:
                held.wanted = fmt.lower()
                if held.wanted not in held.objects and self._overrides("fetch_form"):
                    held = await self._add_form(held, held.wanted, progress)
            return held

    @contextlib.asynccontextmanager
    async def _urn_lock(self, name: str):
        """One writer per URN: live fetches and maintenance passes take the same lock."""
        lock = self._locks.setdefault(name, asyncio.Lock())
        try:
            async with lock:
                yield
        finally:
            if not lock.locked() and not getattr(lock, "_waiters", None):
                self._locks.pop(name, None)

    async def _ensure_locked(self, urn: U, name: str, refresh: bool, progress: Progress) -> Held:
        with telemetry.span("scroll.ensure", **{"scroll.service": self.service, "scroll.nid": urn.nid,
                                               "scroll.urn": name}) as sp:
            meta = await self.store.get_json(urn.meta_key())
            held, state = self._state(meta)
            if state == "fresh" and not refresh:
                sp.set("scroll.cache", "hit")
                sp.set("scroll.format", held.format)
                return held
            if state in ("outdated", "legacy") and not refresh:
                with telemetry.span("scroll.describe", **{"scroll.service": self.service}):
                    rebuilt = await self.describe(urn, meta)
                if rebuilt is not None:
                    sp.set("scroll.cache", "rebuilt")
                    return await self.commit(urn, rebuilt, rebuilt_from=meta)
            try:
                with telemetry.span("scroll.fetch", **{"scroll.service": self.service,
                                                       "scroll.urn": name}) as fsp:
                    try:
                        fetched = await self.fetch(urn, progress)
                    except ScrollError as exc:
                        fsp.error(exc, exc.code)
                        raise
            except (Upstream, httpx.TransportError) as exc:
                if held is not None:
                    # An expired or outdated copy is still the thing; a
                    # failed refetch should cost freshness, not the read.
                    log.warning("refetch of %s failed (%s); serving the held copy", name, exc)
                    sp.set("scroll.cache", "stale")
                    held.stale = True
                    return held
                raise
            sp.set("scroll.cache", "miss" if state == "missing" else state)
            return await self.commit(urn, fetched)

    async def resolve(self, urn: U, *, refresh: bool = False, fmt: str | None = None) -> Held:
        """``ensure`` as a route calls it: inline, or as a job when ``sync_timeout`` is set."""
        if self.sync_timeout is None:
            return await self.ensure(urn, refresh=refresh, fmt=fmt)
        held = None if refresh else await self.cached(urn)
        if held is not None and (not fmt or fmt.lower() in held.objects or not self._overrides("fetch_form")):
            held.wanted = fmt.lower() if fmt else None
            return held
        from .errors import Pending

        key = f"fetch:{urn.canonical()}" + (f"?format={fmt.lower()}" if fmt else "")
        job = self.jobs.submit(key, lambda progress: self.ensure(urn, refresh=refresh, progress=progress, fmt=fmt))
        await self.jobs.wait(job, self.sync_timeout)
        if job.status == DONE:
            return job.result
        if job.status == ERROR:
            raise job.exc  # type: ignore[misc]
        raise Pending(job, urn.canonical())

    # =========================================================================
    # storing
    # =========================================================================

    def spool(self, urn: U, fmt: str):
        """A resumable writer for a large primary object; return Fetched(body=None, stored=spool.digests)."""
        return self.store.spool(urn.raw_key(fmt), content_type_for(fmt))

    async def commit(self, asked: U, f: Fetched[U], *, rebuilt_from: dict[str, Any] | None = None) -> Held:
        """Store what was fetched or re-derived, write its meta, ingest it."""
        target: U = f.urn or asked
        rebuilt = rebuilt_from is not None
        with telemetry.span("scroll.store", **{"scroll.service": self.service, "scroll.urn": target.canonical(),
                                               "scroll.format": f.format}) as sp:
            key = target.raw_key(f.format)
            ctype = f.content_type or content_type_for(f.format)
            if isinstance(f.body, bytes):
                digests = await self.store.put(key, f.body, ctype)
            elif isinstance(f.body, Path):
                digests = await self.store.put_file(key, f.body, ctype)
            else:
                digests = f.stored or self._known_digests(rebuilt_from, key)
                if digests is None:
                    try:
                        digests = await self.store.digest(key)
                    except Missing:
                        raise ScrollError(f"{self.service}: fetch said {key} was written, and it is not there",
                                          urn=target.canonical())
            sp.set("scroll.bytes", digests.size)

            objects = {f.format: key}
            files = [FileRef(key=key, format=f.format, size_bytes=digests.size, sha256=digests.sha256,
                             md5=digests.md5, sha1=digests.sha1, content_type=ctype, role="primary")]

            async def put_side(role: str, k: str, data: bytes, fmt: str, ct: str) -> None:
                d = await self.store.put(k, data, ct)
                objects[role] = k
                files.append(FileRef(key=k, format=fmt, size_bytes=d.size, sha256=d.sha256, md5=d.md5,
                                     sha1=d.sha1, content_type=ct, role=role))

            if f.text is not None and not (f.format == "txt" and target.text_key() == key):
                await put_side("txt", target.text_key(), f.text.encode(), "txt", content_type_for("txt"))
            elif f.format == "txt":
                objects["txt"] = key
            if f.content is not None:
                import json

                await put_side("content", target.content_key(), json.dumps(f.content, ensure_ascii=False).encode(),
                               "json", "application/json")
            for role, x in f.extras.items():
                k = target.raw_key(x.ext) if x.raw else target.extra_key(role, x.ext)
                ct = x.content_type or content_type_for(x.ext)
                d = await self._store_extra(k, x, ct, rebuilt_from, target)
                objects[role] = k
                files.append(FileRef(key=k, format=x.ext, size_bytes=d.size, sha256=d.sha256, md5=d.md5,
                                     sha1=d.sha1, content_type=ct, role=role))

            record = f.record.model_copy(update={
                "format": f.record.format or f.format,
                "size_bytes": f.record.size_bytes or digests.size,
            })
            fetched_at = _now()
            if rebuilt and isinstance(rebuilt_from, dict) and rebuilt_from.get("fetched_at"):
                # A rebuild did not ask the upstream; the bytes are as old as they were.
                with contextlib.suppress(ValueError, TypeError):
                    fetched_at = dt.datetime.fromisoformat(rebuilt_from["fetched_at"])
            held = Held(urn=target.canonical(), record=record, format=f.format, objects=objects, files=files,
                        identifiers=f.identifiers, relations=f.relations, fetched_at=fetched_at,
                        meta_version=self.meta_version, cached=False, extra=f.info)
            await self.store.put_json(target.meta_key(), held.to_meta())

            aliases: list[str] = []
            if target.canonical() != asked.canonical():
                aliases.append(asked.canonical())
                log.info("re-pinned %s -> %s", asked, target)
            if self.remember_aliases:
                pointer = {"canonical": target.canonical()}
                for u in {asked, target}:
                    with contextlib.suppress(Exception):
                        await self.store.put_json(u.alias_key(), pointer)

        await self._ingest(target, held, aliases, rebuilt)
        return held

    async def _store_extra(self, key: str, x: Extra, ct: str, known_from: dict[str, Any] | None, urn: U) -> Digests:
        if isinstance(x.data, bytes):
            return await self.store.put(key, x.data, ct)
        if isinstance(x.data, Path):
            return await self.store.put_file(key, x.data, ct)
        d = x.stored or self._known_digests(known_from, key)
        if d is not None:
            return d
        try:
            return await self.store.digest(key)
        except Missing:
            raise ScrollError(f"{self.service}: {key} was said to be held, and it is not there", urn=urn.canonical())

    async def _add_form(self, held: Held, fmt: str, progress: Progress) -> Held:
        """Fetch one more format of a held copy, store it beside the others, re-record and re-ingest."""
        target = self.parse(held.urn)
        with telemetry.span("scroll.fetch", **{"scroll.service": self.service, "scroll.urn": held.urn,
                                               "scroll.format": fmt}):
            x = await self.fetch_form(target, held, fmt, progress)
        if x is None:
            return held
        key = target.raw_key(x.ext) if x.raw else target.extra_key(fmt, x.ext)
        ct = x.content_type or content_type_for(x.ext)
        d = await self._store_extra(key, x, ct, None, target)
        files = [f for f in held.files if f.role != fmt]
        files.append(FileRef(key=key, format=x.ext, size_bytes=d.size, sha256=d.sha256, md5=d.md5, sha1=d.sha1,
                             content_type=ct, role=fmt))
        added = Held(urn=held.urn, record=held.record, format=held.format, objects={**held.objects, fmt: key},
                     files=files, identifiers=held.identifiers, relations=held.relations,
                     fetched_at=held.fetched_at, meta_version=held.meta_version, cached=False,
                     extra=held.extra, wanted=fmt)
        await self.store.put_json(target.meta_key(), added.to_meta())
        await self._ingest(target, added, [], False)
        return added

    @staticmethod
    def _known_digests(meta: dict[str, Any] | None, key: str) -> Digests | None:
        """Digests a previous kit meta already recorded for ``key``: a rebuild need not re-read bytes."""
        if not isinstance(meta, dict) or meta.get("kit") != 1:
            return None
        for f in meta.get("files") or []:
            if f.get("key") == key and f.get("sha256"):
                return Digests(int(f.get("size_bytes") or 0), f["sha256"], f.get("md5") or "", f.get("sha1") or "")
        return None

    async def _ingest(self, urn: U, held: Held, aliases: list[str], rebuilt: bool) -> None:
        bundle = Ingest(urn=held.urn, source=self.source, service=self.service, record=held.record,
                        identifiers=held.identifiers, relations=held.relations, files=held.files,
                        aliases=aliases, fetched_at=held.fetched_at, rebuilt=rebuilt)
        with telemetry.span("scroll.ingest", **{"scroll.service": self.service, "scroll.urn": held.urn}) as sp:
            delivered = await self.library.ingest(bundle)
            sp.set("scroll.ingest_delivered", delivered)

    # =========================================================================
    # links
    # =========================================================================

    def link(self, held: Held, fmt: str | None = None) -> tuple[str, str]:
        """(presigned URL, format) for one held form. Raises NotSupported."""
        fmt = (fmt or held.format).lower()
        key = held.objects.get(fmt)
        if key is None:
            raise NotSupported(f"{held.urn} is held as {', '.join(sorted(held.objects))}; not {fmt!r}",
                               urn=held.urn, available=sorted(held.objects))
        ext = key.rsplit(".", 1)[-1]
        urn = self.parse(held.urn)
        return self.store.presign(key, urn.filename(ext)), fmt

    # =========================================================================
    # maintenance
    # =========================================================================

    def meta_prefix(self) -> str:
        if self.stem_prefix is not None:
            return f"meta/{self.stem_prefix}"
        if issubclass(self.urn_type, RegistryUrn):
            spec = registry.source_for_nid(self.urn_type.nid)
            if spec and spec.stem:
                return f"meta/{spec.stem.split('{', 1)[0]}"
        raise NotSupported(f"{self.service}: set stem_prefix to run maintenance passes")

    async def _metas(self, limit: int | None):
        n = 0
        async for key in self.store.keys(self.meta_prefix()):
            if not key.endswith(".json"):
                continue
            yield key
            n += 1
            if limit is not None and n >= limit:
                return

    async def _each(self, limit: int | None, concurrency: int | None, one) -> None:
        """Run ``one(key)`` over every meta object, ``concurrency`` at a time.

        A pass is bound by reading held bytes back from S3, one object per
        record; running several at once overlaps those reads. Keys are listed
        lazily, so no more than ``concurrency`` records are in flight.
        """
        n = max(1, concurrency or self.settings.maintenance_concurrency)
        gate = asyncio.Semaphore(n)

        async def run(key: str) -> None:
            try:
                await one(key)
            finally:
                gate.release()

        async with asyncio.TaskGroup() as tg:
            async for key in self._metas(limit):
                await gate.acquire()
                tg.create_task(run(key))

    async def rebuild(self, *, force: bool = False, limit: int | None = None,
                      progress: Progress | None = None, concurrency: int | None = None) -> Report:
        """Re-derive every held copy whose meta predates meta_version, from its bytes.

        No upstream request is made: a copy ``describe`` cannot rebuild is
        counted, not refetched. ``force`` rebuilds current ones too. Each record
        is rebuilt under its URN's lock, so a live fetch of the same URN waits.
        """
        progress = progress or Progress()
        report = Report("rebuild")

        async def one(key: str) -> None:
            report.bump("seen")
            try:
                await self._rebuild_one(key, force, report)
            except Exception as exc:  # noqa: BLE001 -- one bad record must not stop the pass
                report.bump("failed")
                report.problem(key=key, error=f"{type(exc).__name__}: {exc}"[:300])
            progress(stage="rebuilding", **report.counts)

        await self._each(limit, concurrency, one)
        return report

    async def _rebuild_one(self, key: str, force: bool, report: Report) -> None:
        meta = await self.store.get_json(key)
        held, state = self._state(meta)
        if state == "missing":
            report.bump("unreadable")
            return
        if state in ("fresh", "expired") and not force:
            report.bump("current")
            return
        urn = self.urn_from_meta(key, meta)
        if urn is None:
            report.bump("unaddressable")
            report.problem(key=key, why="no URN recoverable from this meta")
            return
        async with self._urn_lock(urn.canonical()):
            # A live fetch may have rewritten it while this pass waited.
            meta = await self.store.get_json(key)
            held, state = self._state(meta)
            if state in ("fresh", "expired") and not force:
                report.bump("current")
                return
            try:
                f = await self.describe(urn, meta)
                if f is None:
                    report.bump("not_rebuildable")
                    return
                await self.commit(urn, f, rebuilt_from=meta)
                report.bump("rebuilt")
            except Exception as exc:  # noqa: BLE001
                report.bump("failed")
                report.problem(key=key, urn=urn.canonical(), error=f"{type(exc).__name__}: {exc}"[:300])

    async def verify(self, *, limit: int | None = None, progress: Progress | None = None,
                     concurrency: int | None = None) -> Report:
        """Re-hash every held object against the digests its meta recorded."""
        progress = progress or Progress()
        report = Report("verify")

        async def one(key: str) -> None:
            held, state = self._state(await self.store.get_json(key))
            if held is None:
                report.bump("not_kit_meta")
                return
            report.bump("records")
            for f in held.files:
                report.bump("objects")
                try:
                    d = await self.store.digest(f.key)
                except Missing:
                    report.bump("missing")
                    report.problem(urn=held.urn, key=f.key, why="missing")
                    continue
                if d.size != f.size_bytes or d.sha256 != f.sha256:
                    report.bump("corrupt")
                    report.problem(urn=held.urn, key=f.key, why="digest mismatch",
                                   expected=f.sha256, got=d.sha256, expected_size=f.size_bytes, got_size=d.size)
                else:
                    report.bump("ok")
            progress(stage="verifying", **report.counts)

        await self._each(limit, concurrency, one)
        return report

__all__ = [
    "ChildrenPage", "Extra", "Fetched", "Malformed", "Report", "Resolver", "SearchPage",
    "WrongResolver", "content_type_for",
]
