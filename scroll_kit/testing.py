# SPDX-License-Identifier: Apache-2.0
"""In-memory stand-ins and the contract every resolver is held to.

    async def test_contract():
        report = await check_resolver(MyResolver(http=mock_client), samples=["urn:x:1"])

``check_resolver`` runs the resolver against a MemoryStore and a FakeLibrary
(pass ``http`` with an httpx MockTransport for the upstream) and checks what the
rest of the library depends on: names round-trip, other namespaces are refused
as wrong-resolver and nonsense as malformed, keys agree with the shared
registry, a second resolve is a cache hit that does not fetch, and the ingest
bundle is valid and carries digests.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from . import registry
from .errors import Malformed, WrongResolver
from .records import Ingest
from .resolver import Resolver
from .store import CHUNK, Digests, Hasher, Missing, ObjectInfo, Spool, Store


class MemoryStore(Store):
    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, str | None]] = {}

    async def head(self, key: str) -> ObjectInfo | None:
        if key not in self.objects:
            return None
        data, ct = self.objects[key]
        return ObjectInfo(key, len(data), ct)

    async def get(self, key: str) -> bytes:
        try:
            return self.objects[key][0]
        except KeyError:
            raise Missing(key) from None

    async def get_range(self, key: str, start: int, end: int | None = None) -> bytes:
        data = await self.get(key)
        return data[start: None if end is None else end + 1]

    async def put(self, key: str, data: bytes, content_type: str | None = None) -> Digests:
        self.objects[key] = (bytes(data), content_type)
        return Hasher.of(data)

    async def put_file(self, key: str, path: Path, content_type: str | None = None) -> Digests:
        return await self.put(key, Path(path).read_bytes(), content_type)

    async def delete(self, key: str) -> None:
        self.objects.pop(key, None)

    async def copy(self, src: str, dst: str, content_type: str | None = None) -> None:
        data, ct = self.objects[src]
        self.objects[dst] = (data, content_type or ct)

    async def keys(self, prefix: str) -> AsyncIterator[str]:
        for k in sorted(self.objects):
            if k.startswith(prefix):
                yield k

    async def chunks(self, key: str, size: int = CHUNK) -> AsyncIterator[bytes]:
        data = await self.get(key)
        for i in range(0, len(data), size):
            yield data[i:i + size]

    def presign(self, key: str, filename: str | None = None, expires: int | None = None) -> str:
        return f"memory://{key}" + (f"?filename={filename}" if filename else "")

    def spool(self, key: str, content_type: str | None = None) -> MemorySpool:
        return MemorySpool(self, key, content_type)


class MemorySpool(Spool):
    def __init__(self, store: MemoryStore, key: str, content_type: str | None):
        self._store, self.key, self._ct = store, key, content_type
        self._buf = bytearray()
        self._hasher: Hasher | None = None

    @property
    def head(self) -> bytes:
        return bytes(self._buf[:65536])

    @property
    def digests(self) -> Digests | None:
        return self._hasher.digests() if self._hasher else None

    async def open(self) -> int:
        self._hasher = Hasher() if not self._buf else None
        return len(self._buf)

    async def write(self, chunk: bytes) -> None:
        self._buf.extend(chunk)
        if self._hasher:
            self._hasher.update(chunk)

    async def finish(self) -> int:
        self._store.objects[self.key] = (bytes(self._buf), self._ct)
        return len(self._buf)

    async def abort(self) -> None:
        self._buf.clear()


class FakeLibrary:
    """Records ingests instead of sending them."""

    def __init__(self, *, fail: bool = False) -> None:
        self.bundles: list[Ingest] = []
        self.fail = fail

    async def ingest(self, bundle: Ingest, attempts: int = 3) -> bool:
        self.bundles.append(bundle)
        return not self.fail

    async def run_flusher(self, interval: float) -> None:
        import asyncio

        while True:
            await asyncio.sleep(3600)

    def stats(self) -> dict[str, int]:
        return {"delivered": len(self.bundles), "queued": 0, "rejected": 0}

    async def aclose(self) -> None:
        pass


def bind(resolver: Resolver, *, store: Store | None = None, library: Any = None) -> Resolver:
    """Give a resolver in-memory storage and a recording library."""
    resolver.store = store or MemoryStore()
    resolver.library = library or FakeLibrary()
    return resolver


class ContractError(AssertionError):
    pass


def _expect(cond: bool, what: str) -> None:
    if not cond:
        raise ContractError(what)


async def check_resolver(
    resolver: Resolver,
    *,
    samples: list[str],
    wrong: tuple[str, ...] = ("urn:zz-not-ours:1",),
    malformed: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Run the contract. Raises ContractError on the first breach; returns what it saw."""
    if resolver.store is None or resolver.library is None:
        bind(resolver)
    await resolver.start()
    seen: dict[str, Any] = {"samples": {}}
    try:
        for raw in wrong:
            try:
                resolver.parse(raw)
            except WrongResolver:
                pass
            else:
                raise ContractError(f"{raw!r} parsed; another namespace must raise WrongResolver")
        for raw in malformed:
            try:
                resolver.parse(raw)
            except Malformed:
                pass
            else:
                raise ContractError(f"{raw!r} parsed; it must raise Malformed")

        calls = {"n": 0}
        original = resolver.fetch

        async def counted(urn, progress):
            calls["n"] += 1
            return await original(urn, progress)

        resolver.fetch = counted  # type: ignore[method-assign]
        try:
            for raw in samples:
                urn = resolver.parse(raw)
                canon = urn.canonical()
                _expect(resolver.parse(canon).canonical() == canon, f"{canon} does not survive a re-parse")
                spec = registry.parse_urn(canon)
                if spec is not None and spec.spec.stem:
                    _expect(spec._stem() == urn.stem(),
                            f"{canon}: stem {urn.stem()!r} differs from the registry's {spec._stem()!r}; "
                            "reader-svc would look in the wrong place")

                before = calls["n"]
                held = await resolver.ensure(urn)
                _expect(calls["n"] == before + 1, f"{canon}: first resolve did not fetch")
                _expect(not held.cached, f"{canon}: first resolve reported cached")
                _expect(held.format in held.objects, f"{canon}: primary format missing from objects")
                for f in held.files:
                    _expect(len(f.sha256) == 64, f"{canon}: {f.key} has no sha256")
                    _expect(await resolver.store.exists(f.key), f"{canon}: {f.key} was not stored")

                again = await resolver.ensure(resolver.parse(held.urn))
                _expect(again.cached, f"{canon}: second resolve was not a cache hit")
                _expect(calls["n"] == before + 1, f"{canon}: second resolve fetched again")

                bundles = getattr(resolver.library, "bundles", [])
                _expect(bool(bundles) and bundles[-1].urn == held.urn, f"{canon}: nothing ingested")
                b = bundles[-1]
                _expect(b.source == resolver.source and b.service == resolver.service,
                        f"{canon}: ingest names the wrong source or service")
                _expect(any(f.role == "primary" for f in b.files), f"{canon}: ingest has no primary file")
                seen["samples"][canon] = {"urn": held.urn, "format": held.format, "objects": held.objects,
                                          "relations": len(held.relations), "identifiers": len(held.identifiers)}
        finally:
            resolver.fetch = original  # type: ignore[method-assign]

        m = resolver.manifest()
        _expect(resolver.urn_type.nid in m["namespaces"], "manifest does not list the resolver's namespace")
        seen["manifest"] = m
        return seen
    finally:
        await resolver.stop()
