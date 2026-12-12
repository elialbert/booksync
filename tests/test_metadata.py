from decimal import Decimal
from zipfile import ZIP_DEFLATED

import pytest
from epub_builders import (
    ANIM,
    IEND,
    OPF_PATH,
    PNG_SIGNATURE,
    SVG,
    actl,
    anmf,
    apng,
    fctl,
    fdat,
    gif,
    idat,
    ihdr,
    jpeg,
    opf,
    png,
    png_chunk,
    png_header,
    riff_chunk,
    vp8l,
    vp8x,
    webp,
    webp_file,
    xhtml,
)

from booksync.epub import metadata as metadata_module
from booksync.epub.metadata import (
    MAX_COVER_SIZE,
    EpubMetadata,
    _number,
    extract_metadata,
    html_to_text,
    sniff_image,
)
from booksync.epub.validate import validate_epub

EPUB3_METADATA = """
<dc:identifier id="uid">urn:uuid:0b0f6f5e-9c3e-4b0e-9d1a-2f5a8c1e7d11</dc:identifier>
<dc:identifier id="isbn">9780000000002</dc:identifier>
<meta refines="#isbn" property="identifier-type" scheme="onix:codelist5">15</meta>
<dc:identifier>doi:10.1000/182</dc:identifier>
<dc:title id="sub">A Subtitle</dc:title>
<meta refines="#sub" property="title-type">subtitle</meta>
<dc:title id="main">The   Tiny
  Book</dc:title>
<meta refines="#main" property="title-type">main</meta>
<meta refines="#main" property="file-as">Tiny Book, The</meta>
<dc:creator id="a1">Ada Writer</dc:creator>
<meta refines="#a1" property="file-as">Writer, Ada</meta>
<meta refines="#a1" property="role" scheme="marc:relators">aut</meta>
<dc:creator id="a2">Ivo Drawer</dc:creator>
<meta refines="#a2" property="role" scheme="marc:relators">ill</meta>
<dc:creator>   </dc:creator>
<dc:language>en-GB</dc:language>
<dc:publisher>Small Press</dc:publisher>
<dc:date>2021-03-04</dc:date>
<meta property="dcterms:modified">2024-01-01T00:00:00Z</meta>
<dc:description>&lt;p&gt;First &amp;amp; &lt;b&gt;bold&lt;/b&gt;
paragraph.&lt;/p&gt;&lt;script&gt;alert(1)&lt;/script&gt;&lt;p&gt;Second&lt;br/&gt;line&lt;/p&gt;</dc:description>
<meta property="belongs-to-collection" id="set">A Boxed Set</meta>
<meta refines="#set" property="collection-type">set</meta>
<meta property="belongs-to-collection" id="series">The Tiny Cycle</meta>
<meta refines="#series" property="collection-type">series</meta>
<meta refines="#series" property="group-position">2.5</meta>
<meta name="calibre:series" content="Ignored Calibre Series"/>
"""

EPUB2_METADATA = """
<dc:title opf:file-as="Second Book, A">A Second Book</dc:title>
<dc:creator opf:file-as="Author, Bea" opf:role="aut">Bea Author</dc:creator>
<dc:creator>Cy Coauthor</dc:creator>
<dc:language>fr</dc:language>
<dc:publisher>Old Press</dc:publisher>
<dc:date opf:event="modification">2020-01-01</dc:date>
<dc:date opf:event="publication">1999</dc:date>
<dc:description>Plain text description.</dc:description>
<dc:identifier opf:scheme="ISBN">0-306-40615-2</dc:identifier>
<dc:identifier opf:scheme="calibre">1234</dc:identifier>
<dc:identifier>urn:isbn:9780306406157</dc:identifier>
<dc:identifier>unknown-id</dc:identifier>
<meta name="calibre:series" content="Calibre Saga"/>
<meta name="calibre:series_index" content="3"/>
<meta name="calibre:title_sort" content="Ignored, because file-as wins"/>
"""


def extract(tmp_path, epub_factory, opf_bytes, extra=None, **kwargs):
    path = tmp_path / "book.epub"
    path.write_bytes(
        epub_factory(overrides={OPF_PATH: opf_bytes}, extra=extra or {}, **kwargs)
    )
    validate_epub(path, "book.epub")
    return extract_metadata(path)


def test_epub3_every_field(tmp_path, epub_factory):
    result = extract(
        tmp_path, epub_factory, opf(EPUB3_METADATA), compression=ZIP_DEFLATED
    )
    assert result.title == "The Tiny Book"
    assert result.sort_title == "Tiny Book, The"
    assert result.authors == [
        {"name": "Ada Writer", "sort_name": "Writer, Ada", "role": "aut"},
        {"name": "Ivo Drawer", "role": "ill"},
    ]
    assert result.language == "en-GB"
    assert result.publisher == "Small Press"
    assert result.published == "2021-03-04"
    assert result.description == "First & bold paragraph.\nSecond\nline"
    assert result.identifiers == [
        {"scheme": "uuid", "value": "0b0f6f5e-9c3e-4b0e-9d1a-2f5a8c1e7d11"},
        {"scheme": "isbn", "value": "9780000000002"},
        {"scheme": "doi", "value": "10.1000/182"},
    ]
    assert result.series == "The Tiny Cycle"
    assert result.series_index == Decimal("2.5")
    assert result.cover is None


def test_epub2_every_field(tmp_path, epub_factory):
    result = extract(tmp_path, epub_factory, opf(EPUB2_METADATA, version="2.0"))
    assert result.title == "A Second Book"
    assert result.sort_title == "Second Book, A"
    assert result.authors == [
        {"name": "Bea Author", "sort_name": "Author, Bea", "role": "aut"},
        {"name": "Cy Coauthor"},
    ]
    assert result.language == "fr"
    assert result.publisher == "Old Press"
    assert result.published == "1999"
    assert result.description == "Plain text description."
    assert result.identifiers == [
        {"scheme": "isbn", "value": "0-306-40615-2"},
        {"scheme": "calibre", "value": "1234"},
        {"scheme": "isbn", "value": "9780306406157"},
        {"scheme": None, "value": "unknown-id"},
    ]
    assert result.series == "Calibre Saga"
    assert result.series_index == Decimal(3)


def test_calibre_title_sort_and_bad_series_index(tmp_path, epub_factory):
    result = extract(
        tmp_path,
        epub_factory,
        opf(
            "<dc:title>T</dc:title>"
            '<meta name="calibre:title_sort" content="Sorted T"/>'
            '<meta name="calibre:series" content="S"/>'
            '<meta name="calibre:series_index" content="NaN"/>'
            "<dc:date>2001</dc:date><dc:identifier>0306406152</dc:identifier>"
        ),
    )
    assert (result.sort_title, result.series, result.series_index) == (
        "Sorted T",
        "S",
        None,
    )
    assert result.published == "2001"
    assert result.identifiers == [{"scheme": "isbn", "value": "0306406152"}]


@pytest.mark.parametrize(
    "metadata",
    [
        "",
        "<dc:title/><dc:creator/><dc:date/><dc:description/><dc:identifier/>",
        '<meta property="belongs-to-collection"/><meta refines="#x"/>'
        '<meta name="cover"/>',
    ],
)
def test_missing_or_empty_fields(tmp_path, epub_factory, metadata):
    assert extract(tmp_path, epub_factory, opf(metadata)) == EpubMetadata()


def test_malformed_and_odd_opfs_never_raise(tmp_path, epub_factory):
    # Valid XML that isn't an OPF package at all.
    assert extract(tmp_path, epub_factory, b"<x/>") == EpubMetadata()
    # An OPF without namespaces still yields what it can.
    result = extract(
        tmp_path,
        epub_factory,
        b"<package><metadata/><manifest/></package>",
    )
    assert result == EpubMetadata()
    # Not parseable here: extract directly, without validate_epub.
    path = tmp_path / "broken.epub"
    path.write_bytes(epub_factory(overrides={OPF_PATH: b"<broken"}))
    assert extract_metadata(path) == EpubMetadata()
    path.write_bytes(b"not a zip")
    assert extract_metadata(path) == EpubMetadata()


def test_long_and_many_values_are_bounded(tmp_path, epub_factory):
    creators = "".join(f"<dc:creator>Author {n}</dc:creator>" for n in range(150))
    result = extract(
        tmp_path,
        epub_factory,
        opf(
            f"<dc:title>{'x' * 5000}</dc:title>{creators}"
            f"<dc:description>{'word ' * 30000}</dc:description>"
        ),
    )
    assert len(result.title) == 1024
    assert len(result.authors) == 100  # extractor cap; stored cap is lower
    assert len(result.description) == 64 * 1024


def test_html_to_text():
    assert html_to_text("<div>a<style>x</style> b</div><ul><li>c</li></ul>") == (
        "a b\nc"
    )
    assert html_to_text("  ") is None
    assert html_to_text("&lt;not a tag&gt; &#x41;") == "<not a tag> A"


def _cover_epub(tmp_path, epub_factory, manifest, *, metadata="", extra=None, **kw):
    return extract(
        tmp_path,
        epub_factory,
        opf("<dc:title>T</dc:title>" + metadata, manifest, **kw),
        extra,
    ).cover


def test_cover_epub3_cover_image_property(tmp_path, epub_factory):
    image = png()
    cover = _cover_epub(
        tmp_path,
        epub_factory,
        '<item id="i" href="images/my%20cover.png" media-type="image/jpeg" '
        'properties="cover-image"/>',
        extra={"OEBPS/images/my cover.png": image},
    )
    # The declared type is ignored; magic bytes decide.
    assert (cover.data, cover.media_type, cover.width, cover.height) == (
        image,
        "image/png",
        2,
        3,
    )


def test_cover_epub2_meta(tmp_path, epub_factory):
    image = jpeg()
    cover = _cover_epub(
        tmp_path,
        epub_factory,
        '<item id="cov" href="../cover.jpg" media-type="image/jpeg"/>',
        metadata='<meta name="cover" content="cov"/>',
        extra={"cover.jpg": image},
        version="2.0",
    )
    assert (cover.data, cover.media_type, cover.width, cover.height) == (
        image,
        "image/jpeg",
        4,
        5,
    )


def test_cover_guide_page_img_and_svg_image(tmp_path, epub_factory):
    image = gif()
    guide = '<guide><reference type="cover" href="text/cover.xhtml#top"/></guide>'
    page = xhtml('<p>Cover</p><img src="../img/c.gif" alt=""/><img src="x.png"/>')
    result = extract(
        tmp_path,
        epub_factory,
        opf(
            "<dc:title>T</dc:title>",
            '<item id="p" href="text/cover.xhtml" media-type="application/xhtml+xml"/>',
            extra=guide,
        ),
        {"OEBPS/text/cover.xhtml": page, "OEBPS/img/c.gif": image},
    )
    assert (result.cover.media_type, result.cover.data) == ("image/gif", image)
    # Calibre-style SVG wrapper page referencing a raster image.
    svg_page = xhtml(
        '<svg:svg><svg:image xlink:href="../img/c.webp" width="1" height="1"/>'
        "</svg:svg>"
    )
    image = webp()
    result = extract(
        tmp_path,
        epub_factory,
        opf("<dc:title>T</dc:title>", "", extra=guide),
        {"OEBPS/text/cover.xhtml": svg_page, "OEBPS/img/c.webp": image},
    )
    assert (result.cover.media_type, result.cover.width, result.cover.height) == (
        "image/webp",
        8,
        9,
    )


def test_cover_epub3_landmark_and_direct_image_reference(tmp_path, epub_factory):
    image = png(5, 5)
    nav = xhtml(
        '<nav epub:type="toc"><ol><li><a href="chapter.xhtml">C</a></li></ol></nav>'
        '<nav epub:type="landmarks"><ol>'
        '<li><a epub:type="bodymatter" href="chapter.xhtml">Start</a></li>'
        '<li><a epub:type="cover" href="cover.png">Cover</a></li></ol></nav>'
    )
    result = extract(
        tmp_path,
        epub_factory,
        opf(
            "<dc:title>T</dc:title>",
            '<item id="n" href="nav.xhtml" media-type="application/xhtml+xml" '
            'properties="nav"/>'
            '<item id="i" href="cover.png" media-type="image/png"/>',
        ),
        {"OEBPS/nav.xhtml": nav, "OEBPS/cover.png": image},
    )
    assert result.cover.data == image


def test_cover_priority_and_fallthrough(tmp_path, epub_factory):
    # cover-image is SVG (ignored), meta cover is missing from the archive,
    # so the guide page's raster image is used.
    guide = '<guide><reference type="cover" href="cover.xhtml"/></guide>'
    result = extract(
        tmp_path,
        epub_factory,
        opf(
            '<dc:title>T</dc:title><meta name="cover" content="gone"/>',
            '<item id="s" href="c.svg" media-type="image/svg+xml" '
            'properties="cover-image"/>'
            '<item id="gone" href="missing.jpg" media-type="image/jpeg"/>',
            extra=guide,
        ),
        {
            "OEBPS/c.svg": SVG,
            "OEBPS/cover.xhtml": xhtml('<img src="real.jpg"/>'),
            "OEBPS/real.jpg": jpeg(),
        },
    )
    assert result.cover.media_type == "image/jpeg"


@pytest.mark.parametrize(
    "image",
    [
        SVG,
        b"<html>not an image</html>",
        b"\xff\xd8\xff\xd9",  # JPEG with no frame header
        png_header(0, 3),
        png_header(10_001, 1),
        png_header(8000, 8000),  # 64 MP: a decompression bomb for clients
        gif(0, 0),
        b"RIFF\x00\x00\x00\x00WEBPVP8 ",
    ],
)
def test_unacceptable_cover_images_are_ignored(tmp_path, epub_factory, image):
    cover = _cover_epub(
        tmp_path,
        epub_factory,
        '<item id="i" href="c.png" media-type="image/png" properties="cover-image"/>',
        extra={"OEBPS/c.png": image},
    )
    assert cover is None


def test_cover_size_limit(tmp_path, epub_factory, monkeypatch):
    image = png()
    monkeypatch.setattr(metadata_module, "MAX_COVER_SIZE", len(image))
    manifest = '<item id="i" href="c.png" properties="cover-image"/>'
    assert (
        _cover_epub(tmp_path, epub_factory, manifest, extra={"OEBPS/c.png": image}).data
        == image
    )
    padded = image + b"\x00"
    assert (
        _cover_epub(tmp_path, epub_factory, manifest, extra={"OEBPS/c.png": padded})
        is None
    )
    assert MAX_COVER_SIZE == 10 * 1024**2


@pytest.mark.parametrize(
    "href", ["../../escape.png", "/abs.png", "http://example.com/c.png", ""]
)
def test_cover_hrefs_cannot_escape(tmp_path, epub_factory, href):
    cover = _cover_epub(
        tmp_path,
        epub_factory,
        f'<item id="i" href="{href}" properties="cover-image"/>',
        extra={"escape.png": png()},
    )
    assert cover is None


def test_sniff_image_types():
    assert sniff_image(png(3, 4)) == ("image/png", 3, 4)
    assert sniff_image(jpeg(640, 480)) == ("image/jpeg", 640, 480)
    assert sniff_image(gif()) == ("image/gif", 6, 7)
    assert sniff_image(webp(100, 200)) == ("image/webp", 100, 200)
    lossless = webp_file(vp8l(10, 20))
    assert sniff_image(lossless) == ("image/webp", 10, 20)
    lossy = webp_file(
        riff_chunk(
            b"VP8 ",
            b"\x00\x00\x00\x9d\x01\x2a"
            + (30).to_bytes(2, "little")
            + (40).to_bytes(2, "little"),
        )
    )
    assert sniff_image(lossy) == ("image/webp", 30, 40)
    assert sniff_image(b"") is None


# Review fixes (PR #9): every frame counts, and numbers fit Postgres.


def test_gif_frames_are_checked_not_just_the_logical_screen():
    # The review's case: a 1x1 logical screen hiding a 10001x1 frame.
    assert sniff_image(gif(1, 1, [(0, 0, 10_001, 1)])) is None
    # Frames may not reach past the limits through their offsets either.
    assert sniff_image(gif(10, 10, [(9_995, 0, 10, 10)])) is None
    assert sniff_image(gif(10, 10, [(0, 0, 10, 10), (0, 0, 8_000, 8_000)])) is None
    assert sniff_image(gif(10, 10, [(0, 0, 0, 10)])) is None
    # Many in-bounds frames are fine; a frame past the screen grows the size.
    assert sniff_image(gif(10, 10, [(0, 0, 10, 10), (2, 2, 5, 5)])) == (
        "image/gif",
        10,
        10,
    )
    assert sniff_image(gif(10, 10, [(5, 0, 10, 20)])) == ("image/gif", 15, 20)


@pytest.mark.parametrize(
    "data",
    [
        gif(4, 4, []),  # no image at all
        gif(4, 4, trailer=False),  # truncated before the trailer
        gif(4, 4)[:-4],  # truncated inside the image data
        gif(4, 4)[:-1] + b"\x00;",  # unknown block introducer
        b"GIF89a\x04\x00\x04\x00\x80\x00\x00;",  # colour table missing
    ],
)
def test_malformed_gifs_are_rejected(data):
    assert sniff_image(data) is None


def test_webp_animation_frames_are_checked():
    assert sniff_image(webp(20, 20, [(0, 0, 20, 20), (10, 10, 10, 10)])) == (
        "image/webp",
        20,
        20,
    )
    # Frames must lie inside the canvas, whatever their offset.
    assert sniff_image(webp(20, 20, [(0, 0, 21, 20)])) is None
    assert sniff_image(webp(20, 20, [(12, 0, 10, 10)])) is None
    assert sniff_image(webp(1, 1, [(0, 0, 10_001, 1)])) is None


@pytest.mark.parametrize(
    "data",
    [
        webp_file(riff_chunk(b"VP8X", b"\x00" * 10)),  # canvas but no image
        # A still image whose bitstream is larger than the declared canvas.
        webp_file(webp(2, 2)[12:30] + vp8l(10_001, 1)),
        # An animation frame whose bitstream disagrees with its frame header.
        webp(4, 4, [(0, 0, 4, 4)]).replace(vp8l(4, 4)[8:], vp8l(9_000, 9_000)[8:]),
        webp(4, 4)[:-3],  # chunk runs past the end of the file
        webp_file(riff_chunk(b"ABCD", b"")),  # no recognised image chunk
    ],
)
def test_malformed_webps_are_rejected(data):
    assert sniff_image(data) is None


def test_apng_frames_are_checked():
    assert sniff_image(apng(10, 10, [(0, 0, 10, 10), (5, 5, 5, 5)])) == (
        "image/png",
        10,
        10,
    )
    assert sniff_image(apng(1, 1, [(0, 0, 10_001, 1)])) is None
    assert sniff_image(apng(10, 10, [(6, 0, 5, 5)])) is None
    assert sniff_image(apng(10, 10, [(0, 0, 0, 5)])) is None


def test_malformed_pngs_are_rejected():
    image = png(3, 3)
    assert sniff_image(image[:-12]) is None  # no IEND
    assert sniff_image(image[:-1] + b"\x00") is None  # bad IEND CRC
    assert sniff_image(image + b"junk") is None  # data after IEND


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1e-20000", Decimal(0)),
        ("2.5000000000000000000000000000000001", Decimal("2.5")),
        ("0.0000004", Decimal(0)),
        ("1.123456789", Decimal("1.123457")),
        ("3", Decimal(3)),
        ("100", Decimal(100)),
        ("999999.9999999", None),  # rounds up to the bound
        ("1e999999999", None),
        ("1" * 100, None),
        ("NaN", None),
        ("-Infinity", None),
        ("", None),
    ],
)
def test_series_index_fits_postgres_numeric(value, expected):
    result = _number(value)
    assert result == expected
    if result is not None:
        # At most 6 fractional digits and never exponent notation.
        assert -6 <= result.as_tuple().exponent <= 0
        assert "E" not in str(result)


@pytest.mark.parametrize(
    "metadata",
    [
        '<meta name="calibre:series" content="S"/>'
        '<meta name="calibre:series_index" content="1e-20000"/>',
        '<meta property="belongs-to-collection" id="s">S</meta>'
        '<meta refines="#s" property="group-position">1e-20000</meta>',
    ],
)
def test_tiny_series_index_in_both_formats(tmp_path, epub_factory, metadata):
    result = extract(tmp_path, epub_factory, opf("<dc:title>T</dc:title>" + metadata))
    assert (result.series, result.series_index) == ("S", Decimal(0))


# Second review round (PR #9): strict PNG and WebP structure.


def png_of(*chunks: bytes) -> bytes:
    return PNG_SIGNATURE + b"".join(chunks)


def test_valid_png_variants_still_pass():
    text = png_chunk(b"tEXt", b"Title\x00Cover")
    assert sniff_image(png_of(ihdr(4, 4), text, idat(4, 4), IEND)) == (
        "image/png",
        4,
        4,
    )
    split = idat(4, 4)  # IDAT may be split across consecutive chunks
    assert sniff_image(png_of(ihdr(4, 4), split, split, IEND)) is not None
    assert (
        sniff_image(
            png_of(ihdr(4, 4), png_chunk(b"PLTE", b"\x00" * 3), idat(4, 4), IEND)
        )
        is not None
    )


@pytest.mark.parametrize(
    "data",
    [
        # The review's case: a second IHDR claiming 10001x1.
        png_of(ihdr(1, 1), ihdr(10_001, 1), idat(1, 1), IEND),
        png_of(ihdr(1, 1), idat(1, 1), ihdr(10_001, 1), IEND),
        png_of(png_chunk(b"tEXt", b"a\x00b"), ihdr(1, 1), idat(1, 1), IEND),
        # Unknown critical chunk; chunk types that aren't letters.
        png_of(ihdr(1, 1), png_chunk(b"ABCD", b""), idat(1, 1), IEND),
        png_of(ihdr(1, 1), png_chunk(b"aB1d", b""), idat(1, 1), IEND),
        # IDAT missing or not contiguous.
        png_of(ihdr(1, 1), IEND),
        png_of(ihdr(1, 1), idat(1, 1), png_chunk(b"tEXt", b"a\x00b"), idat(1, 1), IEND),
        # Duplicate PLTE.
        png_of(
            ihdr(1, 1),
            png_chunk(b"PLTE", b"\x00" * 3),
            png_chunk(b"PLTE", b"\x00" * 3),
            idat(1, 1),
            IEND,
        ),
    ],
)
def test_malformed_png_structure_is_rejected(data):
    assert sniff_image(data) is None


@pytest.mark.parametrize(
    "data",
    [
        # Duplicate acTL.
        png_of(ihdr(4, 4), actl(1), actl(1), fctl(0, 0, 0, 4, 4), idat(4, 4), IEND),
        # acTL after the image data.
        png_of(ihdr(4, 4), idat(4, 4), actl(1), fctl(0, 0, 0, 4, 4), IEND),
        # Frame count disagrees with acTL, both ways; zero frames.
        png_of(ihdr(4, 4), actl(2), fctl(0, 0, 0, 4, 4), idat(4, 4), IEND),
        png_of(
            ihdr(4, 4),
            actl(1),
            fctl(0, 0, 0, 4, 4),
            idat(4, 4),
            fctl(1, 0, 0, 2, 2),
            fdat(2, 2, 2),
            IEND,
        ),
        png_of(ihdr(4, 4), actl(0), idat(4, 4), IEND),
        # Sequence numbers must run 0, 1, 2... across fcTL and fdAT.
        png_of(
            ihdr(4, 4),
            actl(2),
            fctl(0, 0, 0, 4, 4),
            idat(4, 4),
            fctl(5, 0, 0, 2, 2),
            fdat(6, 2, 2),
            IEND,
        ),
        png_of(
            ihdr(4, 4),
            actl(2),
            fctl(0, 0, 0, 4, 4),
            idat(4, 4),
            fctl(1, 0, 0, 2, 2),
            fdat(1, 2, 2),
            IEND,
        ),
        # Animation chunks without acTL.
        png_of(ihdr(4, 4), fctl(0, 0, 0, 4, 4), idat(4, 4), IEND),
        png_of(ihdr(4, 4), idat(4, 4), fdat(0, 2, 2), IEND),
    ],
)
def test_malformed_apng_structure_is_rejected(data):
    assert sniff_image(data) is None


def test_riff_padding_byte_is_required():
    still = vp8x(4, 4) + vp8l(4, 4)
    padded = webp_file(still + riff_chunk(b"EXIF", b"abc"))
    assert sniff_image(padded) == ("image/webp", 4, 4)
    unpadded = webp_file(still + riff_chunk(b"EXIF", b"abc")[:-1])
    assert sniff_image(unpadded) is None


@pytest.mark.parametrize(
    "data",
    [
        # Simple WebP: nothing may follow the one image chunk.
        webp_file(vp8l(1, 1) + vp8l(10_001, 1)),
        webp_file(vp8l(1, 1) + anmf(0, 0, 10_001, 1)),
        webp_file(vp8l(1, 1) + riff_chunk(b"EXIF", b"ab")),
        # Bytes after the RIFF container.
        webp_file(vp8l(1, 1)) + b"\x00\x00",
        # Extended still: exactly one bitstream, only known chunks.
        webp_file(vp8x(4, 4) + vp8l(4, 4) + vp8l(4, 4)),
        webp_file(vp8x(4, 4) + vp8l(4, 4) + riff_chunk(b"ABCD", b"")),
        webp_file(
            vp8x(4, 4)
            + riff_chunk(b"ICCP", b"ab")
            + riff_chunk(b"ICCP", b"ab")
            + vp8l(4, 4)
        ),
        webp_file(vp8x(4, 4) + anmf(0, 0, 4, 4)),  # frames without the flag
        # Animated: needs ANIM and frames, no top-level bitstream.
        webp_file(vp8x(4, 4, 0x02) + ANIM),
        webp_file(vp8x(4, 4, 0x02) + anmf(0, 0, 4, 4)),
        webp_file(vp8x(4, 4, 0x02) + ANIM + anmf(0, 0, 4, 4) + vp8l(4, 4)),
        webp_file(vp8x(4, 4, 0x02) + ANIM + ANIM + anmf(0, 0, 4, 4)),
        # A frame holding two bitstreams, or an unknown chunk.
        webp_file(vp8x(4, 4, 0x02) + ANIM + anmf(0, 0, 4, 4, vp8l(4, 4) + vp8l(4, 4))),
        webp_file(
            vp8x(4, 4, 0x02)
            + ANIM
            + anmf(0, 0, 4, 4, vp8l(4, 4) + riff_chunk(b"ABCD", b""))
        ),
    ],
)
def test_malformed_webp_structure_is_rejected(data):
    assert sniff_image(data) is None


def test_extracted_authors_are_truncated_to_stored_limits(caplog):
    import logging

    from booksync.library.extract import bounded_authors
    from booksync.sync.edits import MAX_AUTHOR_FIELD_LENGTH, MAX_AUTHORS

    authors = [{"name": "n" * 1000, "role": "aut"} for _ in range(MAX_AUTHORS + 10)]
    with caplog.at_level(logging.INFO, logger="booksync.library.extract"):
        result = bounded_authors(authors)
    assert len(result) == MAX_AUTHORS
    assert all(len(a["name"]) == MAX_AUTHOR_FIELD_LENGTH for a in result)
    assert "Dropped extracted authors" in caplog.text
    short = [{"name": "A"}]
    assert bounded_authors(short) == short


def test_bounded_authors_log_says_what_was_cut(caplog):
    import logging

    from booksync.library.extract import bounded_authors
    from booksync.sync.edits import MAX_AUTHOR_FIELD_LENGTH, MAX_AUTHORS

    with caplog.at_level(logging.INFO, logger="booksync.library.extract"):
        bounded_authors([{"name": "n" * (MAX_AUTHOR_FIELD_LENGTH + 1)}])
    assert "entries" not in caplog.text
    assert f"{MAX_AUTHOR_FIELD_LENGTH} characters" in caplog.text
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="booksync.library.extract"):
        bounded_authors([{"name": "n"}] * (MAX_AUTHORS + 1))
    assert f"{MAX_AUTHORS} entries" in caplog.text
    assert "characters" not in caplog.text


@pytest.mark.parametrize(
    "tail",
    [
        "é̂",  # base plus two combining marks
        "\U0001f469‍\U0001f467",  # ZWJ emoji sequence
        "❤️",  # base plus variation selector
    ],
)
def test_bounded_authors_never_splits_a_combining_sequence(tail):
    from booksync.library.extract import bounded_authors
    from booksync.sync.edits import MAX_AUTHOR_FIELD_LENGTH

    # The sequence straddles the cap: its base sits just inside it.
    name = "a" * (MAX_AUTHOR_FIELD_LENGTH - 1) + tail
    (result,) = bounded_authors([{"name": name}])
    assert result["name"] == "a" * (MAX_AUTHOR_FIELD_LENGTH - 1)
    # A sequence that fits whole is kept whole.
    fits = "a" * (MAX_AUTHOR_FIELD_LENGTH - len(tail)) + tail
    assert bounded_authors([{"name": fits}])[0]["name"] == fits
    # An all-combining string still gets cut at the cap rather than emptied.
    (hostile,) = bounded_authors([{"name": "́" * 1000}])
    assert len(hostile["name"]) == MAX_AUTHOR_FIELD_LENGTH


def test_truncate_text_drops_an_oversized_cluster_whole():
    from booksync.library.extract import truncate_text

    assert truncate_text("x" + "́" * 300, 256) == ""
    assert truncate_text("́" * 300, 256) == "́" * 256
