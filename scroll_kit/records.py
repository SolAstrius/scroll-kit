# SPDX-License-Identifier: Apache-2.0
"""What a source service tells the library, as data.

``Ingest`` is contract ``scroll-ingest/1``: the one payload a -dl service sends
to library-svc after it stores something. The field names are library-svc's own
(``BookCreate`` for the record, ``LinkIn`` for relations, ``files``/``file_names``
for the digests), so the receiving side maps nothing.

Additive changes keep the contract number; a removed or retyped field bumps it.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .lang import to_iso3

CONTRACT = "scroll-ingest/1"


class Record(BaseModel):
    """What the source says about the thing. Unset means "the source did not say"."""

    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    title_alt: list[str] | None = None
    authors: str | None = None
    language: list[str] | None = None
    format: str | None = None
    year: int | None = None
    edition: str | None = None
    publisher: str | None = None
    description: str | None = None
    size_bytes: int | None = None
    page_count: int | None = None
    word_count: int | None = None
    content_type: str | None = None
    status: str | None = None
    cover_urls: list[str] | None = None
    added_date: dt.date | None = None
    creation_from: int | None = None
    creation_to: int | None = None
    creation_basis: str | None = None
    creation_source: str | None = None
    creation_note: str | None = None
    #: Everything else the source said, under the source's own key names.
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("language", mode="before")
    @classmethod
    def _iso3(cls, v: Any) -> list[str] | None:
        # One normaliser for every source; two is how a book ends up both ger and deu.
        if v is None:
            return None
        out = to_iso3(v)
        return out or None

    @field_validator("title", "authors", "description", "publisher", mode="before")
    @classmethod
    def _text(cls, v: Any) -> Any:
        # Postgres text cannot hold NUL, and one in a description used to sink the upsert.
        if isinstance(v, str):
            v = v.replace("\x00", "").strip()
            return v or None
        return v


class Identifier(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: str
    value: str


class Relation(BaseModel):
    """A claim the source makes about this thing and another. library-svc's LinkIn, minus from_urn."""

    model_config = ConfigDict(extra="forbid")

    relation: str
    to_urn: str | None = None
    #: Bibliographic detail for a target that has no URN yet.
    to_ref: dict[str, Any] | None = None
    basis: str = "external"
    #: ``family/rule@n`` then a sentence: which procedure produced the claim.
    basis_comment: str | None = None
    evidence: str | None = None
    confidence: str | None = None
    qualifiers: dict[str, Any] | None = None
    target_json: dict[str, Any] | None = None
    to_target_json: dict[str, Any] | None = None
    stated_at_urn: str | None = None
    status: str = "candidate"

    @model_validator(mode="after")
    def _target(self) -> Relation:
        if not self.to_urn and not self.to_ref:
            raise ValueError("a relation needs to_urn or to_ref")
        return self


class FileRef(BaseModel):
    """One stored object and its digests. library-svc keys files by sha256."""

    model_config = ConfigDict(extra="forbid")

    key: str
    format: str
    size_bytes: int
    sha256: str
    md5: str | None = None
    sha1: str | None = None
    content_type: str | None = None
    #: primary | text | content | <extra name>
    role: str = "primary"


class Ingest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contract: str = CONTRACT
    urn: str
    source: str
    service: str
    record: Record
    identifiers: list[Identifier] = Field(default_factory=list)
    relations: list[Relation] = Field(default_factory=list)
    files: list[FileRef] = Field(default_factory=list)
    #: Other spellings that led here (a miscased name, a renamed page, an
    #: unversioned draft). They name the same thing; library-svc records them.
    aliases: list[str] = Field(default_factory=list)
    fetched_at: dt.datetime
    #: True when this came from re-describing held bytes, not from the upstream.
    rebuilt: bool = False


@dataclass
class Held:
    """What is stored for a URN, as read back from its meta object."""

    urn: str
    record: Record
    format: str
    #: format or role -> object key: {"pdf": "raw/...", "txt": "text/...", "html": "html/..."}
    objects: dict[str, str]
    files: list[FileRef]
    identifiers: list[Identifier]
    relations: list[Relation]
    fetched_at: dt.datetime
    meta_version: int
    cached: bool
    #: Served although expired, because the refetch failed.
    stale: bool = False
    extra: dict[str, Any] = field(default_factory=dict)
    #: The format the request that produced this asked for. Not stored: it
    #: lets a finished job link what its caller wanted, not the primary.
    wanted: str | None = None

    @property
    def key(self) -> str:
        return self.objects[self.format]

    @property
    def size_bytes(self) -> int:
        for f in self.files:
            if f.role == "primary":
                return f.size_bytes
        return self.record.size_bytes or 0

    @property
    def age_s(self) -> int:
        return int((dt.datetime.now(dt.UTC) - self.fetched_at).total_seconds())

    def to_meta(self) -> dict[str, Any]:
        return {
            "kit": 1,
            "urn": self.urn,
            "format": self.format,
            "objects": self.objects,
            "record": self.record.model_dump(mode="json", exclude_none=True),
            "files": [f.model_dump(mode="json", exclude_none=True) for f in self.files],
            "identifiers": [i.model_dump(mode="json") for i in self.identifiers],
            "relations": [r.model_dump(mode="json", exclude_none=True) for r in self.relations],
            "fetched_at": self.fetched_at.isoformat(),
            "meta_version": self.meta_version,
            "extra": self.extra,
        }

    @classmethod
    def from_meta(cls, meta: dict[str, Any], *, cached: bool = True) -> Held:
        return cls(
            urn=meta["urn"],
            record=Record.model_validate(meta.get("record") or {}),
            format=meta["format"],
            objects=dict(meta["objects"]),
            files=[FileRef.model_validate(f) for f in meta.get("files") or []],
            identifiers=[Identifier.model_validate(i) for i in meta.get("identifiers") or []],
            relations=[Relation.model_validate(r) for r in meta.get("relations") or []],
            fetched_at=dt.datetime.fromisoformat(meta["fetched_at"]),
            meta_version=int(meta.get("meta_version") or 0),
            cached=cached,
            extra=dict(meta.get("extra") or {}),
        )

    def summary(self) -> dict[str, Any]:
        """The fields every resolver route reports alongside a link."""
        r = self.record
        return {
            "urn": self.urn,
            "format": self.format,
            "title": r.title,
            "authors": r.authors,
            "language": r.language,
            "size_bytes": self.size_bytes,
            "cached": self.cached,
            "stale": self.stale or None,
            "age_s": self.age_s,
        }
