# SPDX-License-Identifier: Apache-2.0
"""scroll-kit: the framework Scroll source services are built on.

A service is one ``Resolver`` subclass and ``serve(resolver)``. See README.md.
"""

__version__ = "0.3.0"

from .app import run, serve  # noqa: E402
from .errors import (  # noqa: E402
    AccessDenied,
    Conflict,
    Gone,
    Malformed,
    NotFound,
    NotSupported,
    Pending,
    QuotaExceeded,
    ScrollError,
    Throttled,
    Unavailable,
    Upstream,
    WrongResolver,
)
from .jobs import Progress  # noqa: E402
from .library import Library  # noqa: E402
from .records import CONTRACT, FileRef, Held, Identifier, Ingest, Record, Relation  # noqa: E402
from .resolver import ChildrenPage, Extra, Fetched, Report, Resolver, SearchPage, content_type_for  # noqa: E402
from .settings import KitSettings  # noqa: E402
from .store import Digests, Missing, S3Store, Spool, Store  # noqa: E402
from .urn import RegistryUrn, Urn, sanitize, strip_components  # noqa: E402

__all__ = [
    "CONTRACT", "AccessDenied", "ChildrenPage", "Conflict", "Digests", "Extra", "Fetched", "FileRef", "Gone",
    "Held", "Identifier", "Ingest", "KitSettings", "Library", "Malformed", "Missing", "NotFound", "NotSupported",
    "Pending", "Progress", "QuotaExceeded", "Record", "RegistryUrn", "Relation", "Report", "Resolver", "S3Store",
    "ScrollError", "SearchPage", "Spool", "Store", "Throttled", "Unavailable", "Upstream", "Urn", "WrongResolver",
    "__version__", "content_type_for", "run", "sanitize", "serve", "strip_components",
]
