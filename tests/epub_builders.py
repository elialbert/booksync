"""Small synthetic EPUB parts and images, built in test code."""

import struct
import zlib

OPF_PATH = "OEBPS/book.opf"


PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def png_chunk(kind: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(kind + data)
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)


def ihdr(width: int, height: int) -> bytes:
    return png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))


def idat(width: int, height: int) -> bytes:
    rows = b"".join(b"\x00" + b"\x00\x00\x00" * width for _ in range(height))
    return png_chunk(b"IDAT", zlib.compress(rows))


IEND = png_chunk(b"IEND", b"")


def png(width: int = 2, height: int = 3) -> bytes:
    return PNG_SIGNATURE + ihdr(width, height) + idat(width, height) + IEND


def actl(frames: int) -> bytes:
    return png_chunk(b"acTL", struct.pack(">II", frames, 0))


def fctl(sequence: int, x: int, y: int, width: int, height: int) -> bytes:
    return png_chunk(
        b"fcTL",
        struct.pack(">IIIIIHHBB", sequence, width, height, x, y, 1, 1, 0, 0),
    )


def fdat(sequence: int, width: int, height: int) -> bytes:
    data = idat(width, height)[8:-4]
    return png_chunk(b"fdAT", struct.pack(">I", sequence) + data)


def png_header(width: int, height: int) -> bytes:
    """Only the signature and IHDR: enough to claim huge dimensions cheaply."""
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    crc = struct.pack(">I", zlib.crc32(b"IHDR" + header))
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + header + crc


def jpeg(width: int = 4, height: int = 5) -> bytes:
    app0 = (
        b"\xff\xe0"
        + struct.pack(">H", 16)
        + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    )
    sof = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, height, width, 1) + b"\x01\x11\x00"
    return b"\xff\xd8" + app0 + sof + b"\xff\xd9"


def gif(
    width: int = 6,
    height: int = 7,
    frames: list[tuple[int, int, int, int]] | None = None,
    *,
    trailer: bool = True,
) -> bytes:
    """A structurally complete GIF: global colour table, extensions, frames.

    `frames` are (left, top, width, height) image descriptors; by default one
    frame covering the logical screen.
    """
    frames = [(0, 0, width, height)] if frames is None else frames
    out = b"GIF89a" + struct.pack("<HHBBB", width, height, 0x80, 0, 0)
    out += b"\x00\x00\x00\xff\xff\xff"  # 2-entry global colour table
    # Application (looping) and comment extensions, skipped by the parser.
    out += b"\x21\xff\x0bNETSCAPE2.0\x03\x01\x00\x00\x00"
    out += b"\x21\xfe\x05hello\x00"
    for left, top, frame_width, frame_height in frames:
        out += b"\x21\xf9\x04\x00\x0a\x00\x00\x00"  # graphic control
        out += b"\x2c" + struct.pack("<HHHHB", left, top, frame_width, frame_height, 0)
        out += b"\x02\x02\x44\x01\x00"  # LZW code size, one sub-block, end
    return out + (b";" if trailer else b"")


def riff_chunk(fourcc: bytes, payload: bytes) -> bytes:
    pad = b"\x00" if len(payload) % 2 else b""
    return fourcc + struct.pack("<I", len(payload)) + payload + pad


def vp8l(width: int, height: int) -> bytes:
    bits = (width - 1) | ((height - 1) << 14)
    return riff_chunk(b"VP8L", b"\x2f" + bits.to_bytes(4, "little") + b"\x00")


def webp_file(chunks: bytes) -> bytes:
    return b"RIFF" + struct.pack("<I", 4 + len(chunks)) + b"WEBP" + chunks


def vp8x(width: int, height: int, flags: int = 0) -> bytes:
    header = bytes([flags, 0, 0, 0]) + (width - 1).to_bytes(3, "little")
    return riff_chunk(b"VP8X", header + (height - 1).to_bytes(3, "little"))


def anmf(x: int, y: int, width: int, height: int, inner: bytes | None = None) -> bytes:
    payload = (x // 2).to_bytes(3, "little") + (y // 2).to_bytes(3, "little")
    payload += (width - 1).to_bytes(3, "little")
    payload += (height - 1).to_bytes(3, "little")
    inner = vp8l(width, height) if inner is None else inner
    return riff_chunk(b"ANMF", payload + b"\x64\x00\x00\x00" + inner)


ANIM = riff_chunk(b"ANIM", b"\x00" * 6)


def webp(
    width: int = 8,
    height: int = 9,
    frames: list[tuple[int, int, int, int]] | None = None,
) -> bytes:
    """An extended (VP8X) WebP: one still image, or ANMF frames if given.

    Frames are (x, y, width, height); x and y must be even.
    """
    if frames is None:
        return webp_file(vp8x(width, height) + vp8l(width, height))
    chunks = vp8x(width, height, 0x02) + ANIM
    return webp_file(chunks + b"".join(anmf(*frame) for frame in frames))


def apng(width: int, height: int, frames: list[tuple[int, int, int, int]]) -> bytes:
    """An animated PNG: frames (x, y, width, height), the first being IDAT.

    Sequence numbers run across fcTL and fdAT chunks, as the APNG spec says.
    """
    out = PNG_SIGNATURE + ihdr(width, height) + actl(len(frames))
    sequence = 0
    for index, (x, y, frame_width, frame_height) in enumerate(frames):
        out += fctl(sequence, x, y, frame_width, frame_height)
        sequence += 1
        if index == 0:
            out += idat(width, height)
        else:
            out += fdat(sequence, frame_width, frame_height)
            sequence += 1
    return out + IEND


SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"/>'


def opf(metadata: str = "", manifest: str = "", *, version="3.0", extra="") -> bytes:
    return (
        f'<package xmlns="http://www.idpf.org/2007/opf" version="{version}" '
        'unique-identifier="uid">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:opf="http://www.idpf.org/2007/opf">'
        f"{metadata}</metadata><manifest>"
        '<item id="c" href="chapter.xhtml" media-type="application/xhtml+xml"/>'
        f"{manifest}</manifest>"
        f'<spine><itemref idref="c"/></spine>{extra}</package>'
    ).encode()


def xhtml(body: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" '
        '"http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">'
        '<html xmlns="http://www.w3.org/1999/xhtml" '
        'xmlns:epub="http://www.idpf.org/2007/ops" '
        'xmlns:svg="http://www.w3.org/2000/svg" '
        'xmlns:xlink="http://www.w3.org/1999/xlink">'
        f"<body>{body}</body></html>"
    ).encode()
