# scroll-kit

The framework every Scroll source service (`*-dl`) is built on. A service is one
`Resolver` subclass and `serve(resolver)`; storage, the cache, the RFC 2483
routes, ingest into the catalogue, background jobs, maintenance passes and
telemetry come from here.

## A service

```python
from scroll_kit import Fetched, NotFound, Progress, Record, RegistryUrn, Resolver, run

class SefariaUrn(RegistryUrn):
    nid = "sefaria"                     # parse rules and storage stem come from the URN registry

class SefariaResolver(Resolver[SefariaUrn]):
    urn_type = SefariaUrn
    service = "sefaria-dl"
    source = "sefaria"
    formats = ("json", "txt")

    async def fetch(self, urn: SefariaUrn, progress: Progress) -> Fetched[SefariaUrn]:
        resp = await self.http.get(f"https://www.sefaria.org/api/texts/{urn.nss()}")
        if resp.status_code == 404:
            raise NotFound(f"no such reference: {urn}", urn=urn.canonical())
        data = resp.json()
        return Fetched(record=Record(title=data.get("heTitle"), language=["he"]),
                       format="json", body=resp.content, text=extract(data))

if __name__ == "__main__":
    run(SefariaResolver())
```

`scroll-kit new foo-dl --nid foo` writes this skeleton with its Dockerfile,
deployment and contract test.

## What a resolver supplies

| hook | when |
|---|---|
| `fetch(urn, progress)` | always: the upstream |
| `parse(raw)` | names the registry row cannot describe |
| `canonicalize(urn)` | the asked name is not the stored one (aliases are remembered with `remember_aliases = True`) |
| `describe(urn, meta)` | re-derive a held copy from its bytes, without the network |
| `search`, `children` | the source has them |
| `form_for(urn, asked)`, `fetch_form(urn, held, fmt, progress)` | the source has other formats of one thing: a format asked for (`?format=`, or what `form_for` reads from the name) that the copy lacks is fetched and added to it |
| `routes(router)` | service-specific routes |

Class settings: `meta_version` (bump when parsing changes; held copies are
re-described on next read or by `rebuild`), `ttl_s` (mutable sources; a failed
refetch serves the held copy as `stale`), `sync_timeout` (answer 202 + job
instead of holding the request; the job is polled at `/jobs/{id}` or
`/download/jobs/{id}`), `stem_prefix` (when the URN is not a
`RegistryUrn`).

## The catalogue

Services do not write the catalogue database. After storing, the kit sends one
`scroll-ingest/1` bundle (`records.Ingest`) to library-svc: the record,
identifiers, relations (`Relation`, library-svc's link fields) and every stored
object with its sha256/md5/sha1. Undeliverable bundles wait in
`outbox/<service>/` and are replayed every `outbox_interval_s`; invalid ones go
to `outbox/<service>/rejected/`. A service's own state (caches, sessions) may
live in its own Postgres schema or ClickHouse database.

## Maintenance

```
scroll-kit maint http://foo-dl:8080 rebuild --wait     # re-derive outdated copies from held bytes
scroll-kit maint http://foo-dl:8080 verify --wait      # re-hash every held object against its digests
```

## Telemetry

`pip install scroll-kit[otel]` and set `<PREFIX>_OTEL_ENDPOINT`. Spans are
`scroll.ensure`, `scroll.fetch`, `scroll.describe`, `scroll.store`,
`scroll.ingest`, with `scroll.service`, `scroll.nid`, `scroll.urn`,
`scroll.cache`, `scroll.format`, `scroll.bytes`, `scroll.error_code`.

## A browser client

Some upstreams answer only a browser. `pip install scroll-kit[browser]` and set
`<PREFIX>_BROWSER_USER_AGENT` to a Chromium browser's User-Agent: the resolver
then has `self.browser` beside `self.http`, an `httpx.AsyncClient` whose TLS and
HTTP/2 handshake, client hints and header order are those of that Chrome
version (`scroll_kit/upstream/browser.py`, over curl-impersonate). Without the
setting `self.browser` is None, so a service writes `self.browser or self.http`
for the upstream that needs it. `<PREFIX>_BROWSER_BRANDS` is `Chromium` by
default and `Chromium,Google Chrome` for Chrome itself.

## Shared modules

`scroll_kit/registry.py` and `scroll_kit/lang.py` are generated from
`base-images/shared/` by `sync.sh`; edit them there.

## Versioning

The Python API follows semver and only adds in minor versions. The HTTP
contracts are versioned separately: `scroll-resolver/1` (routes) and
`scroll-ingest/1` (the bundle), both reported by `/manifest`.

Each release attaches its wheel to the GitHub release. Services pin that URL:

```toml
dependencies = ["scroll-kit @ https://github.com/SolAstrius/scroll-kit/releases/download/v0.2.1/scroll_kit-0.2.1-py3-none-any.whl"]
```
