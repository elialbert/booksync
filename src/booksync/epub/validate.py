import logging
from pathlib import Path
from xml.etree.ElementTree import ParseError

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import iterparse

from booksync.epub.safezip import ZIP_ERRORS, SafeZip, UnsafeZip, check_path
from booksync.errors import ApiError

logger = logging.getLogger(__name__)
CONTAINER = "{urn:oasis:names:tc:opendocument:xmlns:container}rootfile"
DC_TITLE = "{http://purl.org/dc/elements/1.1/}title"


class InvalidEpub(ApiError):
    """The HTTP response stays generic; `check` says what failed, for the CLI."""

    def __init__(self, check: str):
        super().__init__(422, "invalid_epub", "Invalid EPUB", "EPUB validation failed.")
        self.check = check


def validate_epub(path: Path, filename: str) -> str:
    """Validate every member; metadata extraction beyond the title is task 0007."""
    check = "ZIP archive"
    try:
        with SafeZip(path) as archive:
            archive.validate_all()
            check = "mimetype"
            with archive.open("mimetype") as source:
                if source.read(21) != b"application/epub+zip":
                    raise UnsafeZip("Incorrect mimetype")
            if next(iter(archive.entries)) != "mimetype":
                logger.warning("EPUB mimetype member is not first")
            check = "META-INF/container.xml"
            opf = None
            with archive.open("META-INF/container.xml") as source:
                for _, element in iterparse(source, forbid_dtd=True):
                    if element.tag == CONTAINER and opf is None:
                        opf = element.get("full-path")
                    element.clear()
            if not opf:
                raise UnsafeZip("Missing OPF path")
            check = "OPF package"
            check_path(opf)
            title = None
            with archive.open(opf) as source:
                for _, element in iterparse(source, forbid_dtd=True):
                    if element.tag == DC_TITLE and title is None:
                        title = (element.text or "").strip() or None
                    element.clear()
            return title or filename
    except (
        *ZIP_ERRORS,
        ParseError,
        DefusedXmlException,
        ValueError,
        LookupError,
    ) as exc:
        reason = " ".join(str(exc).split()) or type(exc).__name__
        raise InvalidEpub(f"{check}: {reason}"[:200]) from exc
