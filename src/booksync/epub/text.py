"""Extract plain text in spine order using the bounded archive reader."""

import codecs
import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path

from defusedxml.ElementTree import parse

from booksync.epub.metadata import CONTAINER, _local, _resolve
from booksync.epub.safezip import SafeZip, UnsafeZip

logger = logging.getLogger(__name__)

CHUNK_CHARS = 2000
BLOCKS = frozenset(
    "address article aside blockquote br dd div dl dt figcaption figure footer "
    "h1 h2 h3 h4 h5 h6 header hr li main nav ol p pre section table td th tr ul".split()
)


@dataclass(frozen=True)
class TextChunk:
    href: str
    spine_index: int
    char_start: int
    text: str


class _Blocks(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.blocks: list[str] = []
        self.skipping: list[str] = []

    def boundary(self) -> None:
        value = " ".join("".join(self.parts).split())
        self.parts.clear()
        if value:
            self.blocks.append(value)

    def handle_starttag(self, tag: str, attrs: object) -> None:
        if tag in {"script", "style", "head"}:
            self.skipping.append(tag)
        if not self.skipping and tag in BLOCKS:
            self.boundary()

    def handle_endtag(self, tag: str) -> None:
        if self.skipping:
            if tag == self.skipping[-1]:
                self.skipping.pop()
        elif tag in BLOCKS:
            self.boundary()

    def handle_data(self, data: str) -> None:
        if not self.skipping:
            # Keep control characters out of Postgres and reserve headline markers.
            data = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", data)
            self.parts.append(re.sub(r"\s", " ", data))


def _decoder(data: bytes) -> codecs.IncrementalDecoder:
    encoding = (
        "utf-16"
        if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
        else "utf-8-sig"
    )
    return codecs.getincrementaldecoder(encoding)()


def _check_decodes(archive: SafeZip, href: str) -> None:
    decoder = None
    for data in archive.chunks(href):
        decoder = decoder or _decoder(data)
        decoder.decode(data)
    if decoder is not None:
        decoder.decode(b"", final=True)


def _blocks(archive: SafeZip, href: str) -> Iterator[str]:
    parser = _Blocks()
    decoder = None
    for data in archive.chunks(href):
        if decoder is None:
            decoder = _decoder(data)
        parser.feed(decoder.decode(data))
        yield from parser.blocks
        parser.blocks.clear()
    if decoder is not None:
        parser.feed(decoder.decode(b"", final=True))
    parser.close()
    parser.boundary()
    yield from parser.blocks


def _pieces(block: str) -> Iterator[str]:
    start = 0
    while len(block) - start > CHUNK_CHARS:
        end = block.rfind(" ", start, start + CHUNK_CHARS)
        end = end + 1 if end > start else start + CHUNK_CHARS
        yield block[start:end]
        start = end
    yield block[start:]


def _chunks(blocks: Iterator[str]) -> Iterator[tuple[int, str]]:
    offset = start = 0
    current = ""
    for block in blocks:
        # Preserve normal block boundaries. Split unusually large blocks as a
        # fallback, so a giant paragraph cannot exceed Postgres's tsvector limit.
        for index, piece in enumerate(_pieces(block)):
            separator = "\n" if index == 0 and offset else ""
            if current and len(current) + len(separator) + len(piece) > CHUNK_CHARS:
                yield start, current
                current = ""
            if not current:
                start = offset + len(separator)
            else:
                current += separator
            current += piece
            offset += len(separator) + len(piece)
    if current:
        yield start, current


def extract_text(path: Path) -> Iterator[TextChunk]:
    """Offsets refer to normalized chapter text, with a newline between blocks."""
    with SafeZip(path) as archive:
        with archive.open("META-INF/container.xml") as source:
            container = parse(source, forbid_dtd=True).getroot()
        rootfile = next(container.iter(CONTAINER), None)
        opf_path = (
            _resolve("", rootfile.get("full-path")) if rootfile is not None else None
        )
        if opf_path is None:
            raise UnsafeZip("Missing OPF path")
        with archive.open(opf_path) as source:
            package = parse(source, forbid_dtd=True).getroot()
        manifest = next((e for e in package if _local(e.tag) == "manifest"), None)
        spine = next((e for e in package if _local(e.tag) == "spine"), None)
        if manifest is None or spine is None:
            raise UnsafeZip("Missing manifest or spine")
        items = {e.get("id"): e for e in manifest if _local(e.tag) == "item"}
        for index, itemref in enumerate(spine):
            if _local(itemref.tag) != "itemref":
                continue
            item = items.get(itemref.get("idref"))
            if item is None:
                raise UnsafeZip("Missing spine item")
            if item.get("media-type") != "application/xhtml+xml":
                continue
            href = _resolve(opf_path, item.get("href"))
            if href is None:
                raise UnsafeZip("Unsafe spine href")
            try:
                # Decode once without keeping anything, so a bad byte late in
                # the file cannot leave half of the chapter indexed. Memory
                # stays bounded however large the chapter is.
                _check_decodes(archive, href)
            except UnicodeDecodeError as error:
                logger.warning("Skipping %s in search index: %s", href, error)
                continue
            for start, value in _chunks(_blocks(archive, href)):
                yield TextChunk(href, index, start, value)
