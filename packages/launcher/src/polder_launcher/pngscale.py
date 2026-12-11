"""Smaller copies of a square PNG image, with the standard library only (#234, #236).

Windows picks the icon entry for a requested size from a short list and stretches the next
smaller one up to just below the next larger one: with 16, 32 and 192 pixel entries, the Start
menu on a 175% screen (56 and 84 pixels) gets a stretched 32 pixel image. :func:`scaled` makes
the sizes in between from the 192 pixel PNG the gateway stores, by an integer factor each.

Only what a browser's canvas encoder writes is read: 8 bits per channel, RGBA (color type 6) or
RGB (color type 2) without ``tRNS``, not interlaced, any of the five scanline filters. Anything
else, and any damage, gives no smaller copies; nothing here raises into the caller. The image
data is never inflated beyond the size the header states plus one byte.

Each smaller pixel is the box average of ``factor x factor`` pixels, its color weighted by alpha
so fully transparent pixels add no color at an edge. The copies are RGBA PNG files.
"""

from __future__ import annotations

import struct
import zlib
from collections.abc import Sequence
from dataclasses import dataclass

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
#: The largest side read: what an icon entry can hold, and a bound on the inflated data.
MAX_SIDE = 256
#: Bytes per pixel per color type read: RGB and RGBA, 8 bits per channel.
_CHANNELS = {2: 3, 6: 4}
_IHDR = struct.Struct(">IIBBBBB")


@dataclass(frozen=True)
class Image:
    """Pixels as RGBA bytes, row by row, top to bottom."""

    width: int
    height: int
    rgba: bytes


def _chunks(data: bytes) -> list[tuple[bytes, bytes]] | None:
    """(type, data) of each chunk up to ``IEND``, CRCs checked; None when the file is damaged."""
    if not data.startswith(PNG_SIGNATURE):
        return None
    chunks: list[tuple[bytes, bytes]] = []
    pos = len(PNG_SIGNATURE)
    while True:
        if pos + 12 > len(data):
            return None
        length, kind = struct.unpack_from(">I4s", data, pos)
        end = pos + 12 + length
        if end > len(data):
            return None
        body = data[pos + 8 : end - 4]
        (crc,) = struct.unpack_from(">I", data, end - 4)
        if zlib.crc32(body, zlib.crc32(kind)) != crc:
            return None
        if kind == b"IEND":
            return chunks
        chunks.append((kind, body))
        pos = end


def _unfilter(raw: bytes, width: int, height: int, bpp: int) -> bytearray | None:
    """Undo the scanline filters (PNG spec, section 9); None for an unknown filter byte."""
    stride = width * bpp
    out = bytearray(stride * height)
    prev = bytearray(stride)
    for y in range(height):
        start = y * (stride + 1)
        kind = raw[start]
        line = bytearray(raw[start + 1 : start + 1 + stride])
        if kind == 1:  # Sub
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 0xFF
        elif kind == 2:  # Up
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif kind == 3:  # Average
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif kind == 4:  # Paeth
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                predictor = a if pa <= pb and pa <= pc else b if pb <= pc else c
                line[i] = (line[i] + predictor) & 0xFF
        elif kind != 0:
            return None
        out[y * stride : (y + 1) * stride] = line
        prev = line
    return out


def decode(data: bytes) -> Image | None:
    """The pixels of a PNG file of the form above; None for any other file."""
    chunks = _chunks(data)
    if not chunks or chunks[0][0] != b"IHDR" or len(chunks[0][1]) != _IHDR.size:
        return None
    width, height, depth, color, compression, filtering, interlace = _IHDR.unpack(chunks[0][1])
    bpp = _CHANNELS.get(color)
    if (
        bpp is None
        or depth != 8
        or (compression, filtering, interlace) != (0, 0, 0)
        or not (0 < width <= MAX_SIDE and 0 < height <= MAX_SIDE)
    ):
        return None
    for kind, _ in chunks[1:]:
        # tRNS would make one RGB color transparent; another critical chunk is not understood.
        # PLTE is only a suggested palette for these color types.
        if kind == b"tRNS" or (kind[0] & 0x20 == 0 and kind not in (b"IDAT", b"PLTE")):
            return None
    expected = height * (1 + width * bpp)
    inflater = zlib.decompressobj()
    try:
        # max_length bounds the output; flush() is never called, as it has no such bound.
        raw = inflater.decompress(
            b"".join(body for kind, body in chunks if kind == b"IDAT"), expected + 1
        )
    except zlib.error:
        return None
    if len(raw) != expected or not inflater.eof:
        return None
    pixels = _unfilter(raw, width, height, bpp)
    if pixels is None:
        return None
    if bpp == 3:
        rgba = bytearray(width * height * 4)
        rgba[0::4], rgba[1::4], rgba[2::4] = pixels[0::3], pixels[1::3], pixels[2::3]
        rgba[3::4] = b"\xff" * (width * height)
        pixels = rgba
    return Image(width, height, bytes(pixels))


def shrink(image: Image, factor: int) -> Image:
    """``image`` made ``factor`` times smaller, each pixel the alpha-weighted box average.

    Raises:
        ValueError: ``factor`` is not a whole divisor of the width and height.
    """
    if factor < 1 or image.width % factor or image.height % factor:
        raise ValueError(f"{factor} does not divide {image.width}x{image.height}")
    width, height = image.width // factor, image.height // factor
    src, stride, count = image.rgba, image.width * 4, factor * factor
    out = bytearray(width * height * 4)
    for y in range(height):
        for x in range(width):
            red = green = blue = alpha = 0
            for row in range(y * factor, (y + 1) * factor):
                start = row * stride + x * factor * 4
                for i in range(start, start + factor * 4, 4):
                    a = src[i + 3]
                    red += src[i] * a
                    green += src[i + 1] * a
                    blue += src[i + 2] * a
                    alpha += a
            o = (y * width + x) * 4
            if alpha:
                half = alpha // 2
                out[o] = (red + half) // alpha
                out[o + 1] = (green + half) // alpha
                out[o + 2] = (blue + half) // alpha
                out[o + 3] = (alpha + count // 2) // count
    return Image(width, height, bytes(out))


def _chunk(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def encode(image: Image) -> bytes:
    """``image`` as an RGBA PNG file (no filter, best compression)."""
    stride = image.width * 4
    rows = b"".join(
        b"\x00" + image.rgba[y * stride : (y + 1) * stride] for y in range(image.height)
    )
    return (
        PNG_SIGNATURE
        + _chunk(b"IHDR", _IHDR.pack(image.width, image.height, 8, 6, 0, 0, 0))
        + _chunk(b"IDAT", zlib.compress(rows, 9))
        + _chunk(b"IEND", b"")
    )


def scaled(data: bytes, sides: Sequence[int]) -> tuple[bytes, ...]:
    """PNG files of ``sides`` pixels made from the square PNG ``data``, in the order given.

    A side that is not a whole fraction of the image's side is left out. A file that
    :func:`decode` cannot read gives none.
    """
    image = decode(data)
    if image is None or image.width != image.height:
        return ()
    return tuple(
        encode(shrink(image, image.width // side))
        for side in sides
        if 0 < side <= image.width and image.width % side == 0
    )
