# SPDX-License-Identifier: Apache-2.0
"""Settings every service shares. A service subclasses and sets its env prefix::

    class Settings(KitSettings):
        model_config = SettingsConfigDict(env_prefix="SEFARIA_DL_", env_file=".env", extra="ignore")
        some_api_key: str | None = None
"""

from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class KitSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SCROLL_", env_file=".env", extra="ignore")

    s3_bucket: str = "scroll"
    s3_region: str = "garage"
    s3_endpoint: str | None = None
    s3_presign_expiry: int = 7 * 86400
    s3_pool_workers: int = 16
    #: Records a rebuild or verify pass works on at once. Each one streams its
    #: held objects back from S3 to hash them, so this is the pass's read
    #: parallelism; keep it well under s3_pool_workers, which live traffic shares.
    maintenance_concurrency: int = 4

    library_url: str = "http://library-svc:8080"
    library_token: str | None = None
    #: Ingests that could not be delivered wait in S3 under this prefix and are
    #: replayed every outbox_interval_s. A library-svc outage loses nothing.
    outbox_prefix: str = "outbox"
    outbox_interval_s: float = 60.0

    host: str = "0.0.0.0"
    port: int = 8080

    #: Fetches running at once; past it a fetch waits for a slot (still 202 + poll).
    max_concurrent_fetches: int = 8
    job_retention_s: float = 900.0

    #: The part of the User-Agent that says who runs this bot. Set it to your own
    #: URL and mailto: upstreams ask for one, and a bot without one gets blocked.
    contact: str = "+https://src.astrius.ink/scroll-kit"

    #: A Chromium browser's User-Agent. When set, the resolver also gets
    #: ``self.browser``: a client that is that browser on every layer (TLS and
    #: HTTP/2 handshake, client hints, header order), for an upstream that
    #: refuses anything else. Needs scroll-kit[browser]. ``self.http`` stays the
    #: client that says who it is.
    browser_user_agent: str | None = None
    #: The brands in the browser's client hints: "Chromium" for a Chromium
    #: build, "Chromium,Google Chrome" for Chrome itself.
    browser_brands: str = "Chromium"
    #: Default headers of the browser client that differ from stock Chromium's, as a JSON object.
    browser_headers: dict[str, str] = {}

    otel_endpoint: str | None = None
