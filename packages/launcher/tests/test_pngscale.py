"""Tests for the smaller copies of the logo's 192 pixel PNG (#234, #236): decode, shrink, encode.

Every PNG here is built in the test from random pixels, with each of the five scanline filters
applied the way an encoder applies them. Nothing is read from disk and no image library is used.

uv run pytest packages/launcher/tests/test_pngscale.py -q
"""

from __future__ import annotations

import random
import struct
import zlib

import pytest

from polder_launcher import pngscale


def _chunk(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    return a if pa <= pb and pa <= pc else b if pb <= pc else c


def _filtered(kind: int, line: bytes, prev: bytes, bpp: int) -> bytes:
    """``line`` with scanline filter ``kind`` applied, its filter byte first."""
    out = bytearray([kind])
    for i, value in enumerate(line):
        a = line[i - bpp] if i >= bpp else 0
        b = prev[i]
        c = prev[i - bpp] if i >= bpp else 0
        predictor = (0, a, b, (a + b) // 2, _paeth(a, b, c))[kind]
        out.append((value - predictor) & 0xFF)
    return bytes(out)


def _rows(pixels: bytes, width: int, height: int, bpp: int, filters: list[int]) -> bytes:
    stride = width * bpp
    prev = bytes(stride)
    raw = b""
    for y in range(height):
        line = pixels[y * stride : (y + 1) * stride]
        raw += _filtered(filters[y % len(filters)], line, prev, bpp)
        prev = line
    return raw


def make_png(
    width: int,
    height: int,
    pixels: bytes,
    *,
    color: int = 6,
    depth: int = 8,
    interlace: int = 0,
    filters: tuple[int, ...] = (0,),
    idat: bytes | None = None,
    extra: tuple[tuple[bytes, bytes], ...] = (),
) -> bytes:
    """A PNG file of ``pixels`` (RGBA or RGB bytes, row by row); ``idat`` replaces the data."""
    bpp = 4 if color == 6 else 3
    if idat is None:
        idat = zlib.compress(_rows(pixels, width, height, bpp, list(filters)))
    header = struct.pack(">IIBBBBB", width, height, depth, color, 0, 0, interlace)
    return (
        pngscale.PNG_SIGNATURE
        + _chunk(b"IHDR", header)
        + b"".join(_chunk(kind, body) for kind, body in extra)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def _noise(count: int, seed: int = 7) -> bytes:
    return random.Random(seed).randbytes(count)


def _rgba_from_rgb(rgb: bytes) -> bytes:
    return b"".join(rgb[i : i + 3] + b"\xff" for i in range(0, len(rgb), 3))


# --- Decoding -----------------------------------------------------------------------------


@pytest.mark.parametrize("kind", [0, 1, 2, 3, 4])
def test_each_filter_decodes_back_to_the_rgba_pixels(kind):
    pixels = _noise(9 * 6 * 4)

    image = pngscale.decode(make_png(9, 6, pixels, filters=(kind,)))

    assert image == pngscale.Image(9, 6, pixels)


@pytest.mark.parametrize("kind", [0, 1, 2, 3, 4])
def test_each_filter_decodes_back_to_the_rgb_pixels_made_opaque(kind):
    pixels = _noise(9 * 6 * 3)

    image = pngscale.decode(make_png(9, 6, pixels, color=2, filters=(kind,)))

    assert image == pngscale.Image(9, 6, _rgba_from_rgb(pixels))


def test_rows_with_different_filters_decode_and_ancillary_chunks_are_skipped():
    pixels = _noise(8 * 10 * 4, seed=3)
    extra = ((b"sRGB", b"\x00"), (b"pHYs", bytes(9)), (b"PLTE", b"\x00\x00\x00"))

    data = make_png(8, 10, pixels, filters=(4, 0, 3, 1, 2), extra=extra)

    assert pngscale.decode(data) == pngscale.Image(8, 10, pixels)


def test_the_idat_data_may_be_split_over_chunks():
    pixels = _noise(5 * 5 * 4)
    whole = make_png(5, 5, pixels, filters=(4,))
    stream = zlib.compress(_rows(pixels, 5, 5, 4, [4]))
    split = whole.replace(
        _chunk(b"IDAT", stream), _chunk(b"IDAT", stream[:10]) + _chunk(b"IDAT", stream[10:])
    )

    assert split != whole
    assert pngscale.decode(split) == pngscale.Image(5, 5, pixels)


def test_encode_writes_a_png_that_decodes_to_the_same_pixels():
    image = pngscale.Image(7, 3, _noise(7 * 3 * 4))

    assert pngscale.decode(pngscale.encode(image)) == image


# --- Shrinking ----------------------------------------------------------------------------


def test_transparent_pixels_add_no_color_to_the_average():
    red, clear_green = b"\xff\x00\x00\xff", b"\x00\xff\x00\x00"
    image = pngscale.Image(2, 2, red + clear_green + clear_green + clear_green)

    assert pngscale.shrink(image, 2).rgba == b"\xff\x00\x00\x40", "red, a quarter opaque"


def test_colors_are_weighted_by_their_alpha():
    pixels = b"\xc8\x00\x00\xff" + b"\x00\x00\x64\x55" + b"\x00\x00\x00\x00" * 2
    image = pngscale.Image(2, 2, pixels)

    # Red 200 * 255 / 340, blue 100 * 85 / 340; alpha 340 / 4.
    assert pngscale.shrink(image, 2).rgba == bytes([150, 0, 25, 85])


def test_a_fully_transparent_block_stays_transparent_black():
    image = pngscale.Image(3, 3, b"\x10\x20\x30\x00" * 9)

    assert pngscale.shrink(image, 3).rgba == bytes(4)


def test_each_block_is_averaged_on_its_own():
    left, right = b"\x00\x00\x00\xff", b"\xff\xff\xff\xff"
    image = pngscale.Image(4, 2, (left * 2 + right * 2) * 2)

    assert pngscale.shrink(image, 2) == pngscale.Image(2, 1, left + right)


def test_shrink_refuses_a_factor_that_does_not_divide():
    with pytest.raises(ValueError, match="does not divide"):
        pngscale.shrink(pngscale.Image(4, 4, bytes(64)), 3)


def test_scaled_makes_each_whole_fraction_in_the_order_given():
    color = b"\x1f\x4e\x8a\xff"
    data = make_png(12, 12, color * 144, filters=(4,))

    copies = pngscale.scaled(data, (4, 6, 5, 3))

    assert [pngscale.decode(c) for c in copies] == [
        pngscale.Image(4, 4, color * 16),
        pngscale.Image(6, 6, color * 36),
        pngscale.Image(3, 3, color * 9),
    ], "5 is no whole fraction of 12 and is left out"


# --- What is not read ---------------------------------------------------------------------

PIXELS = _noise(4 * 4 * 4, seed=11)
RAW = _rows(PIXELS, 4, 4, 4, [0])


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(make_png(4, 4, PIXELS, depth=16), id="16 bits"),
        pytest.param(make_png(4, 4, PIXELS, color=3), id="palette"),
        pytest.param(make_png(4, 4, PIXELS, color=0), id="gray"),
        pytest.param(make_png(4, 4, PIXELS, color=4), id="gray and alpha"),
        pytest.param(make_png(4, 4, PIXELS, interlace=1), id="interlaced"),
        pytest.param(
            make_png(4, 4, PIXELS[:48], color=2, extra=((b"tRNS", bytes(6)),)), id="RGB with tRNS"
        ),
        pytest.param(make_png(4, 4, PIXELS, extra=((b"XyZw", b""),)), id="unknown critical"),
        pytest.param(make_png(4, 4, PIXELS, idat=zlib.compress(b"\x05" + RAW[1:])), id="filter 5"),
        pytest.param(make_png(4, 4, PIXELS, idat=zlib.compress(RAW)[:-6]), id="truncated zlib"),
        pytest.param(make_png(4, 4, PIXELS, idat=b"\x78\x9c" + bytes(30)), id="corrupt zlib"),
        pytest.param(make_png(4, 4, PIXELS, idat=zlib.compress(RAW[:-1])), id="one byte short"),
        pytest.param(make_png(4, 4, PIXELS, idat=zlib.compress(RAW + b"\0")), id="one byte long"),
        pytest.param(make_png(4, 4, PIXELS, idat=b""), id="no data"),
        pytest.param(make_png(4, 4, PIXELS)[:-20], id="cut off"),
        pytest.param(make_png(4, 4, PIXELS)[:40] + b"\0" + make_png(4, 4, PIXELS)[41:], id="crc"),
        pytest.param(make_png(4, 4, PIXELS)[8:], id="no signature"),
        pytest.param(make_png(0, 4, b""), id="no width"),
        pytest.param(make_png(512, 4, bytes(512 * 16)), id="wider than an icon"),
        pytest.param(b"", id="empty"),
    ],
)
def test_a_form_that_cannot_be_read_gives_no_copies(data):
    assert pngscale.decode(data) is None
    assert pngscale.scaled(data, (2, 1)) == ()


def test_a_non_square_image_gives_no_copies():
    assert pngscale.scaled(make_png(4, 2, PIXELS[:32]), (2, 1)) == ()


def test_a_stream_that_inflates_far_beyond_the_image_is_not_inflated(monkeypatch):
    bomb = zlib.compress(RAW + bytes(64 * 1024 * 1024), 9)
    assert len(bomb) < 128 * 1024, "small enough to pass the gateway's byte cap"
    produced: list[int] = []
    real = zlib.decompressobj

    class Counting:
        def __init__(self) -> None:
            self.inner = real()

        def decompress(self, data: bytes, max_length: int = 0) -> bytes:
            out = self.inner.decompress(data, max_length)
            produced.append(len(out))
            return out

        def flush(self, *args: int) -> bytes:
            raise AssertionError("flush has no bound on what it inflates")

        @property
        def eof(self) -> bool:
            return self.inner.eof

    monkeypatch.setattr(zlib, "decompressobj", Counting)

    assert pngscale.decode(make_png(4, 4, PIXELS, idat=bomb)) is None
    assert sum(produced) <= len(RAW) + 1
