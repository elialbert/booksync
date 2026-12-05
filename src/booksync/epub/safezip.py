import re
import struct
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from typing import BinaryIO
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo

CHUNK_SIZE = 64 * 1024
MAX_ENTRIES = 10_000
MAX_EXPANDED = 2 * 1024**3
MAX_RATIO = 20
MAX_XML_SIZE = 1024**2


class UnsafeZip(ValueError):
    pass


def check_path(name: str) -> None:
    # Backslashes and drive prefixes are also unsafe when read on Windows.
    if (
        not name
        or "\x00" in name
        or name.startswith(("/", "\\"))
        or ".." in name.replace("\\", "/").split("/")
        or re.match(r"^[A-Za-z]:", name)
    ):
        raise UnsafeZip("Unsafe archive path")


def _check_directory(source: BinaryIO) -> None:
    """Count actual central records before ZipFile allocates its entry objects.

    Neither the EOCD entry count nor member uncompressed sizes are trusted.
    """
    source.seek(0, 2)
    size = source.tell()
    source.seek(max(0, size - 65557))
    tail = source.read()
    position = tail.rfind(b"PK\x05\x06")
    # A ZIP comment may itself contain the signature. Find the actual end
    # record whose declared comment reaches the end of the file.
    while position >= 0:
        if len(tail) - position >= 22:
            comment = struct.unpack_from("<H", tail, position + 20)[0]
            if position + 22 + comment == len(tail):
                break
        position = tail.rfind(b"PK\x05\x06", 0, position)
    if position < 0:
        raise UnsafeZip("Missing ZIP directory")
    record = struct.unpack("<4s4H2LH", tail[position : position + 22])
    _, disk, directory_disk, disk_count, count, directory_size, offset, _ = record
    directory_end = size - len(tail) + position
    if directory_end >= 20:
        source.seek(directory_end - 20)
        locator = source.read(20)
        if locator[:4] == b"PK\x06\x07":
            _, locator_disk, record_offset, disk_total = struct.unpack(
                "<4sLQL", locator
            )
            if (
                locator_disk != 0
                or disk_total != 1
                or record_offset > directory_end - 76
            ):
                raise UnsafeZip("Invalid ZIP64 locator")
            source.seek(record_offset)
            extended = source.read(56)
            if len(extended) != 56 or extended[:4] != b"PK\x06\x06":
                raise UnsafeZip("Missing ZIP64 directory")
            (
                _,
                record_size,
                _,
                _,
                disk,
                directory_disk,
                disk_count,
                count,
                directory_size,
                offset,
            ) = struct.unpack("<4sQ2H2L4Q", extended)
            if (
                record_size < 44
                or record_offset + record_size + 12 != directory_end - 20
            ):
                raise UnsafeZip("Invalid ZIP64 directory size")
            directory_end = record_offset
    if (
        disk
        or directory_disk
        or disk_count != count
        or count > MAX_ENTRIES
        or offset == 0xFFFFFFFF
        or directory_size == 0xFFFFFFFF
        or offset + directory_size != directory_end
    ):
        raise UnsafeZip("Invalid or oversized ZIP directory")
    source.seek(offset)
    end = offset + directory_size
    actual_count = 0
    while source.tell() < end:
        header = source.read(46)
        if len(header) != 46 or header[:4] != b"PK\x01\x02":
            raise UnsafeZip("Invalid ZIP directory entry")
        actual_count += 1
        if actual_count > MAX_ENTRIES:
            raise UnsafeZip("Too many archive entries")
        lengths = struct.unpack_from("<3H", header, 28)
        source.seek(sum(lengths), 1)
    if source.tell() != end or actual_count != count:
        raise UnsafeZip("Invalid ZIP directory length")


class SafeZip:
    """Never extract paths or trust the advertised decompressed member size.

    ZipExtFile truncates to file_size, which may lie. We use ZipFile only for
    directory/header validation, and decompress raw compressed bytes ourselves
    with a bounded output buffer, CRC and actual byte accounting.
    """

    def __init__(self, path: Path):
        self.source = path.open("rb")
        try:
            _check_directory(self.source)
            self.archive = ZipFile(self.source)
            entries = self.archive.infolist()
            if len(entries) > MAX_ENTRIES:
                raise UnsafeZip("Too many archive entries")
            names = set()
            for entry in entries:
                check_path(entry.orig_filename)
                if entry.filename in names or entry.flag_bits & 1:
                    raise UnsafeZip("Duplicate or encrypted archive member")
                names.add(entry.filename)
                if entry.compress_type not in {ZIP_STORED, ZIP_DEFLATED}:
                    raise UnsafeZip("Unsupported ZIP compression")
            self.entries = {entry.filename: entry for entry in entries}
            self.limit = min(MAX_EXPANDED, path.stat().st_size * MAX_RATIO)
            self._largest_reads: dict[str, int] = {}
            self._expanded = 0
        except Exception:
            self.source.close()
            raise

    def __enter__(self) -> "SafeZip":
        return self

    def __exit__(self, *args: object) -> None:
        self.archive.close()
        self.source.close()

    def _count(self, name: str, size: int) -> None:
        previous = self._largest_reads.get(name, 0)
        if size > previous:
            self._expanded += size - previous
            self._largest_reads[name] = size
        if self._expanded > self.limit:
            raise UnsafeZip("Archive decompression limit exceeded")

    def chunks(self, name: str) -> Iterator[bytes]:
        entry: ZipInfo = self.entries[name]
        # This validates local names, flags, overlaps and headers, but its read()
        # must never be used: it trusts the advertised uncompressed file_size.
        with self.archive.open(entry):
            pass
        self.source.seek(entry.header_offset)
        header = self.source.read(30)
        if len(header) != 30 or header[:4] != b"PK\x03\x04":
            raise UnsafeZip("Invalid local ZIP header")
        name_len, extra_len = struct.unpack_from("<2H", header, 26)
        self.source.seek(name_len + extra_len, 1)
        if self.source.tell() + entry.compress_size > self.archive.start_dir:
            raise UnsafeZip("Invalid compressed member size")
        remaining = entry.compress_size
        decoder = (
            zlib.decompressobj(-15) if entry.compress_type == ZIP_DEFLATED else None
        )
        size = crc = 0
        while remaining:
            compressed = self.source.read(min(CHUNK_SIZE, remaining))
            if not compressed:
                raise UnsafeZip("Truncated ZIP member")
            remaining -= len(compressed)
            while compressed:
                if decoder is None:
                    chunk, compressed = compressed, b""
                else:
                    chunk = decoder.decompress(compressed, CHUNK_SIZE)
                    compressed = decoder.unconsumed_tail
                    if decoder.unused_data:
                        raise UnsafeZip("Trailing compressed member data")
                size += len(chunk)
                self._count(name, size)
                crc = zlib.crc32(chunk, crc)
                if chunk:
                    yield chunk
        if decoder is not None and not decoder.eof:
            raise UnsafeZip("Incomplete deflate stream")
        if size != entry.file_size or crc != entry.CRC:
            raise UnsafeZip("ZIP member size or CRC mismatch")

    @contextmanager
    def open(self, name: str) -> Iterator[BinaryIO]:
        # XML parsers need a file-like object. Keep small members in bounded
        # memory; readers of larger members must stream through chunks().
        with BytesIO() as result:
            for chunk in self.chunks(name):
                if result.tell() + len(chunk) > MAX_XML_SIZE:
                    raise UnsafeZip("XML member size limit exceeded")
                result.write(chunk)
            result.seek(0)
            yield result

    def validate_all(self) -> None:
        for name in self.entries:
            for _ in self.chunks(name):
                pass


ZIP_ERRORS = (
    UnsafeZip,
    BadZipFile,
    zlib.error,
    KeyError,
    EOFError,
    NotImplementedError,
)
