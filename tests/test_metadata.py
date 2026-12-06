from decimal import Decimal
from zipfile import ZIP_DEFLATED

import pytest
from epub_builders import OPF_PATH, SVG, gif, jpeg, opf, png, png_header, webp, xhtml

from booksync.epub import metadata as metadata_module
from booksync.epub.metadata import (
    MAX_COVER_SIZE,
    EpubMetadata,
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
    assert len(result.authors) == 100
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
    lossless = b"RIFF\x00\x00\x00\x00WEBPVP8L\x00\x00\x00\x00\x2f" + (
        (9 | (19 << 14)).to_bytes(4, "little")
    )
    assert sniff_image(lossless) == ("image/webp", 10, 20)
    lossy = (
        b"RIFF\x00\x00\x00\x00WEBPVP8 \x00\x00\x00\x00\x00\x00\x00\x9d\x01\x2a"
        + (30).to_bytes(2, "little")
        + (40).to_bytes(2, "little")
    )
    assert sniff_image(lossy) == ("image/webp", 30, 40)
    assert sniff_image(b"") is None
