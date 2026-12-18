# GENERATED — do not edit here.
# Source: base-images/shared/scroll_urn.py  sha256:2516a8117069dd21
# Change it there and run base-images/shared/sync.sh.

"""URN sources: the registry lives in the database; this is the client.

The rows are in ``urn_sources``, so adding a source is an INSERT rather than an
edit in five repos followed by five rebuilds. What stays here is the part that
almost never changes: splitting an NSS into fields and filling a key template.
Data in the database, interpreter in code.

The SEED below is the same data compiled in, and it matters for one reason: every
read in the system funnels through reader-svc, and reader-svc needs the registry
to answer at all. If it could only learn the registry by asking library-svc, then
library-svc being down would mean no book can be read — a config lookup turned
into a hard dependency of the entire library. So a service boots on the seed,
refreshes from the database when it can, and refetches on an unknown NID, which
is what makes an INSERT take effect without a restart.


This replaces four hand-maintained copies of the same knowledge — the gateway's
two routing dicts, reader-svc's ``match`` over NIDs, and library-svc's
self-described "minimal copy from reader-svc", which had already drifted to a
different length.

Three kinds of source, and the distinction is what content *is*:

``document``
    Bytes on S3, fetched from an upstream by a -dl service and extracted by
    reader-svc. Everything the library held until now.

``virtual``
    No bytes anywhere. The text is generated on request by the owning service —
    an entity's description, its aliases, the claims made about it. Addressable,
    readable, annotatable and indexable exactly like a document, because the
    pipeline only ever asks for sections.

``external``
    Named and served by a registry we borrow from. ``urn:wikidata:Q7276394``
    identifies the RETMA designation system — and is readable, because the
    registry has an API: ``api`` says where to fetch it and ``renderer`` says
    which builtin turns the response into sections. Some source-specific code is
    unavoidable; naming it in the row keeps it to one place and visible.

The key layout for documents is unchanged and remains the shared convention:
``raw/<stem>.<ext>``, ``text/<stem>.txt``, ``content/<stem>.json``,
``meta/<stem>.json``, ``ocr/<stem>.json``, ``pages/<stem>_p<n>.png``,
``covers/<stem>.jpg``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote


#: Identifier registries (an OCLC number, an ISBN, an Open Library key) name a
#: work or an edition, not a file. Reading one answers with the held books that
#: carry it, from library-svc's identifier lookup.
IDENTIFIER_CONTENT = "/api/external/identifier/content?urn={raw}"

__all__ = [
    "SEED", "Source", "Urn", "parse_urn", "source_for_nid", "source_for_urn",
    "sources_of_kind", "SCHEMA_VERSION", "load_sources", "registry", "Registry",
]

# Bump when the registry's shape changes, so a vendored copy can be checked
# against the module it was taken from instead of drifting quietly.
SCHEMA_VERSION = 1


#: What a ``lang`` field of a URN may hold (see parse_urn).
_LANG_FIELD = re.compile(r"[a-z]{1,4}")


def _sanitize_path(s: str) -> str:
    return re.sub(r'[/\\:*?"<>|]', "_", s)


#: A DOI arXiv minted for its own preprint: 10.48550/arXiv.<id>.
_ARXIV_DOI = re.compile(r"(?i)10\.48550/arxiv\.(.+)")


def _key_fields(source: str, fields: dict[str, str]) -> dict[str, str]:
    """The fields as the storage key sees them.

    urn:doi:10.48550/arXiv.1706.03762 and urn:arxiv:1706.03762 name one paper,
    and doi-dl fetches and files both under the bare arXiv id
    (``raw/doi/1706.03762.pdf``). Folding the DOI here keeps the two names on
    one object instead of a second copy under ``10.48550_arXiv.1706.03762``.
    Only the key folds: the URN and its fields (and so its doi.org IRI) stay
    as written.
    """
    if source == "doi" and (m := _ARXIV_DOI.fullmatch(fields.get("doi", ""))):
        return {**fields, "doi": m.group(1)}
    return fields


@dataclass(frozen=True)
class Source:
    """One URN namespace, and everything the stack needs to know about it."""

    nid: str
    #: Short name as it appears in books.source.
    name: str
    #: document | virtual | external
    kind: str
    #: Which service owns it. A config key, not a URL — every service resolves
    #: URLs from its own settings, and baking one in here would make the registry
    #: deployment-specific.
    service: str | None = None
    #: Field names the NSS splits into. Several variants are tried in order of
    #: part count, which is how urn:mw:domain:title and urn:mw:domain:lang:title
    #: coexist without a special case in the parser.
    variants: tuple[tuple[str, ...], ...] = ((),)
    #: A literal first segment the NSS must carry and which is then discarded
    #: (urn:royalroad:fiction:12345).
    literal: str | None = None
    #: S3 stem template for documents. Fields wrapped in {} are substituted;
    #: {name|path} sanitizes for use as a path segment.
    stem: str | None = None
    #: Default raw extension when the catalog does not record a format.
    raw_ext: str | None = None
    #: Sources whose page images are rendered (PDF/DJVU scans).
    has_pages: bool = False
    #: Where a human can go and look.
    web: str | None = None
    #: Where a machine can fetch the content, for external sources.
    api: str | None = None
    #: The IRI this name has in RDF, as a template over the same fields.
    #:
    #: A URN is a legal RDF subject, but it is OUR name — nobody else's graph
    #: uses it, so a federated query joins on nothing. The registry that minted
    #: an identifier already has an IRI for it, and for the big ones Wikidata
    #: publishes the mapping itself (P1921, "formatter URI for RDF resource":
    #: urn:ISBN:$1 for ISBN-13, http://www.worldcat.org/oclc/$1 for OCLC). So the
    #: URN stays the identity and the IRI is DERIVED — one template per source
    #: rather than a second name stored on every record.
    #:
    #: Left None for our own names until a base IRI is chosen. Deriving it later
    #: is a re-export; publishing HTTP names now and moving the domain later is
    #: not, which is why this is a template and not a column of stored strings.
    rdf_uri: str | None = None
    #: Which builtin renders that response into sections.
    renderer: str | None = None
    #: How long fetched external content stays good, in seconds. Per source
    #: because registries move at different speeds: a Wikidata item gets edited,
    #: an ISBN does not. None means no expiry.
    ttl_seconds: int | None = None
    #: Where to GET sections, for anything that is not bytes on S3. A path
    #: template joined to whatever base ``service`` resolves to in the caller's
    #: own settings — so routing is data, and reader-svc never needs to know what
    #: a Wikidata claim is or how an entity is rendered. Adding a source becomes
    #: a row plus an endpoint that returns {"sections": [...]}.
    content_path: str | None = None
    #: Other NIDs that resolve here (arxiv is fetched by doi-dl and stored under
    #: the doi stem, so it must share the key layout or reads 404).
    aliases: tuple[str, ...] = ()
    notes: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


SEED: tuple[Source, ...] = (
    # ---- documents: bytes on S3 -------------------------------------------
    Source("anna", "anna", "document", "annas_dl", (("hash",),),
           stem="annas/{hash}", raw_ext="epub", has_pages=True),
    Source("ia", "ia", "document", "ia_dl", (("identifier",),),
           stem="ia/{identifier}", raw_ext="pdf", has_pages=True),
    Source("royalroad", "royalroad", "document", "royalroad_dl",
           (("fiction_id",),), literal="fiction",
           stem="royalroad/{fiction_id}", raw_ext="epub"),
    Source("flibusta", "flibusta", "document", "flibusta_dl", (("id",),),
           stem="flibusta/{id}", raw_ext="fb2", has_pages=False,
           web="https://flibusta.is/b/{id}",
           notes="Flibusta's own book id. Served from the RuTracker FB2 "
                 "collection held locally, not from the site: search is the "
                 "ClickHouse table flibusta.books, a download is one member "
                 "read out of a local zip. Not a registered NID."),
    # Any file inside a RuTracker torrent, books or not. Served by torrent-mcp
    # itself, which adds the topic to rqbit
    # with only that file selected, streams it and stores it in raw/.
    # Any torrent, by the infohash a magnet carries (xt=urn:btih:). Reaches what
    # no catalogue lists: Sonarr's and Radarr's grabs, a magnet someone pasted.
    # Same file rule as urn:rutracker: the path inside the torrent, root folder
    # included. A video file reads as its subtitles (torrent-mcp
    # /urn/{urn}/sections, only the subtitle chunks fetched); nothing is stored
    # but the extracted text.
    Source("btih", "btih", "document", "torrent_dl",
           (("hash", "path"),),
           stem="btih/{hash}/{path|path}", raw_ext="bin", has_pages=False,
           web="magnet:?xt=urn:btih:{hash}",
           notes="urn:btih:<infohash>:<path>. infohash = the torrent's v1 "
                 "BitTorrent infohash, 40 hex, as in a magnet's xt=urn:btih:; "
                 "path = the file inside the torrent, root folder included. "
                 "Served by torrent-mcp: a video file reads as its subtitle "
                 "track without the video being downloaded. 'btih' is the "
                 "informal namespace magnet links use, not an IANA-registered NID."),
    Source("nyaa", "nyaa", "document", "torrent_dl",
           (("id", "path"),),
           stem="nyaa/{id}/{path|path}", raw_ext="bin", has_pages=False,
           web="https://nyaa.si/view/{id}",
           notes="urn:nyaa:<id>:<path>. id = the nyaa.si torrent id (/view/<id>); "
                 "path = the file inside the torrent, root folder included. "
                 "Served by torrent-mcp like urn:btih:. Not a registered NID."),
    Source("rutracker", "rutracker", "document", "torrent_dl",
           (("topic", "path"),),
           stem="rutracker/{topic}/{path|path}", raw_ext="bin", has_pages=True,
           web="https://rutracker.org/forum/viewtopic.php?t={topic}",
           notes="urn:rutracker:<topic>:<path>. topic = the раздача id (t= in "
                 "the forum URL), stable across re-uploads that change the "
                 "infohash; path = the file inside the torrent, root folder "
                 "included, exactly as rutracker.files spells path/name. "
                 "Unicode kept, only % # ? percent-encoded; a fully encoded "
                 "RFC 8141 spelling is accepted by torrent-mcp. The file is in "
                 "the NSS because RFC 8141 leaves q- and f-components out of "
                 "equivalence. A location name, not a content name: the bytes "
                 "fetched carry md5/sha256 in the S3 object metadata. Not a "
                 "registered NID."),
    Source("mw", "mediawiki", "document", "mediawiki_dl",
           (("domain", "title"), ("domain", "lang", "title")),
           stem="mediawiki/{domain}/{title|path}", raw_ext="txt",
           # A wiki page's own URL is its IRI, and every one of these is a live
           # page — 149 Wikisource records had no addressable form at all
           # because this template was simply never filled in.
           web="https://{domain}/wiki/{title|url}"),
    Source("cts", "perseus", "document", "perseus_dl", (("cts_urn",),),
           stem="perseus/{raw|colonless}", raw_ext="xml",
           notes="the whole URN is the identifier, colons included"),
    Source("sefaria", "sefaria", "document", "sefaria_dl", (("reference",),),
           stem="sefaria/{reference|path}", raw_ext="json"),
    Source("amdm", "amdm", "document", "amdm_dl",
           (("artist", "song_id", "slug"),),
           stem="amdm/{artist}_{song_id}_{slug}", raw_ext="json"),
    Source("doi", "doi", "document", "doi_dl", (("doi",),),
           # {doi|url} not {doi}: a DOI carries a "/" and doi.org needs it
           # literal — %2F resolves to nothing.
           rdf_uri="https://doi.org/{doi|url}",
           extra={"wikidata_item": "Q25670", "id_property": "P356", "label": "DOI"},
           stem="doi/{doi|slash}", raw_ext="pdf",
           # Page rendering has never been wired up for DOI PDFs. Whether it
           # should be is a decision, not a refactor: left as it was.
           has_pages=False,
           aliases=("arxiv",),
           notes="arxiv shares this stem: doi-dl fetches both"),
    Source("feed", "feed", "document", "feed_dl", (("provider", "article_id"),),
           stem="feed/{provider}/{article_id}", raw_ext="html"),
    Source("said", "said", "document", "library", (("said",),),
           # The only source whose name IS its content: an upload has no
           # provenance to record, so it is filed under its own digest. Served
           # by library-svc rather than a -dl, because there is no upstream to
           # fetch from — the bytes are already here.
           stem="said/{said}", raw_ext="bin", has_pages=False,
           notes="urn:said: is IANA-registered (2026-03-16, Trust over IP): a "
                 "CESR-coded digest, where the leading character names the "
                 "algorithm (I = SHA2-256). Every stored object has one, so it "
                 "doubles as the content identity of records named by their "
                 "provenance — the same file under a DOI and an md5 is one "
                 "SAID, and the gateway canonicalises urn:said: to whichever "
                 "record holds the bytes."),
    Source("maps", "maps", "document", "atlas_dl",
           (("provider", "set"),),
           # A tile set is one document; a region on it is a fragment
           # (urn:maps:osm:standard#37UDB17 — any scheme geo-svc serves, a tile
           # z/x/y, or bbox=w,s,e,n), never a row of its own. The raw png is the
           # world overview; `renderer` says atlas-dl draws every page image.
           stem="maps/{provider}/{set}", raw_ext="png", has_pages=False,
           renderer="atlas",
           notes="NOT a registered NID; the same squat as urn:mw:. "
                 "urn:maps:<provider>:<set>: the set is the document, held as a "
                 "descriptor plus a z2 overview, tiles fetched as regions are read "
                 "and kept forever. The fragment names a region in any served "
                 "grid scheme, a tile z/x/y, bbox=w,s,e,n or lat,lon; "
                 "&size=N sets the render size. Exports as a WebP-compressed "
                 "Cloud-Optimized GeoTIFF with the frame exact."),
    Source("pwid", "pwid", "document", "pwid_dl",
           (("nss",),),
           # The NSS is archive:time:precision:uri and cannot be split on ":"
           # (the timestamp and the URI carry their own), so it stays whole and
           # pwid-dl parses it by shape.
           stem="pwid/{nss|path}", raw_ext="html", has_pages=False,
           web="https://{nss}",
           notes="urn:pwid: is IANA-registered (2022-11-15, Royal Danish "
                 "Library) for archived web pages: "
                 "urn:pwid:<archive-domain>:<archival-time>:<page|part>:<uri>. "
                 "PWIDs are not assigned by an authority — they are computed "
                 "from the facts of a capture, so our own archive mints its "
                 "own. 'part' is the stored file as harvested, 'page' the "
                 "resource with its subresources assembled."),
    Source("ietf", "ietf", "document", "ietf_dl",
           (("series", "ident"),),
           stem="ietf/{series}/{ident}", raw_ext="txt",
           # Only page *images* hang off has_pages, and an RFC has none. Its text
           # does carry \f page breaks — 90 of them in RFC 8620, matching its 90
           # declared pages — so page-anchored citation comes from the bytes.
           has_pages=False,
           web="https://www.rfc-editor.org/info/rfc{ident}",
           notes="urn:ietf: is IANA-registered (RFC 2648) and adopted verbatim, "
                 "not invented here. The whole URN is case-insensitive. Series: "
                 "rfc and id are documents; bcp/std/fyi are subseries numbers that "
                 "stand for a set of RFCs and resolve to members rather than bytes; "
                 "urn:ietf:params: (RFC 3553) is the protocol-registry subtree and "
                 "is refused, not fetched."),

    Source("tvtropes", "tvtropes", "document", "tvtropes_dl",
           (("nss",),),
           # The NSS is the wiki's native name, "Main/ChekhovsGun", carried
           # through whole. RFC 8141 s2.2 added "/" to the NSS for exactly this
           # ("effectively makes it possible to encapsulate hierarchical names
           # from non-URN identifier systems", with urn:example:1/406/47452/2 as
           # the illustration), so splitting it onto ":" would be re-encoding a
           # name that needs no re-encoding.
           stem="tvtropes/{nss}", raw_ext="html",
           # Folders and headings are the page's own divisions, so citation is
           # structural and needs no page images.
           has_pages=False,
           web="https://tvtropes.org/pmwiki/pmwiki.php/{nss|url}",
           # Bindings as data. Which namespace names a thing, what type that
           # thing is, whose scheme it belongs to and which Wikidata property
           # resolves it are facts about this source, not about the gateway —
           # so they live in the row and an operator can correct them with an
           # UPDATE instead of a rebuild.
           extra={
               "mints_entity_for_kind": "trope",
               "entity_type": "motif",
               "scheme_urn": "urn:wikidata:Q2537428",
               "scheme_label": "TV Tropes",
               # Namespaces are a different vocabulary from tropes and get their
               # own scheme, which already exists with 27 members. A namespace is
               # a CONTAINER: it is named after a concept but is not that
               # concept, the same way Wikidata keeps Category:Literature apart
               # from literature (Q8242) and links them with P301 rather than an
               # equivalence. So a namespace *denotes* its topic and never
               # same_as it.
               "namespace_scheme_urn": "urn:scroll:entity:tv-tropes-namespaces",
               "namespace_scheme_label": "TV Tropes namespaces",
               "id_property": "P6839",
           },
           notes="NOT a registered NID, and RFC 8141 s1 is explicit that this "
                 "makes it not a URN: 'the syntactical correctness of a name "
                 "starting with urn: is not sufficient to make it a URN'. It is "
                 "a well-formed URI under the urn: scheme, squatting an "
                 "unregistered NID — the same deviation urn:anna:, urn:mw:, "
                 "urn:amdm:, urn:feed:, urn:royalroad:, urn:wikidata: and "
                 "urn:scroll: already make here. There is no compliant "
                 "alternative that keeps a readable name: RFC 8141 s5.2 makes "
                 "informal NIDs IANA-assigned digits (urn-7), and s5.1(4) bans "
                 "the X- prefix that RFC 3406 had allowed for experiments, so "
                 "the urn: scheme has no private-use range at all. "
                 "'tvtropes' does satisfy every syntactic rule (s2 ABNF, and "
                 "s5.1's four constraints), so it is registrable in principle "
                 "via the s6.2 Expert Review process — though s5.1 warns about "
                 "strings that might be construed as trademarks, and the "
                 "assigning authority would properly be TVTropes. "
                 "NSS EQUIVALENCE IS CASE-INSENSITIVE for this namespace. RFC "
                 "8141 s3.1 makes the NSS case-sensitive by default and permits "
                 "a namespace to declare otherwise where that only removes "
                 "false negatives; the wiki resolves names case-insensitively, "
                 "so declaring it matches the thing being named. Pages are also "
                 "renamed behind redirects, so the canonical spelling is "
                 "whatever the fetched page reports and tvtropes-dl re-pins it. "
                 "robots.txt allows a generic agent (Allow: / for User-agent: *) "
                 "while signalling ai-train=no: held for reading and search, "
                 "which is the use it grants."),

    Source("cyberleninka", "cyberleninka", "document", "leninka_dl",
           (("slug",),),
           stem="cyberleninka/{slug}", raw_ext="html",
           # The recognised text is in the article page itself. The PDF is
           # another format of the same article (raw/cyberleninka/<slug>.pdf),
           # fetched when asked for; page images have not been wired up for it.
           has_pages=False,
           web="https://cyberleninka.ru/article/n/{slug}",
           notes="NOT a registered NID; the same squat as urn:mw:. The slug is "
                 "the last segment of cyberleninka.ru/article/n/<slug>. "
                 "CyberLeninka made it from the title once and froze it: "
                 "onkoimmunologiya-gemoblasto3y belongs to a record whose title "
                 "reads 'гемобластозы', so a slug is never shown as a title, "
                 "matched on or rebuilt. Case-sensitive. The site's numeric id "
                 "also resolves (/article/n/<num> redirects to the slug) and "
                 "leninka-dl records it as another spelling. The page states no "
                 "DOI and most articles have none; leninka-dl links the ones it "
                 "can establish to urn:doi: as the same text (DataCite for the "
                 "DOIs CyberLeninka registered itself, a DOI printed in the "
                 "article's header checked against its registry record, "
                 "otherwise an agreeing Crossref record in the same journal "
                 "and year). CC BY, so attribution is owed on export."),

    # ---- virtual: generated, never stored ----------------------------------
    Source("scroll", "scroll", "virtual", "library",
           (("kind", "ident"),),
           content_path="/api/scroll/content?urn={raw}",
           notes="entities, schemes, operators, annotations and links. Text is "
                 "rendered on request from the database, so it cannot go stale; "
                 "there is no raw file and never will be."),

    # ---- external: named elsewhere, resolved for display -------------------
    Source("telegram", "telegram", "external", "library", (("cid",),),
           literal="channel", stem="telegram/{cid}", ttl_seconds=24 * 3600,
           content_path="/api/external/telegram/content?urn={raw}",
           notes="the namespace of the heliogram Telegram archive, borrowed "
                 "unchanged. Only urn:telegram:channel:<cid> is a document: a "
                 "channel Scroll follows, rendered by library-svc from that "
                 "archive, one section per post. Every user:/group: name is unreadable on purpose."),
    Source("wikidata", "wikidata", "external", "library", (("qid",),),
           rdf_uri="http://www.wikidata.org/entity/{qid}",
           # Special:EntityPage/ rather than /wiki/, because it 301s correctly
           # for BOTH kinds of Wikidata name. /wiki/Q4352783 works, but
           # /wiki/P6839 is a 404 — a property lives at /wiki/Property:P6839 —
           # and properties are worth naming: urn:wikidata:P6839 is "TV Tropes
           # ID", which is what makes a qualifier like "under which property
           # does this sameness hold" an addressable thing rather than a token.
           web="https://www.wikidata.org/wiki/Special:EntityPage/{qid}",
           api="https://www.wikidata.org/w/api.php?action=wbgetentities"
               "&ids={qid}&format=json&props=labels|descriptions|aliases|claims",
           renderer="wikidata",
           # Cached under the same content/{stem}.json convention as extracted
           # documents, so the existing mechanism does the work; a week, because
           # items are edited but not minute to minute.
           stem="wikidata/{qid}", ttl_seconds=7 * 24 * 3600,
           content_path="/api/external/wikidata/content?urn={raw}",
           notes="identity borrowed wholesale. Not an IANA-registered NID — a "
                 "deliberate deviation, recorded rather than discovered later."),
    # ---- external: identifier systems the catalog already records ----------
    #
    # These exist so an identifier can be an ENDPOINT. book_identifiers has held
    # 90,564 of them for a long time, but with no NID they could only ever link
    # our records to each other — nothing could point outward, at OpenLibrary or
    # WorldCat or Wikidata. Every rdf_uri below is Wikidata's own P1921 for the
    # matching property, so the RDF form is theirs rather than our guess.
    Source("x-pdf", "x-pdf", "external", None, (("fingerprint",),),
           # Hypothesis's name for an annotated PDF, and not ours to design:
           # PDF.js computes it as the first element of the trailer /ID, or the
           # MD5 of the first 1024 bytes when there is none, and every annotation
           # made on a local copy is filed under it. That is what makes a purely
           # local reading — a file mailed round a seminar, never on the web —
           # findable at all.
           web="https://hypothes.is/search?q=url%3A%22urn%3Ax-pdf%3A{fingerprint}%22",
           extra={"label": "PDF.js document fingerprint",
                  "computed_from": "trailer /ID, else MD5 of first 1024 bytes"},
           notes="An x-pdf name is derived from the bytes, so it is stable "
                 "forever and identical for every copy of the same file — which "
                 "is the point, and also the risk: two DIFFERENT documents "
                 "sharing a degenerate /ID (a template, a writer that emits a "
                 "constant) collide. Check entropy before trusting a hit."),
    Source("oclc", "oclc", "external", "library", (("oclc",),),
           content_path=IDENTIFIER_CONTENT,
           web="https://search.worldcat.org/title/{oclc}",
           rdf_uri="http://www.worldcat.org/oclc/{oclc}",
           extra={"wikidata_item": "Q846596", "id_property": "P243",
                  "label": "OCLC number"}),
    Source("ol", "openlibrary", "external", "library", (("kind", "id"),),
           content_path=IDENTIFIER_CONTENT,
           # The kind is IN the name, because OpenLibrary has no single URL for
           # both: /works/OL…W and /books/OL…M each 200, a bare id 404s. The
           # same distinction DERIVE_RULES flattened — a work is not an edition,
           # and a name that cannot tell them apart invites the same mistake.
           web="https://openlibrary.org/{kind}/{id}",
           rdf_uri="https://openlibrary.org/{kind}/{id}",
           extra={"wikidata_item": "Q1201876", "id_property": "P648",
                  "label": "Open Library ID"}),
    Source("ocaid", "ocaid", "external", "library", (("ocaid",),),
           content_path=IDENTIFIER_CONTENT,
           web="https://archive.org/details/{ocaid}",
           rdf_uri="https://archive.org/details/{ocaid}",
           extra={"wikidata_item": "Q461", "id_property": "P724",
                  "label": "Internet Archive ID"}),
    Source("lccn", "lccn", "external", "library", (("lccn",),),
           content_path=IDENTIFIER_CONTENT,
           web="https://lccn.loc.gov/{lccn}",
           rdf_uri="http://id.loc.gov/authorities/names/{lccn}",
           extra={"wikidata_item": "Q620946", "id_property": "P1144",
                  "label": "LCCN"}),
    Source("goodreads", "goodreads", "external", None, (("goodreads",),),
           web="https://www.goodreads.com/book/show/{goodreads}",
           extra={"wikidata_item": "Q2359213", "id_property": "P2969",
                  "label": "Goodreads edition ID"}),
    Source("gbooks", "gbooks", "external", None, (("gbooks",),),
           web="https://books.google.com/books?id={gbooks}",
           extra={"wikidata_item": "Q206033", "id_property": "P675",
                  "label": "Google Books ID"}),
    Source("asin", "asin", "external", None, (("asin",),),
           web="https://www.amazon.com/dp/{asin}",
           extra={"wikidata_item": "Q1753278", "id_property": "P5749",
                  "label": "ASIN"}),
    Source("hathi", "hathi", "external", None, (("hathi",),),
           web="https://catalog.hathitrust.org/Record/{hathi}",
           extra={"wikidata_item": "Q3128305", "id_property": "P1844",
                  "label": "HathiTrust ID"}),
    Source("librarything", "librarything", "external", None, (("librarything",),),
           web="https://www.librarything.com/work/{librarything}",
           extra={"wikidata_item": "Q742640", "id_property": "P1085",
                  "label": "LibraryThing work ID"}),
    Source("pmid", "pmid", "external", None, (("pmid",),),
           web="https://pubmed.ncbi.nlm.nih.gov/{pmid}",
           rdf_uri="http://rdf.ncbi.nlm.nih/pubmed/{pmid}",
           extra={"wikidata_item": "Q2082879", "id_property": "P698",
                  "label": "PubMed ID"}),
    Source("issn", "issn", "external", None, (("issn",),),
           web="https://portal.issn.org/resource/ISSN/{issn}",
           rdf_uri="urn:ISSN:{issn}",
           extra={"wikidata_item": "Q131276", "id_property": "P236",
                  "label": "ISSN"}),
    Source("isbn", "isbn", "external", "library", (("isbn",),),
           content_path=IDENTIFIER_CONTENT,
           # Wikidata's own P1921 on P212 (ISBN-13) is literally "urn:ISBN:$1":
           # the RDF form of an ISBN is the URN, so here the two coincide.
           rdf_uri="urn:ISBN:{isbn}",
           extra={"wikidata_item": "Q33057", "id_property": "P212", "label": "ISBN"},
           web="https://openlibrary.org/isbn/{isbn}", ttl_seconds=30 * 24 * 3600),
    # ---- places: the two registers a place on a map is named in -----------
    #
    # Named here, not fetched: like viaf and orcid, these are somebody else's
    # identifiers for a thing, and what the row buys is that the name parses,
    # dereferences to a page a human can check, and can be the scheme of an
    # entity. geo-svc's gazetteer mints them (`/places/search`); nothing
    # downloads them.
    Source("osm", "osm", "external", None, (("nss",),),
           # The NSS is <node|way|relation>/<id> and keeps its slash, because
           # that is both what OpenStreetMap's own URLs use and what the
           # gazetteer already emits. It is type-qualified for the same reason
           # urn:mbid: is: an id is unique only within its element type, and a
           # node 1234 and a way 1234 are different things in different places.
           web="https://www.openstreetmap.org/{nss}",
           api="https://api.openstreetmap.org/api/0.6/{nss}.json",
           notes="NOT a registered NID; the same squat as urn:mw:. "
                 "urn:osm:<node|way|relation>/<id> — an OpenStreetMap element, "
                 "which for the map line is how a place with a drawn extent is "
                 "named. Wikidata's P402 is the relation id only, so no single "
                 "property maps the whole scheme; a place that is also in "
                 "GeoNames or Wikidata gets a same_as link rather than a "
                 "second name. Modern places only: an ancient site is "
                 "urn:pleiades: when that lands.",
           extra={"label": "OpenStreetMap element", "wikidata_item": "Q936"}),
    Source("geonames", "geonames", "external", None, (("id",),),
           web="https://www.geonames.org/{id}",
           # GeoNames' own Linked Data URI, and the one Wikidata's P1566
           # formatter resolves to.
           rdf_uri="https://sws.geonames.org/{id}/",
           ttl_seconds=30 * 24 * 3600,
           notes="urn:geonames:<id> — the default scheme for a modern place: "
                 "12 million populated places, admin units and features, CC BY. "
                 "Points, not polygons, and modern names only (a Roman town "
                 "appears only if a village stands there under its modern "
                 "name). The web API needs a registered username, so this row "
                 "names and dereferences but does not fetch; resolution goes "
                 "through geo-svc /places or the dump.",
           extra={"label": "GeoNames ID", "id_property": "P1566",
                  "wikidata_item": "Q830106"}),
    Source("orcid", "orcid", "external", None, (("orcid",),),
           rdf_uri="https://orcid.org/{orcid}",
           web="https://orcid.org/{orcid}", ttl_seconds=30 * 24 * 3600),
    Source("viaf", "viaf", "external", None, (("viaf",),),
           rdf_uri="http://viaf.org/viaf/{viaf}",
           web="https://viaf.org/viaf/{viaf}", ttl_seconds=30 * 24 * 3600),
)

class Registry:
    """The known sources, refreshable at runtime.

    Starts from the compiled-in seed so a service can serve reads before it has
    spoken to anything, then takes whatever the database says. Rows win: the
    database is the registry, the seed is only what lets the process start.
    """

    def __init__(self, sources: tuple[Source, ...] = ()):
        self._by_nid: dict[str, Source] = {}
        self.replace(sources or SEED)

    def replace(self, sources) -> None:
        table: dict[str, Source] = {}
        for src in sources:
            table[src.nid] = src
            for alias in src.aliases:
                table[alias] = src
        self._by_nid = table

    def get(self, nid: str) -> Source | None:
        return self._by_nid.get(nid.lower())

    def all(self) -> tuple[Source, ...]:
        seen: dict[str, Source] = {}
        for src in self._by_nid.values():
            seen[src.nid] = src
        return tuple(seen.values())

    def of_kind(self, kind: str) -> tuple[Source, ...]:
        return tuple(s for s in self.all() if s.kind == kind)


#: Process-wide registry. Replaced wholesale on refresh rather than mutated, so a
#: parse in flight never sees half a table.
registry = Registry()


def load_sources(rows) -> tuple[Source, ...]:
    """Build Source records from database rows (or any mapping of the columns)."""
    out = []
    for r in rows:
        if r.get("enabled") is False:
            continue
        variants = tuple(tuple(v) for v in (r.get("variants") or []))
        out.append(
            Source(
                nid=r["nid"], name=r["name"], kind=r["kind"], service=r.get("service"),
                variants=variants or ((),), literal=r.get("literal"),
                stem=r.get("stem"), raw_ext=r.get("raw_ext"),
                has_pages=bool(r.get("has_pages")), web=r.get("web"),
                api=r.get("api"), rdf_uri=r.get("rdf_uri"),
                renderer=r.get("renderer"), extra=dict(r.get("extra") or {}),
                ttl_seconds=r.get("ttl_seconds"),
                content_path=r.get("content_path"),
                aliases=tuple(r.get("aliases") or ()), notes=r.get("notes") or "",
            )
        )
    return tuple(out)


def source_for_nid(nid: str) -> Source | None:
    return registry.get(nid)


def sources_of_kind(kind: str) -> tuple[Source, ...]:
    return registry.of_kind(kind)


def as_rows() -> list[dict]:
    """The seed as database rows, for seeding an empty table."""
    return [
        {
            "nid": s.nid, "name": s.name, "kind": s.kind, "service": s.service,
            "variants": [list(v) for v in s.variants if v], "literal": s.literal,
            "stem": s.stem, "raw_ext": s.raw_ext, "has_pages": s.has_pages,
            "web": s.web, "api": s.api, "rdf_uri": s.rdf_uri,
            "renderer": s.renderer, "extra": s.extra,
            "ttl_seconds": s.ttl_seconds, "content_path": s.content_path,
            "aliases": list(s.aliases), "notes": s.notes,
        }
        for s in SEED
    ]


@dataclass(frozen=True)
class Urn:
    """A parsed URN: which source, and the fields its NSS carried."""

    source: str
    raw: str
    nid: str
    fields: dict[str, str] = field(default_factory=dict)
    format: str | None = None

    # Attribute access for the field names, so callers read the same as before.
    def __getattr__(self, item: str) -> Any:
        try:
            return self.__dict__["fields"][item]
        except KeyError as exc:
            raise AttributeError(item) from exc

    @property
    def spec(self) -> Source:
        found = registry.get(self.nid)
        if found is None:
            raise ValueError(f"no source registered for nid {self.nid!r}")
        return found

    @property
    def kind(self) -> str:
        return self.spec.kind

    def _stem(self) -> str:
        spec = self.spec
        if not spec.stem:
            raise ValueError(
                f"{spec.nid} is a {spec.kind} source and has no storage stem — "
                "its content is not bytes on S3."
            )
        out = spec.stem
        fields = _key_fields(spec.name, self.fields)
        for key, value in {**fields, "raw": self.raw}.items():
            out = out.replace(f"{{{key}}}", value)
            out = out.replace(f"{{{key}|path}}", _sanitize_path(value))
            out = out.replace(f"{{{key}|slash}}", value.replace("/", "_"))
            out = out.replace(f"{{{key}|colonless}}", re.sub(":", "_", value))
        if "{" in out:
            raise ValueError(f"unfilled stem template for {self.raw}: {out}")
        return out

    def raw_key(self, fmt: str | None = None) -> str:
        fmt = fmt or self.format or self.spec.raw_ext
        return f"raw/{self._stem()}.{fmt}"

    def text_key(self) -> str:
        return f"text/{self._stem()}.txt"

    def content_key(self, fmt: str | None = None) -> str:
        """Where the extracted content of this document lives.

        A URN can hold several files — a paper kept as both the publisher's PDF
        and arXiv's LaTeXML, a book as EPUB and PDF — and they do not extract to
        the same text. The default key is unqualified so every object already
        written stays valid; a read that names a format gets its own.
        """
        # Any named format gets its own key, including one that matches the
        # record's idea of *the* format: the unqualified object holds whatever
        # was extracted first, which for a paper held as PDF and LaTeXML is the
        # HTML — so treating "pdf" as the default would answer a request for
        # the PDF with the HTML's text and look like it had worked.
        if fmt:
            return f"content/{self._stem()}.{fmt}.json"
        return f"content/{self._stem()}.json"

    def meta_key(self) -> str:
        return f"meta/{self._stem()}.json"

    def cover_key(self) -> str:
        """The one cover a book has, normalised to JPEG.

        Not a template and not negotiable per source: annas-dl and ia-dl each
        grew their own cover-key builder and each landed on this same layout by
        accident, which is how ``covers/annas/<hash>.jpg`` and
        ``covers/ia/<id>.jpg`` both already exist. Naming it here makes the
        agreement explicit and lets reader-svc find what they wrote.
        """
        return f"covers/{self._stem()}.jpg"

    def ocr_key(self) -> str:
        return f"ocr/{self._stem()}.json"

    def page_image_key(self, page: int) -> str | None:
        if not self.spec.has_pages:
            return None
        return f"pages/{self._stem()}_p{page}.png"

    def _fill(self, template: str | None) -> str | None:
        if not template:
            return None
        out = template
        # {raw} is the whole URN. A content endpoint usually wants that rather
        # than a field of it, and passing it as a query parameter sidesteps every
        # question about escaping colons in a path segment.
        for key, value in {**self.fields, "raw": self.raw}.items():
            # {key|url} keeps "/" and ":" literal. RFC 8141 s2.2 allows "/" in an
            # NSS precisely so a hierarchical native name can be carried through
            # unchanged, and such an NSS is usually a path in the upstream's own
            # URL — percent-encoding it there produces a link that 404s. Additive
            # on purpose: {key} still escapes everything, so no existing template
            # changes behaviour.
            out = out.replace(f"{{{key}|url}}", quote(value, safe="/:"))
            out = out.replace(f"{{{key}}}", quote(value, safe=""))
        return out if "{" not in out else None

    @property
    def web_url(self) -> str | None:
        """Where a person goes to look."""
        return self._fill(self.spec.web)

    @property
    def api_url(self) -> str | None:
        """Where a machine fetches the content, for an external source."""
        return self._fill(self.spec.api)

    @property
    def rdf_iri(self) -> str | None:
        """This name as the wider semantic web spells it, when it has one.

        Falls back to the web URL, because for anything fetched from a website
        that URL *is* the thing's IRI — http://…/Main/ChekhovsGun identifies that
        page, and saying None would throw away an identifier the source already
        publishes. rdf_uri is for when the two differ: a DOI is read at
        doi.org/… but an ISBN's RDF form is the urn:ISBN: name itself.

        None only for names with no presence outside this library — a stored
        digest, a generated document — which is the honest answer for those.
        """
        return self._fill(self.spec.rdf_uri) or self.web_url

    @property
    def content_path(self) -> str | None:
        """Path to GET sections from, for a non-document source."""
        return self._fill(self.spec.content_path)

    @property
    def is_document(self) -> bool:
        return self.spec.kind == "document"


_OL_BARE = re.compile(r"(?i)OL(\d+)([WMA])")
_OL_KINDS = {"W": "works", "M": "books", "A": "authors"}


def parse_urn(urn: str) -> Urn | None:
    """Parse a URN into its source and fields. None if no source claims it."""
    if not urn or not urn.startswith("urn:"):
        return None
    parts = urn.split(":", 2)
    if len(parts) < 3:
        return None
    nid, nss = parts[1].lower(), parts[2]
    spec = registry.get(nid)
    if spec is None:
        return None

    if spec.literal:
        head, sep, rest = nss.partition(":")
        if head != spec.literal or not sep:
            return None
        nss = rest

    # Open Library ids are usually quoted bare (OL27448W), but the name carries
    # the kind because openlibrary.org has no URL for a bare id. The suffix
    # letter states the kind, so the bare form is read as the canonical one.
    if spec.nid == "ol" and ":" not in nss:
        m = _OL_BARE.fullmatch(nss)
        if not m:
            return None
        kind = _OL_KINDS[m.group(2).upper()]
        ident = f"OL{m.group(1)}{m.group(2).upper()}"
        return Urn(source=spec.name, raw=f"urn:ol:{kind}:{ident}", nid=spec.nid,
                   fields={"kind": kind, "id": ident})

    # cts keeps the whole URN as its identifier, so it never splits.
    if spec.nid == "cts":
        return Urn(source=spec.name, raw=urn, nid=spec.nid, fields={"cts_urn": urn})

    # Widest variant first. urn:mw:domain:lang:title and urn:mw:domain:title
    # differ only in part count, and trying the narrow form first swallows the
    # language code into the title — which changes the S3 key and loses the file.
    #
    # A field named ``lang`` must also look like a language code, or the wide
    # variant would claim any title with a colon in it: urn:mw:en.wikisource.org:
    # Page:Foo.djvu/488 is a page in the Page: namespace, not title "Foo.djvu/488"
    # in language "Page". The rule is mediawiki-dl's own (up to four lowercase
    # ASCII letters), so the key computed here is the key the service wrote.
    for names in sorted((v for v in spec.variants if v), key=len, reverse=True):
        chunks = nss.split(":", len(names) - 1) if len(names) > 1 else [nss]
        if len(chunks) == len(names) and all(chunks):
            fields = dict(zip(names, chunks, strict=False))
            if "lang" in fields and not _LANG_FIELD.fullmatch(fields["lang"]):
                continue
            return Urn(source=spec.name, raw=urn, nid=spec.nid, fields=fields)
    return None


def source_for_urn(urn: str) -> Source | None:
    parsed = parse_urn(urn)
    return parsed.spec if parsed else None
