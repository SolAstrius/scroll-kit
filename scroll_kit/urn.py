# SPDX-License-Identifier: Apache-2.0
"""Names and where their bytes live.

A ``Urn`` knows its canonical spelling and its storage stem. Every key a service
writes is derived from the stem in one place, so ``raw/``, ``text/``, ``meta/``
and ``content/`` cannot disagree between the service that writes them and the
reader that looks for them.

``RegistryUrn`` takes both the parse and the stem from the shared URN registry
(``registry.py``, generated from base-images/shared/scroll_urn.py). A source that
is a row in the registry needs no URN code at all. A source whose names need more
(a lookup key that is not the canonical name, a draft revision, an alias) writes
its own subclass and still inherits the key layout.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from typing import Any, ClassVar, Self

from . import registry
from .errors import Malformed, WrongResolver

#: RFC 8141 s2: r-, q- and f-components after the assigned name. s3.1 says they
#: MUST be ignored for equivalence, so they are stripped, not rejected.
_COMPONENTS = re.compile(r"(\?\+|\?=|#)")


def sanitize(s: str) -> str:
    """The registry's ``{field|path}`` filter, so keys agree with reader-svc."""
    return re.sub(r'[/\\:*?"<>|]', "_", s)


def strip_components(raw: str) -> tuple[str, dict[str, str]]:
    """Split ``urn:x:y?+r?=q#f`` into the assigned name and its components."""
    m = _COMPONENTS.search(raw)
    if not m:
        return raw, {}
    head, rest = raw[: m.start()], raw[m.start():]
    parts: dict[str, str] = {}
    for sep, body in re.findall(r"(\?\+|\?=|#)([^?#]*)", rest):
        parts[{"?+": "r", "?=": "q", "#": "f"}[sep]] = body
    return head, parts


def split(raw: str) -> tuple[str, str]:
    """``urn:NID:NSS`` -> (nid lowercased, nss). Raises Malformed."""
    if not raw.lower().startswith("urn:"):
        raise Malformed(f"not a URN: {raw!r}", urn=raw)
    parts = raw.split(":", 2)
    if len(parts) < 3 or not parts[1] or not parts[2]:
        raise Malformed(f"expected urn:<nid>:<nss>, got {raw!r}", urn=raw)
    return parts[1].lower(), parts[2]


class Urn(ABC):
    """One name of one thing. Subclasses decide parsing and the stem."""

    #: The namespace this class owns.
    nid: ClassVar[str]
    #: Other NIDs it answers for (doi-dl answers urn:arxiv too).
    aliases: ClassVar[tuple[str, ...]] = ()

    #: RFC 8141 components of the spelling that was parsed (r, q, f). Not part
    #: of identity; kept so a resolver can read hints like ?+format=epub.
    components: dict[str, str]

    @classmethod
    @abstractmethod
    def parse(cls, raw: str) -> Self:
        """Parse a URN or a bare native identifier. Raises Malformed or WrongResolver."""

    @abstractmethod
    def nss(self) -> str:
        """The namespace-specific string, canonically spelled."""

    @abstractmethod
    def stem(self) -> str:
        """Storage stem, e.g. ``sefaria/Genesis.1``. Keys are derived from it."""

    @classmethod
    def owns(cls, nid: str) -> bool:
        return nid == cls.nid or nid in cls.aliases

    @classmethod
    def check_nid(cls, raw: str) -> tuple[str, str]:
        """Split and refuse other namespaces before judging the shape.

        Namespace before shape: urn:anna:abc is short *and* someone else's, and
        calling it malformed sends the caller hunting for a typo that is not there.
        """
        if raw.lower().startswith("urn:") and raw.count(":") >= 1:
            nid = raw.split(":", 2)[1].lower()
            if nid and not cls.owns(nid):
                raise WrongResolver(f"urn:{nid}: is not served here (this service owns urn:{cls.nid}:)", urn=raw)
        return split(raw)

    def canonical(self) -> str:
        return f"urn:{self.nid}:{self.nss()}"

    # -- keys -----------------------------------------------------------------

    def raw_key(self, fmt: str) -> str:
        return f"raw/{self.stem()}.{fmt}"

    def text_key(self) -> str:
        return f"text/{self.stem()}.txt"

    def content_key(self) -> str:
        return f"content/{self.stem()}.json"

    def meta_key(self) -> str:
        return f"meta/{self.stem()}.json"

    def extra_key(self, name: str, ext: str) -> str:
        """A further held form of the same thing (tvtropes' sanitized html/)."""
        return f"{name}/{self.stem()}.{ext}"

    def alias_key(self) -> str:
        """Where the canonical name learned for this spelling is remembered."""
        return f"alias/{self.stem().lower()}.json"

    def filename(self, fmt: str) -> str:
        return f"{sanitize(self.nss())}.{fmt}"

    # -- identity ---------------------------------------------------------------

    def __str__(self) -> str:
        return self.canonical()

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.canonical()!r})"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Urn) and other.canonical() == self.canonical()

    def __hash__(self) -> int:
        return hash(self.canonical())


class RegistryUrn(Urn):
    """A URN whose fields and stem come from the shared registry row for ``nid``.

    Bare identifiers are accepted and read as ``urn:<nid>:<bare>``.
    """

    def __init__(self, parsed: registry.Urn, components: dict[str, str] | None = None):
        self._parsed = parsed
        self.components = components or {}

    @classmethod
    def parse(cls, raw: str) -> Self:
        text = (raw or "").strip()
        if not text:
            raise Malformed("empty identifier")
        name, components = strip_components(text)
        if not name.lower().startswith("urn:"):
            name = f"urn:{cls.nid}:{name}"
        nid, nss = cls.check_nid(name)
        parsed = registry.parse_urn(f"urn:{nid}:{nss}")
        if parsed is None:
            raise Malformed(f"{name!r} does not fit any shape the urn:{cls.nid} registry row allows", urn=raw)
        return cls(parsed, components)

    @property
    def fields(self) -> dict[str, str]:
        return dict(self._parsed.fields)

    def __getattr__(self, item: str) -> Any:
        fields = self.__dict__.get("_parsed")
        if fields is not None and item in fields.fields:
            return fields.fields[item]
        raise AttributeError(item)

    def nss(self) -> str:
        return self._parsed.raw.split(":", 2)[2]

    def canonical(self) -> str:
        return f"urn:{self._parsed.nid}:{self.nss()}"

    def stem(self) -> str:
        return self._parsed._stem()

    @property
    def web_url(self) -> str | None:
        return self._parsed.web_url
