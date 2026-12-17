"""Offline: the kit against an in-memory store, a recording library and a stub upstream."""

from __future__ import annotations

import asyncio
import datetime as dt
from dataclasses import dataclass
from typing import Self

import httpx
import pytest
from fastapi.testclient import TestClient

from scroll_kit import (
    Extra,
    Fetched,
    Identifier,
    Library,
    Malformed,
    NotFound,
    Progress,
    Record,
    RegistryUrn,
    Relation,
    Resolver,
    SearchPage,
    Upstream,
    Urn,
    WrongResolver,
    serve,
)
from scroll_kit.records import Ingest
from scroll_kit.testing import FakeLibrary, MemoryStore, bind, check_resolver
from scroll_kit.upstream import HostPool, OutboundGate
from scroll_kit.urn import strip_components

# --- a toy source --------------------------------------------------------------


@dataclass(frozen=True, eq=False)
class ToyUrn(Urn):
    name: str
    nid = "toy"

    @classmethod
    def parse(cls, raw: str) -> Self:
        text, _ = strip_components(raw.strip())
        if not text.lower().startswith("urn:"):
            text = f"urn:toy:{text}"
        _, nss = cls.check_nid(text)
        if not nss.replace("-", "").isalnum():
            raise Malformed(f"bad toy name {nss!r}", urn=raw)
        return cls(nss)

    def nss(self) -> str:
        return self.name

    def stem(self) -> str:
        return f"toy/{self.name.lower()}"


class Upstream_:
    """A stub upstream with a call counter and switches."""

    def __init__(self) -> None:
        self.calls = 0
        self.down = False
        self.body = b"hello world"
        self.delay = 0.0

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.down:
            return httpx.Response(503)
        name = request.url.path.strip("/")
        if name == "missing":
            return httpx.Response(404)
        return httpx.Response(200, content=self.body, headers={"x-canonical": name.capitalize()})


class ToyResolver(Resolver[ToyUrn]):
    urn_type = ToyUrn
    service = "toy-dl"
    source = "toy"
    formats = ("txt", "html")
    stem_prefix = "toy/"
    remember_aliases = True
    describe_calls = 0

    async def fetch(self, urn: ToyUrn, progress: Progress) -> Fetched[ToyUrn]:
        progress(stage="asking_upstream")
        resp = await self.http.get(f"http://up.test/{urn.name}")
        if resp.status_code == 404:
            raise NotFound(f"no {urn}", urn=urn.canonical())
        if resp.status_code >= 500:
            raise Upstream(f"upstream answered {resp.status_code}", urn=urn.canonical())
        canonical = ToyUrn(resp.headers["x-canonical"])
        return Fetched(
            record=Record(title=f"Toy {canonical.name}", language=["en"], metadata={"v": 1}),
            format="txt", body=resp.content, text=None,
            extras={"html": Extra(b"<p>" + resp.content + b"</p>", "html")},
            identifiers=[Identifier(type="toy", value=canonical.name)],
            relations=[Relation(relation="same_text_as", to_urn="urn:toy:Other", basis_comment="toy/test@1")],
            urn=canonical, info={"pages": 1},
        )

    async def describe(self, urn: ToyUrn, meta: dict | None) -> Fetched[ToyUrn] | None:
        type(self).describe_calls += 1
        if not meta or meta.get("kit") != 1:
            return None
        body = await self.store.get(meta["objects"]["txt"])
        return Fetched(record=Record(title=f"Rebuilt {urn.name}", metadata={"v": 2}), format="txt", body=None,
                       extras={"html": Extra(b"<p>" + body + b"</p>", "html")})

    async def search(self, q: str, *, limit: int, params: dict[str, str]) -> SearchPage:
        return SearchPage(results=[{"id": f"urn:toy:{q}", "title": q}][:limit], notice="toy search")


def make(up: Upstream_ | None = None, **kw) -> tuple[ToyResolver, Upstream_]:
    up = up or Upstream_()
    r = bind(ToyResolver(http=httpx.AsyncClient(transport=httpx.MockTransport(up.handler)), **kw))
    return r, up


# --- names -----------------------------------------------------------------------


def test_parse_wrong_and_malformed():
    r, _ = make()
    assert r.parse("urn:toy:Abc").canonical() == "urn:toy:Abc"
    assert r.parse("Abc#frag").canonical() == "urn:toy:Abc"
    with pytest.raises(WrongResolver):
        r.parse("urn:anna:0123")
    with pytest.raises(Malformed):
        r.parse("urn:toy:a b")


def test_registry_urn_takes_fields_and_stem_from_the_registry():
    class Sefaria(RegistryUrn):
        nid = "sefaria"

    u = Sefaria.parse("Genesis.1")
    assert u.canonical() == "urn:sefaria:Genesis.1"
    assert u.stem().startswith("sefaria/")
    assert u.raw_key("json").startswith("raw/sefaria/")
    with pytest.raises(WrongResolver):
        Sefaria.parse("urn:ietf:rfc:1")


def test_components_are_stripped():
    assert strip_components("urn:x:y?+format=epub?=page=2#c1") == ("urn:x:y", {"r": "format=epub", "q": "page=2", "f": "c1"})


# --- the cache -----------------------------------------------------------------


async def test_fetch_store_ingest_then_cache_hit():
    r, up = make()
    held = await r.ensure(r.parse("abc"))
    # re-pinned to the upstream's spelling, alias recorded
    assert held.urn == "urn:toy:Abc" and not held.cached
    assert set(held.objects) == {"txt", "html"}
    assert held.record.language == ["eng"], "languages are normalised to ISO 639-3"
    b = r.library.bundles[-1]
    assert b.aliases == ["urn:toy:abc"] and b.files[0].role == "primary" and len(b.files[0].sha256) == 64
    assert b.relations[0].basis == "external"

    again = await r.ensure(r.parse("abc"))  # the old spelling now resolves through the alias
    assert again.cached and up.calls == 1


async def test_concurrent_requests_share_one_fetch():
    up = Upstream_()
    up.delay = 0.05
    r, _ = make(up)
    results = await asyncio.gather(*(r.ensure(r.parse("Abc")) for _ in range(5)))
    assert up.calls == 1
    assert sum(not h.cached for h in results) == 1


async def test_meta_version_bump_rebuilds_without_the_network():
    r, up = make()
    await r.ensure(r.parse("Abc"))
    ToyResolver.meta_version = 2
    try:
        held = await r.ensure(r.parse("Abc"))
        assert held.record.title == "Rebuilt Abc" and up.calls == 1
        assert r.library.bundles[-1].rebuilt is True
    finally:
        ToyResolver.meta_version = 1


async def test_expired_copy_is_served_when_the_refetch_fails():
    r, up = make()
    await r.ensure(r.parse("Abc"))
    ToyResolver.ttl_s = 0.0
    up.down = True
    try:
        held = await r.ensure(r.parse("Abc"))
        assert held.stale and up.calls == 2
    finally:
        ToyResolver.ttl_s = None


async def test_missing_upstream_item_is_not_found():
    r, _ = make()
    with pytest.raises(NotFound):
        await r.ensure(r.parse("missing"))


# --- maintenance -------------------------------------------------------------


async def test_verify_finds_corruption_and_loss():
    r, _ = make()
    held = await r.ensure(r.parse("Abc"))
    store: MemoryStore = r.store  # type: ignore[assignment]
    store.objects[held.objects["txt"]] = (b"rot", None)
    del store.objects[held.objects["html"]]
    rep = await r.verify()
    assert rep.counts["corrupt"] == 1 and rep.counts["missing"] == 1
    assert {p["why"] for p in rep.problems} == {"digest mismatch", "missing"}


async def test_rebuild_pass():
    r, up = make()
    await r.ensure(r.parse("Abc"))
    await r.ensure(r.parse("Xyz"))
    ToyResolver.meta_version = 3
    try:
        rep = await r.rebuild()
    finally:
        ToyResolver.meta_version = 1
    assert rep.counts["rebuilt"] == 2 and up.calls == 2


async def test_rebuild_and_verify_run_records_side_by_side():
    r, _ = make()
    names = [f"N{i:02d}" for i in range(9)]
    for n in names:
        await r.ensure(r.parse(n))
    live, peak = 0, 0
    describe = r.describe

    async def slow_describe(urn, meta):
        nonlocal live, peak
        live += 1
        peak = max(peak, live)
        await asyncio.sleep(0.01)
        live -= 1
        return await describe(urn, meta)

    r.describe = slow_describe
    ToyResolver.meta_version = 3
    try:
        rep = await r.rebuild(concurrency=3)
    finally:
        ToyResolver.meta_version = 1
    assert rep.counts == {"seen": 9, "rebuilt": 9} and peak == 3
    rep = await r.verify(concurrency=4)
    assert rep.counts["records"] == 9 and rep.counts["ok"] == rep.counts["objects"]


# --- the contract --------------------------------------------------------------


async def test_check_resolver_passes_for_a_correct_resolver():
    r, _ = make()
    seen = await check_resolver(r, samples=["urn:toy:Abc"], malformed=("urn:toy:a b",))
    assert "urn:toy:Abc" in seen["samples"]


# --- the library client and outbox ---------------------------------------------


def _bundle() -> Ingest:
    return Ingest(urn="urn:toy:Abc", source="toy", service="toy-dl", record=Record(title="t"),
                  fetched_at=dt.datetime.now(dt.UTC))


async def test_undeliverable_ingest_is_parked_then_flushed():
    store = MemoryStore()
    up = {"status": 404, "posts": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        up["posts"] += 1
        return httpx.Response(up["status"], json={})

    lib = Library("http://lib.test", service="toy-dl", store=store,
                  http=httpx.AsyncClient(base_url="http://lib.test", transport=httpx.MockTransport(handler)))
    assert await lib.ingest(_bundle(), attempts=1) is False
    assert [k for k in store.objects if k.startswith("outbox/toy-dl/")]
    up["status"] = 201
    sent, left = await lib.flush()
    assert (sent, left) == (1, 0) and not [k for k in store.objects if k.startswith("outbox/")]


async def test_rejected_ingest_is_kept_apart():
    store = MemoryStore()
    lib = Library("http://lib.test", service="toy-dl", store=store,
                  http=httpx.AsyncClient(base_url="http://lib.test",
                                         transport=httpx.MockTransport(lambda r: httpx.Response(422))))
    assert await lib.ingest(_bundle(), attempts=1) is False
    assert any("/rejected/" in k for k in store.objects)


# --- HTTP surface ----------------------------------------------------------------


def _client(r: ToyResolver) -> TestClient:
    return TestClient(serve(r))


def test_routes():
    r, _ = make()
    with _client(r) as c:
        m = c.get("/manifest").json()
        assert m["namespaces"] == ["toy"] and "search" in m["capabilities"] and "rebuild" in m["capabilities"]
        body = c.get("/urn/urn:toy:abc").json()
        assert body["urn"] == "urn:toy:Abc" and body["url"].startswith("memory://raw/toy/abc.txt")
        assert c.get("/urn/urn:toy:Abc", params={"format": "html"}).json()["url"].startswith("memory://html/")
        nope = c.get("/urn/urn:toy:Abc", params={"format": "pdf"})
        assert nope.status_code == 404 and nope.json()["detail"]["available"] == ["html", "txt"]
        assert c.get("/urn/urn:toy:Abc/resource").content == b"hello world"
        info = c.get("/urn/urn:toy:Abc/info").json()
        assert info["relations"][0]["to_urn"] == "urn:toy:Other" and info["extra"] == {"pages": 1}
        assert c.get("/urn/urn:toy:abc/canonical").json()["canonical_urn"] == "urn:toy:Abc"
        wrong = c.get("/urn/urn:anna:x")
        assert wrong.status_code == 421 and wrong.json()["detail"]["error"] == "wrong_resolver"
        assert c.get("/search", params={"q": "zz"}).json()["notice"] == "toy search"
        kids = c.get("/urn/urn:toy:Abc/children")
        assert kids.status_code == 404 and kids.json()["detail"]["error"] == "not_supported"


def test_slow_fetch_answers_202_and_the_job_completes():
    up = Upstream_()
    up.delay = 0.3
    r, _ = make(up)
    ToyResolver.sync_timeout = 0.01
    try:
        with _client(r) as c:
            first = c.get("/urn/urn:toy:Slow")
            assert first.status_code == 202
            poll = first.json()["poll"]
            for _ in range(100):
                j = c.get(poll)
                if j.status_code != 202:
                    break
                import time
                time.sleep(0.02)
            assert j.status_code == 200 and j.json()["result"]["urn"] == "urn:toy:Slow"
            assert c.get("/urn/urn:toy:Slow").status_code == 200  # cached: no job
    finally:
        ToyResolver.sync_timeout = None


def test_maintenance_route_runs_as_a_job():
    r, _ = make()
    with _client(r) as c:
        c.get("/urn/urn:toy:Abc")
        job = c.post("/maintenance/verify").json()
        for _ in range(100):
            j = c.get(job["poll"])
            if j.status_code == 200:
                break
        assert j.json()["result"]["counts"]["ok"] == 2


# --- upstream tools --------------------------------------------------------------


def test_host_pool_skips_open_circuits():
    pool = HostPool(["a", "b"], threshold=1, cooldown=60)
    pool.get("a").failure("x")
    assert [pool.pick() for _ in range(3)] == ["b", "b", "b"]


async def test_gate_refuses_with_retry_after_while_cooling():
    gate = OutboundGate("t", max_wait=1.0)
    gate.penalize("429")
    from scroll_kit import Throttled

    with pytest.raises(Throttled) as ei:
        async with gate.slot():
            pass
    assert ei.value.retry_after > 1


def test_fake_library_is_a_library():
    assert FakeLibrary().stats()["delivered"] == 0


# --- formats on demand and extras already held -------------------------------------


class FormsResolver(ToyResolver):
    """Holds txt; an "md" form is fetched when asked for and written beside the primary."""

    form_calls = 0

    async def fetch_form(self, urn, held, fmt, progress):
        if fmt != "md":
            return None
        type(self).form_calls += 1
        spool = self.spool(urn, "md")
        await spool.open()
        await spool.write(b"# " + urn.name.encode())
        await spool.finish()
        return Extra(None, "md", raw=True, stored=spool.digests)

    async def describe(self, urn, meta):
        if not meta or meta.get("kit") != 1:
            return None
        return Fetched(record=Record(title="Rebuilt"), format="txt", body=None,
                       extras={role: Extra(None, key.rsplit(".", 1)[-1], raw=key.startswith("raw/"))
                               for role, key in meta["objects"].items() if role != meta["format"]})


def make_forms(up: Upstream_ | None = None) -> tuple[FormsResolver, Upstream_]:
    up = up or Upstream_()
    return bind(FormsResolver(http=httpx.AsyncClient(transport=httpx.MockTransport(up.handler)))), up


async def test_a_format_asked_for_is_fetched_once_and_kept():
    r, up = make_forms()
    held = await r.ensure(r.parse("Abc"), fmt="md")
    assert held.objects["md"] == "raw/toy/abc.md" and held.wanted == "md"
    assert r.link(held, "md")[0].startswith("memory://raw/toy/abc.md")
    assert any(f.role == "md" and len(f.sha256) == 64 for f in r.library.bundles[-1].files)
    again = await r.ensure(r.parse("Abc"), fmt="md")
    assert again.cached and FormsResolver.form_calls == 1 and up.calls == 1
    assert (await r.ensure(r.parse("Abc"), fmt="pdf")).objects.keys() == held.objects.keys()


async def test_a_rebuild_keeps_held_forms_without_rereading_them():
    r, up = make_forms()
    await r.ensure(r.parse("Abc"), fmt="md")
    FormsResolver.meta_version = 2
    try:
        held = await r.ensure(r.parse("Abc"))
    finally:
        FormsResolver.meta_version = 1
    assert held.record.title == "Rebuilt" and set(held.objects) == {"txt", "html", "md"} and up.calls == 1
    assert {f.role for f in held.files} == {"primary", "html", "md"}


async def test_an_extra_from_disk_is_stored(tmp_path):
    class DiskResolver(ToyResolver):
        async def fetch(self, urn, progress):
            p = tmp_path / "x.bin"
            p.write_bytes(b"big")
            return Fetched(record=Record(title="d"), format="txt", body=b"t", extras={"bin": Extra(p, "bin")})

    r = bind(DiskResolver(http=httpx.AsyncClient(transport=httpx.MockTransport(Upstream_().handler))))
    held = await r.ensure(r.parse("Abc"))
    assert await r.store.get(held.objects["bin"]) == b"big"


def test_a_format_on_demand_through_the_gateway_job_path():
    up = Upstream_()
    up.delay = 0.2
    r, _ = make_forms(up)
    FormsResolver.sync_timeout = 0.01
    try:
        with TestClient(serve(r)) as c:
            first = c.get("/urn/urn:toy:Slow", params={"format": "md"})
            assert first.status_code == 202
            job_id = first.json()["job_id"]
            for _ in range(100):
                j = c.get(f"/download/jobs/{job_id}")
                if j.status_code != 202:
                    break
                import time
                time.sleep(0.02)
            body = j.json()
            assert j.status_code == 200 and body["status"] == "done"
            assert body["url"].startswith("memory://raw/toy/slow.md") and body["result"]["format"] == "md"
            assert "formats_on_demand" in c.get("/manifest").json()["capabilities"]
    finally:
        FormsResolver.sync_timeout = None
