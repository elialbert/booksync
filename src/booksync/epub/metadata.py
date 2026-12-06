"""Extract OPF metadata and a raster cover from an already validated EPUB.

Every archive read goes through SafeZip and every XML parse through defusedxml.
Extraction is best effort: a missing or malformed field yields None (or an
empty list), never an error, so odd metadata can't fail an upload.
"""

import logging
import posixpath
import re
import struct
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit
from xml.etree.ElementTree import Element

from defusedxml.ElementTree import parse

from booksync.epub.safezip import SafeZip, UnsafeZip, check_path

logger = logging.getLogger(__name__)

DC = "{http://purl.org/dc/elements/1.1/}"
OPF = "{http://www.idpf.org/2007/opf}"
OPS = "{http://www.idpf.org/2007/ops}"
XLINK_HREF = "{http://www.w3.org/1999/xlink}href"
CONTAINER = "{urn:oasis:names:tc:opendocument:xmlns:container}rootfile"

MAX_TEXT = 1024
MAX_DESCRIPTION = 64 * 1024
MAX_ITEMS = 100
MAX_COVER_SIZE = 10 * 1024**2
MAX_COVER_SIDE = 10_000
MAX_COVER_PIXELS = 40_000_000
RASTER_TYPES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif"})


@dataclass
class Cover:
    data: bytes
    media_type: str
    width: int
    height: int


@dataclass
class EpubMetadata:
    title: str | None = None
    sort_title: str | None = None
    authors: list[dict] = field(default_factory=list)
    language: str | None = None
    publisher: str | None = None
    published: str | None = None
    description: str | None = None
    identifiers: list[dict] = field(default_factory=list)
    series: str | None = None
    series_index: Decimal | None = None
    cover: Cover | None = None


def _local(tag: object) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _clean(value: str | None, limit: int = MAX_TEXT) -> str | None:
    if value is None:
        return None
    value = " ".join(value.split())[:limit]
    return value or None


def _text(element: Element) -> str | None:
    return _clean("".join(element.itertext()))


def _attr(element: Element, name: str) -> str | None:
    """An EPUB 2 `opf:` attribute, tolerating a missing namespace prefix."""
    return _clean(element.get(OPF + name) or element.get(name))


class _HtmlText(HTMLParser):
    BLOCKS = frozenset(
        "address article aside blockquote br dd div dl dt figcaption footer h1 h2 "
        "h3 h4 h5 h6 header hr li main nav ol p pre section table td th tr ul".split()
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag: str, attrs: object) -> None:
        if tag in {"script", "style"}:
            self.skip += 1
        elif tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"}:
            self.skip = max(0, self.skip - 1)
        elif tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skip:
            # Source line breaks are whitespace; only block tags break lines.
            self.parts.append(re.sub(r"\s", " ", data))


def html_to_text(value: str) -> str | None:
    parser = _HtmlText()
    parser.feed(value)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.parts).split("\n"))
    text = "\n".join(line for line in lines if line)[:MAX_DESCRIPTION]
    return text.strip() or None


def _resolve(base: str, href: str | None) -> str | None:
    """Resolve an href relative to the archive member `base`, or None."""
    if not href:
        return None
    parts = urlsplit(href.strip())
    if parts.scheme or parts.netloc or not parts.path:
        return None
    path = posixpath.normpath(
        posixpath.join(posixpath.dirname(base), unquote(parts.path))
    )
    try:
        check_path(path)
    except UnsafeZip:
        return None
    return path


# Cover images ---------------------------------------------------------------


def _jpeg_size(data: bytes) -> tuple[int, int] | None:
    position = 2
    while position + 4 <= len(data):
        if data[position] != 0xFF:
            return None
        marker = data[position + 1]
        if marker == 0xFF:  # fill byte
            position += 1
            continue
        if marker in {0x01, *range(0xD0, 0xD8)}:
            position += 2
            continue
        if marker in {0xD9, 0xDA}:  # end of image or start of scan before a frame
            return None
        length = struct.unpack_from(">H", data, position + 2)[0]
        if length < 2:
            return None
        if 0xC0 <= marker <= 0xCF and marker not in {0xC4, 0xC8, 0xCC}:
            if position + 9 > len(data):
                return None
            height, width = struct.unpack_from(">HH", data, position + 5)
            return width, height
        position += 2 + length
    return None


def _webp_size(data: bytes) -> tuple[int, int] | None:
    chunk = data[12:16]
    if chunk == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
        width, height = struct.unpack_from("<HH", data, 26)
        return width & 0x3FFF, height & 0x3FFF
    if chunk == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
        bits = int.from_bytes(data[21:25], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    if chunk == b"VP8X" and len(data) >= 30:
        width = int.from_bytes(data[24:27], "little") + 1
        height = int.from_bytes(data[27:30], "little") + 1
        return width, height
    return None


def sniff_image(data: bytes) -> tuple[str, int, int] | None:
    """Media type and pixel size from magic bytes and headers, or None.

    The declared manifest type is never trusted. Unparseable headers and
    oversized dimensions (decompression bombs for the clients) are rejected.
    """
    size: tuple[int, int] | None = None
    if data[:3] == b"\xff\xd8\xff":
        media_type, size = "image/jpeg", _jpeg_size(data)
    elif data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        media_type = "image/png"
        if len(data) >= 24:
            size = struct.unpack_from(">II", data, 16)
    elif data[:6] in {b"GIF87a", b"GIF89a"} and len(data) >= 10:
        media_type, size = "image/gif", struct.unpack_from("<HH", data, 6)
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        media_type, size = "image/webp", _webp_size(data)
    else:
        return None
    if size is None:
        return None
    width, height = size
    if not (0 < width <= MAX_COVER_SIDE and 0 < height <= MAX_COVER_SIDE):
        return None
    if width * height > MAX_COVER_PIXELS:
        return None
    return media_type, width, height


def _read_image(archive: SafeZip, name: str) -> Cover | None:
    if name not in archive.entries:
        return None
    # Reject early on the advertised size; the streamed count is what binds.
    if archive.entries[name].file_size > MAX_COVER_SIZE:
        return None
    data = bytearray()
    for chunk in archive.chunks(name):
        if len(data) + len(chunk) > MAX_COVER_SIZE:
            return None
        data += chunk
    sniffed = sniff_image(bytes(data))
    if sniffed is None:
        return None
    return Cover(bytes(data), *sniffed)


# The OPF --------------------------------------------------------------------


class _Opf:
    def __init__(self, root: Element, path: str):
        self.path = path
        self.metadata = next(
            (child for child in root if _local(child.tag) == "metadata"), Element("")
        )
        manifest = next(
            (child for child in root if _local(child.tag) == "manifest"), Element("")
        )
        guide = next((child for child in root if _local(child.tag) == "guide"), None)
        self.items = [item for item in manifest if _local(item.tag) == "item"]
        self.guide = [] if guide is None else list(guide)
        # EPUB 3 refinements: {"id": [(property, value, scheme), ...]}.
        self.refines: dict[str, list[tuple[str, str, str | None]]] = {}
        # EPUB 2 / Calibre <meta name content>.
        self.named: dict[str, str] = {}
        self.properties: list[tuple[str, Element]] = []
        for meta in self.metadata:
            if _local(meta.tag) != "meta":
                continue
            name, prop = meta.get("name"), meta.get("property")
            if name and meta.get("content") is not None:
                self.named.setdefault(name.strip(), meta.get("content", ""))
            if prop:
                refines = (meta.get("refines") or "").strip()
                value = "".join(meta.itertext()).strip()
                if refines.startswith("#"):
                    self.refines.setdefault(refines[1:], []).append(
                        (prop.strip(), value, meta.get("scheme"))
                    )
                elif not refines:
                    self.properties.append((prop.strip(), meta))

    def dc(self, name: str) -> list[Element]:
        return [child for child in self.metadata if child.tag == DC + name]

    def refinement(self, element: Element, prop: str) -> str | None:
        ident = element.get("id")
        for name, value, _ in self.refines.get(ident or "", []):
            if name == prop:
                return _clean(value)
        return None

    def href(self, item: Element) -> str | None:
        return _resolve(self.path, item.get("href"))

    # Fields -----------------------------------------------------------------

    def title(self) -> tuple[str | None, str | None]:
        titles = self.dc("title")
        main = next(
            (t for t in titles if self.refinement(t, "title-type") == "main"), None
        )
        chosen = main if main is not None else next(iter(titles), None)
        if chosen is None:
            return None, None
        sort = (
            self.refinement(chosen, "file-as")
            or _attr(chosen, "file-as")
            or _clean(self.named.get("calibre:title_sort"))
        )
        return _text(chosen), sort

    def authors(self) -> list[dict]:
        authors = []
        for creator in self.dc("creator")[:MAX_ITEMS]:
            name = _text(creator)
            if name is None:
                continue
            author = {"name": name}
            sort_name = self.refinement(creator, "file-as") or _attr(creator, "file-as")
            role = self.refinement(creator, "role") or _attr(creator, "role")
            if sort_name:
                author["sort_name"] = sort_name
            if role:
                author["role"] = role
            authors.append(author)
        return authors

    def first(self, name: str) -> str | None:
        return next(filter(None, map(_text, self.dc(name))), None)

    def published(self) -> str | None:
        dates = self.dc("date")
        # EPUB 2 may list several events; prefer publication, skip modification.
        for date in dates:
            if (_attr(date, "event") or "").lower() == "publication":
                return _text(date)
        for date in dates:
            if (_attr(date, "event") or "").lower() not in {
                "modification",
                "creation",
            }:
                return _text(date)
        return None

    def description(self) -> str | None:
        for element in self.dc("description"):
            text = "".join(element.itertext())
            if text.strip():
                return html_to_text(text[: MAX_DESCRIPTION * 4])
        return None

    def identifiers(self) -> list[dict]:
        identifiers = []
        for element in self.dc("identifier")[:MAX_ITEMS]:
            value = _text(element)
            if value is None:
                continue
            scheme = self.refinement(element, "identifier-type") or _attr(
                element, "scheme"
            )
            scheme, value = _identifier(scheme, value)
            if value:
                identifiers.append({"scheme": scheme, "value": value})
        return identifiers

    def series(self) -> tuple[str | None, Decimal | None]:
        for prop, meta in self.properties:
            if prop != "belongs-to-collection":
                continue
            kind = self.refinement(meta, "collection-type")
            if kind not in {None, "series"}:
                continue
            name = _text(meta)
            if name:
                return name, _number(self.refinement(meta, "group-position"))
        name = _clean(self.named.get("calibre:series"))
        if name:
            return name, _number(self.named.get("calibre:series_index"))
        return None, None

    # Cover candidates, in priority order --------------------------------------

    def cover_images(self) -> list[str]:
        candidates = [
            self.href(item)
            for item in self.items
            if "cover-image" in (item.get("properties") or "").split()
        ]
        cover_id = (self.named.get("cover") or "").strip()
        candidates += [
            self.href(item) for item in self.items if item.get("id") == cover_id
        ]
        return [candidate for candidate in candidates if candidate]

    def cover_pages(self, archive: SafeZip) -> list[str]:
        pages = []
        for item in self.items:
            if "nav" not in (item.get("properties") or "").split():
                continue
            nav = self.href(item)
            root = _parse(archive, nav) if nav else None
            if root is None:
                continue
            for landmarks in root.iter():
                if (
                    _local(landmarks.tag) != "nav"
                    or "landmarks" not in (landmarks.get(OPS + "type") or "").split()
                ):
                    continue
                for link in landmarks.iter():
                    if (
                        _local(link.tag) == "a"
                        and "cover" in (link.get(OPS + "type") or "").split()
                    ):
                        pages.append(_resolve(nav, link.get("href")))
        for reference in self.guide:
            if (
                _local(reference.tag) == "reference"
                and (reference.get("type") or "").strip().lower() == "cover"
            ):
                pages.append(self.href(reference))
        return [page for page in pages if page]


def _identifier(scheme: str | None, value: str) -> tuple[str | None, str]:
    lowered = value.lower()
    for prefix in ("urn:isbn:", "urn:uuid:", "isbn:", "uuid:", "doi:", "urn:doi:"):
        if lowered.startswith(prefix):
            return prefix.removeprefix("urn:").rstrip(":"), value[len(prefix) :]
    if scheme:
        scheme = scheme.lower()
        # ONIX codelist 5, used by EPUB 3 identifier-type refinements.
        scheme = {"02": "isbn", "15": "isbn", "06": "doi"}.get(scheme, scheme)
        return scheme, value
    digits = value.replace("-", "").replace(" ", "")
    if re.fullmatch(r"(?:\d{9}[\dXx]|\d{13})", digits):
        return "isbn", value
    if re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", value):
        return "uuid", value
    return None, value


def _number(value: str | None) -> Decimal | None:
    try:
        number = Decimal((value or "").strip())
    except InvalidOperation:
        return None
    if not number.is_finite() or abs(number) >= 1_000_000:
        return None
    return number


def _parse(archive: SafeZip, name: str, *, forbid_dtd: bool = False) -> Element | None:
    """Parse one XML member, or None if it is missing or not well-formed.

    defusedxml forbids entity declarations and external references; XHTML
    documents may still carry a DOCTYPE line, so DTDs are only forbidden where
    validation already forbids them.
    """
    if name not in archive.entries:
        return None
    try:
        with archive.open(name) as source:
            return parse(source, forbid_dtd=forbid_dtd).getroot()
    except Exception:
        logger.info("Skipping unparseable EPUB member %r", name, exc_info=True)
        return None


def _cover_from_page(archive: SafeZip, opf: _Opf, page: str) -> Cover | None:
    types = {opf.href(item): item.get("media-type", "") for item in opf.items}
    if types.get(page, "").startswith("image/"):
        return _read_image(archive, page)
    root = _parse(archive, page)
    if root is None:
        return None
    for element in root.iter():
        tag = _local(element.tag)
        href = None
        if tag == "img":
            href = element.get("src")
        elif tag == "image":
            href = element.get(XLINK_HREF) or element.get("href")
        target = _resolve(page, href)
        if target:
            # Only the first referenced image counts, raster or not.
            return _read_image(archive, target)
    return None


def _find_cover(archive: SafeZip, opf: _Opf) -> Cover | None:
    for image in opf.cover_images():
        cover = _read_image(archive, image)
        if cover is not None:
            return cover
    for page in opf.cover_pages(archive):
        cover = _cover_from_page(archive, opf, page)
        if cover is not None:
            return cover
    return None


def extract_metadata(path: Path) -> EpubMetadata:
    """Best-effort metadata for an EPUB that validate_epub() accepted."""
    result = EpubMetadata()
    try:
        with SafeZip(path) as archive:
            container = _parse(archive, "META-INF/container.xml", forbid_dtd=True)
            rootfile = (
                next(container.iter(CONTAINER), None) if container is not None else None
            )
            opf_path = (
                _resolve("", rootfile.get("full-path"))
                if rootfile is not None
                else None
            )
            root = _parse(archive, opf_path, forbid_dtd=True) if opf_path else None
            if root is None:
                return result
            opf = _Opf(root, opf_path)
            try:
                result.title, result.sort_title = opf.title()
                result.authors = opf.authors()
                result.language = opf.first("language")
                result.publisher = opf.first("publisher")
                result.published = opf.published()
                result.description = opf.description()
                result.identifiers = opf.identifiers()
                result.series, result.series_index = opf.series()
            except Exception:
                logger.warning("EPUB metadata extraction failed", exc_info=True)
            try:
                result.cover = _find_cover(archive, opf)
            except Exception:
                logger.warning("EPUB cover extraction failed", exc_info=True)
    except Exception:
        logger.warning("EPUB metadata extraction failed", exc_info=True)
    return result
