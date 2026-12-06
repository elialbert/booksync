import struct
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from booksync.epub import safezip
from booksync.epub.safezip import SafeZip, UnsafeZip
from booksync.epub.validate import validate_epub
from booksync.errors import ApiError


@pytest.mark.parametrize("member", ["META-INF/container.xml", "OEBPS/book.opf"])
@pytest.mark.parametrize("excess", [0, 1])
def test_xml_member_size_limit_without_system_temp(
    tmp_path, epub_factory, monkeypatch, member, excess
):
    limit = 1024**2
    with ZipFile(BytesIO(epub_factory())) as archive:
        xml = archive.read(member)
    xml += b" " * (limit + excess - len(xml))
    path = tmp_path / "large-xml.epub"
    path.write_bytes(epub_factory(overrides={member: xml}))

    def forbid_system_temp(*args, **kwargs):
        raise AssertionError("XML must not spill into the system temporary directory")

    monkeypatch.setattr("tempfile.TemporaryFile", forbid_system_temp)
    if excess:
        with pytest.raises(ApiError) as error:
            validate_epub(path, "large-xml.epub")
        assert (error.value.status, error.value.code) == (422, "invalid_epub")
    else:
        assert validate_epub(path, "large-xml.epub") == "A tiny book"


def test_valid_title_fallback_and_mimetype_warning(tmp_path, epub_factory, caplog):
    path = tmp_path / "test.epub"
    path.write_bytes(epub_factory("A title", compression=ZIP_DEFLATED))
    assert validate_epub(path, "filename.epub") == "A title"
    path.write_bytes(epub_factory(None, mimetype_first=False))
    assert validate_epub(path, "filename.epub") == "filename.epub"
    assert "mimetype member is not first" in caplog.text


@pytest.mark.parametrize(
    "overrides",
    [
        {"mimetype": None},
        {"mimetype": b"application/epub+zip\n"},
        {"mimetype": b"application/zip"},
        {"META-INF/container.xml": None},
        {"META-INF/container.xml": b"<broken"},
        {"META-INF/container.xml": b"<container/>"},
        {"OEBPS/book.opf": None},
        {"OEBPS/book.opf": b"<broken"},
        {"OEBPS/book.opf": b'<!DOCTYPE x [<!ENTITY x "boom">]><x>&x;</x>'},
        {"META-INF/container.xml": b'<!DOCTYPE x SYSTEM "file:///etc/passwd"><x/>'},
        {
            "META-INF/container.xml": (
                b'<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                b'<rootfile full-path="../outside.opf"/></container>'
            )
        },
    ],
)
def test_invalid_container_and_xml(tmp_path, epub_factory, overrides):
    path = tmp_path / "test.epub"
    path.write_bytes(epub_factory(overrides=overrides))
    with pytest.raises(ApiError) as error:
        validate_epub(path, "test.epub")
    assert (error.value.status, error.value.code) == (422, "invalid_epub")


@pytest.mark.parametrize(
    "name",
    [
        "../outside",
        "/absolute",
        "part/../outside",
        "C:/outside",
        "\\outside",
        "part\\..\\outside",
        "nul\x00hidden",
    ],
)
def test_unsafe_member_names(tmp_path, epub_factory, name):
    path = tmp_path / "test.epub"
    # zipfile's writer truncates NUL names, so forge that name separately.
    if "\x00" in name:
        data = epub_factory(extra={"nul_hidden": b"bad"}).replace(
            b"nul_hidden", b"nul\x00hidden"
        )
    else:
        data = epub_factory(extra={name: b"bad"})
    path.write_bytes(data)
    with pytest.raises(ApiError) as error:
        validate_epub(path, "test.epub")
    assert error.value.code == "invalid_epub"


def test_too_many_actual_entries_even_with_forged_eocd_count(tmp_path, epub_factory):
    data = bytearray(epub_factory(extra={f"empty-{i}": b"" for i in range(10_000)}))
    path = tmp_path / "test.epub"
    path.write_bytes(data)
    with pytest.raises(ApiError):
        validate_epub(path, "test.epub")
    end = data.rfind(b"PK\x05\x06")
    struct.pack_into("<HH", data, end + 8, 4, 4)
    path.write_bytes(data)
    with pytest.raises(ApiError):
        validate_epub(path, "test.epub")


def test_entry_count_limit_is_inclusive(tmp_path, epub_factory):
    path = tmp_path / "test.epub"
    path.write_bytes(epub_factory(extra={f"empty-{i}": b"" for i in range(9996)}))
    assert validate_epub(path, "test.epub") == "A tiny book"


def test_zip_bomb_counts_actual_output_with_lying_sizes(tmp_path, epub_factory):
    data = bytearray(
        epub_factory(
            extra={"bomb": b"x" * 4_000_000},
            compression=ZIP_DEFLATED,
        )
    )
    # Both local and central headers claim a tiny decompressed size. A reader
    # that trusts ZipExtFile's file_size would stop early instead of seeing it.
    start = data.find(b"PK\x03\x04")
    while start >= 0:
        struct.pack_into("<L", data, start + 22, 1)
        start = data.find(b"PK\x03\x04", start + 4)
    start = data.find(b"PK\x01\x02")
    while start >= 0:
        struct.pack_into("<L", data, start + 24, 1)
        start = data.find(b"PK\x01\x02", start + 4)
    path = tmp_path / "bomb.epub"
    path.write_bytes(data)
    # Read the forged bomb directly to prove enforcement uses expanded bytes,
    # rather than a prior CRC failure on an unrelated member.
    with SafeZip(path) as archive:
        with pytest.raises(UnsafeZip, match="decompression limit"):
            for _ in archive.chunks("bomb"):
                pass
    with pytest.raises(ApiError) as error:
        validate_epub(path, "bomb.epub")
    assert error.value.code == "invalid_epub"


def test_total_size_cap_and_repeated_reads_count_once(
    tmp_path, epub_factory, monkeypatch
):
    path = tmp_path / "test.epub"
    path.write_bytes(epub_factory())
    with SafeZip(path) as archive:
        archive.validate_all()
        total = archive._expanded
        with archive.open("mimetype") as member:
            assert member.read() == b"application/epub+zip"
        assert archive._expanded == total
    monkeypatch.setattr(safezip, "MAX_EXPANDED", 30)
    with pytest.raises(ApiError) as error:
        validate_epub(path, "test.epub")
    assert error.value.code == "invalid_epub"


def test_invalid_and_truncated_zip(tmp_path: Path, epub_factory):
    path = tmp_path / "test.epub"
    for data in [b"not a zip", epub_factory()[:-15]]:
        path.write_bytes(data)
        with pytest.raises(ApiError) as error:
            validate_epub(path, "test.epub")
        assert error.value.code == "invalid_epub"


def test_small_zip64_archive(tmp_path, epub_factory):
    data = bytearray(epub_factory())
    end = data.rfind(b"PK\x05\x06")
    _, _, _, count, _, directory_size, offset, _ = struct.unpack("<4s4H2LH", data[end:])
    extended = struct.pack(
        "<4sQ2H2L4Q",
        b"PK\x06\x06",
        44,
        45,
        45,
        0,
        0,
        count,
        count,
        directory_size,
        offset,
    )
    locator = struct.pack("<4sLQL", b"PK\x06\x07", 0, end, 1)
    struct.pack_into("<2H2L", data, end + 8, 65535, 65535, 0xFFFFFFFF, 0xFFFFFFFF)
    path = tmp_path / "zip64.epub"
    path.write_bytes(data[:end] + extended + locator + data[end:])
    assert validate_epub(path, "test.epub") == "A tiny book"


def test_zip64_member_offset_cannot_escape_archive(tmp_path, epub_factory):
    data = bytearray(epub_factory())
    central = data.find(b"PK\x01\x02")
    name_length = struct.unpack_from("<H", data, central + 28)[0]
    struct.pack_into("<H", data, central + 30, 12)  # ZIP64 extra field length.
    struct.pack_into("<L", data, central + 42, 0xFFFFFFFF)
    at = central + 46 + name_length
    data[at:at] = struct.pack("<HHQ", 1, 8, 0xFFFFFFFFFFFFFFFF)
    end = data.rfind(b"PK\x05\x06")
    directory_size = struct.unpack_from("<L", data, end + 12)[0]
    struct.pack_into("<L", data, end + 12, directory_size + 12)
    path = tmp_path / "offset.epub"
    path.write_bytes(data)
    with pytest.raises(ApiError) as error:
        validate_epub(path, "test.epub")
    assert error.value.code == "invalid_epub"


def test_unknown_xml_encoding_is_invalid_epub(tmp_path, epub_factory):
    path = tmp_path / "test.epub"
    opf = b'<?xml version="1.0" encoding="not-a-real-encoding"?><package/>'
    path.write_bytes(epub_factory(overrides={"OEBPS/book.opf": opf}))
    with pytest.raises(ApiError) as error:
        validate_epub(path, "test.epub")
    assert (error.value.status, error.value.code) == (422, "invalid_epub")
    assert error.value.detail == "EPUB validation failed."
