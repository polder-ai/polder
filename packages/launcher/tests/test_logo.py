"""Tests for the uploaded logo as a Windows icon (#234, #236): lookup, PNG check, ICO writer.

Everything is synthetic and lives in a temporary data directory: a small SQLite database with
the gateway's ``app_settings`` table, and PNG files built here from their chunks. Only the 192
pixel file is decoded, for the smaller copies in the icon (``test_pngscale.py`` tests that
part); no Windows API is called.

uv run pytest packages/launcher/tests/test_logo.py -q
"""

from __future__ import annotations

import json
import os
import sqlite3
import struct
import zlib
from pathlib import Path

import pytest

from polder_launcher import logo, pngscale, tray

ID = "0123456789abcdef0123456789abcdef"
OTHER_ID = "fedcba9876543210fedcba9876543210"


def _chunk(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


COLOR = b"\x1f\x4e\x8a\xff"


def png(width: int, height: int | None = None, *, interlace: int = 0) -> bytes:
    """A small, valid RGBA PNG of one color (``interlace`` only marks the header)."""
    height = width if height is None else height
    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, interlace)
    rows = b"".join(b"\x00" + COLOR * width for _ in range(height))
    return (
        logo.PNG_SIGNATURE
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(rows))
        + _chunk(b"IEND", b"")
    )


def _database(data_dir: Path, value: str | None) -> Path:
    path = data_dir / "db" / "threads.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE app_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, "
            "updated_at INTEGER NOT NULL, updated_by TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO app_settings VALUES ('branding.productName', '\"Polder AI\"', 1, 'a')"
        )
        if value is not None:
            conn.execute("INSERT INTO app_settings VALUES ('branding.logo', ?, 1, 'a')", (value,))
        conn.commit()
    finally:
        conn.close()
    return path


def _asset_set(data_dir: Path, asset_id: str = ID, **files: bytes) -> Path:
    folder = data_dir / "branding" / asset_id
    folder.mkdir(parents=True)
    contents = {"favicon-16": png(16), "favicon-32": png(32), "icon-192": png(192)}
    contents.update(files)
    for stem, data in contents.items():
        (folder / f"{stem}.png").write_bytes(data)
    return folder


@pytest.fixture(autouse=True)
def _no_cached_copies():
    """Each test makes the smaller copies itself, so a count of calls means the same."""
    logo._scaled.cache_clear()
    yield
    logo._scaled.cache_clear()


@pytest.fixture
def data_dir(tmp_path) -> Path:
    path = tmp_path / "data"
    path.mkdir()
    return path


@pytest.fixture
def uploaded(data_dir) -> Path:
    _database(data_dir, json.dumps(ID))
    _asset_set(data_dir)
    return data_dir


def _parse_ico(data: bytes) -> list[tuple[int, int, bytes]]:
    """(width, height, image) per entry, as Windows reads the directory."""
    reserved, kind, count = struct.unpack("<HHH", data[:6])
    assert (reserved, kind) == (0, 1)
    entries = []
    for i in range(count):
        width, height, colors, zero, planes, bits, size, offset = struct.unpack(
            "<BBBBHHII", data[6 + 16 * i : 22 + 16 * i]
        )
        assert (colors, zero, planes, bits) == (0, 0, 1, 32)
        entries.append((width or 256, height or 256, data[offset : offset + size]))
    return entries


# --- PNG header ---------------------------------------------------------------------------


def test_png_size_reads_the_header():
    assert logo.png_size(png(16)) == (16, 16)
    assert logo.png_size(png(40, 20)) == (40, 20)


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"GIF89a" + b"\x00" * 40,
        b"\xff\xd8\xff\xe0" + b"\x00" * 40,  # a JPEG named .png
        png(16)[:20],  # cut inside the header
        png(16)[:12] + b"IDAT" + png(16)[16:],  # IHDR not first
        png(16)[:29] + b"\x00\x00\x00\x00" + png(16)[33:],  # IHDR checksum wrong
        png(0),
        b"<svg xmlns='http://www.w3.org/2000/svg'/>" + b" " * 20,
    ],
)
def test_png_size_refuses_anything_else(data):
    assert logo.png_size(data) is None


# --- ICO writer ---------------------------------------------------------------------------


def test_ico_round_trip_keeps_each_png_with_its_size():
    small, large, huge = png(16), png(32), png(256)

    entries = _parse_ico(logo.ico_bytes([small, large, huge]))

    assert entries == [(16, 16, small), (32, 32, large), (256, 256, huge)]


def test_ico_bytes_refuses_what_an_icon_cannot_hold():
    with pytest.raises(ValueError, match="at least one"):
        logo.ico_bytes([])
    with pytest.raises(ValueError, match="PNG"):
        logo.ico_bytes([b"BM" + b"\x00" * 60])
    with pytest.raises(ValueError, match="256"):
        logo.ico_bytes([png(257, 1)])


# --- The setting --------------------------------------------------------------------------


def test_the_stored_asset_id_is_read(uploaded):
    assert logo.current_logo_id(uploaded) == ID


@pytest.mark.parametrize(
    "value",
    [
        None,  # no row: the default logo
        "not json",
        json.dumps(None),
        json.dumps(ID.upper()),
        json.dumps(ID + "\n"),
        json.dumps(ID[:-1]),
        json.dumps("../" + ID[3:]),
        json.dumps(["x"]),
    ],
)
def test_anything_but_an_asset_id_is_no_logo(data_dir, value):
    _database(data_dir, value)

    assert logo.current_logo_id(data_dir) is None


def test_no_database_or_no_table_is_no_logo(data_dir):
    assert logo.current_logo_id(data_dir) is None
    (data_dir / "db").mkdir()
    sqlite3.connect(data_dir / "db" / "threads.db").close()
    assert logo.current_logo_id(data_dir) is None
    (data_dir / "db" / "threads.db").write_bytes(b"not a database at all, just text" * 4)
    assert logo.current_logo_id(data_dir) is None


def test_the_database_is_only_read(uploaded):
    database = uploaded / "db" / "threads.db"
    before = database.read_bytes()

    logo.current_logo_id(uploaded)

    assert database.read_bytes() == before
    assert sorted(p.name for p in database.parent.iterdir()) == ["threads.db"]


# --- The files ----------------------------------------------------------------------------


def test_the_16_32_and_192_pixel_files_of_the_set_are_returned(uploaded):
    found = logo.uploaded_logo(uploaded)

    folder = (uploaded / "branding" / ID).resolve()
    names = ("favicon-16.png", "favicon-32.png", "icon-192.png")
    assert found == logo.Logo(ID, tuple(folder / name for name in names))


@pytest.mark.parametrize(
    "files",
    [
        {"favicon-16": png(32)},  # the wrong size
        {"favicon-32": png(32, 31)},
        {"favicon-16": b"\x89PNG\r\n\x1a\n" + b"\x00" * 40},  # a signature only
        {"favicon-32": b"<html><script></script></html>" + b" " * 40},
        {"favicon-16": png(16) + b"\x00" * (16 * 1024)},  # over the gateway's byte cap
        {"icon-192": png(96)},
        {"icon-192": b"GIF89a" + b"\x00" * 40},
        {"icon-192": png(192) + b"\x00" * (256 * 1024)},
    ],
)
def test_a_wrong_file_is_no_logo(data_dir, files):
    _database(data_dir, json.dumps(ID))
    _asset_set(data_dir, **files)

    assert logo.uploaded_logo(data_dir) is None
    assert logo.logo_icon(data_dir) is None


def test_a_missing_file_or_set_is_no_logo(data_dir):
    _database(data_dir, json.dumps(ID))
    assert logo.uploaded_logo(data_dir) is None, "the id is set, the set is not there"
    folder = _asset_set(data_dir)
    (folder / "icon-192.png").unlink()
    assert logo.uploaded_logo(data_dir) is None
    assert logo.logo_icon(data_dir) is None
    (folder / "icon-192.png").write_bytes(png(192))
    (folder / "favicon-32.png").unlink()
    assert logo.uploaded_logo(data_dir) is None


def test_the_set_of_another_id_is_not_used(data_dir):
    _database(data_dir, json.dumps(ID))
    _asset_set(data_dir, OTHER_ID)

    assert logo.uploaded_logo(data_dir) is None


@pytest.mark.parametrize("asset_id", ["..", "../branding", ID[:16] + "/../" + ID[:12], ""])
def test_an_id_that_is_not_an_asset_id_never_names_a_path(data_dir, asset_id):
    _asset_set(data_dir)

    assert logo.logo_files(data_dir / "branding", asset_id) is None


def _symlink(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):
        pytest.skip("this system cannot create symbolic links")


def test_a_link_out_of_the_asset_folder_is_refused(data_dir, tmp_path):
    _database(data_dir, json.dumps(ID))
    folder = _asset_set(data_dir)
    outside = tmp_path / "outside.png"
    outside.write_bytes(png(16))
    (folder / "favicon-16.png").unlink()
    _symlink(folder / "favicon-16.png", outside)

    assert logo.uploaded_logo(data_dir) is None


def test_a_linked_asset_folder_is_refused(data_dir, tmp_path):
    _database(data_dir, json.dumps(ID))
    elsewhere = _asset_set(tmp_path / "elsewhere")
    (data_dir / "branding").mkdir()
    _symlink(data_dir / "branding" / ID, elsewhere)

    assert logo.uploaded_logo(data_dir) is None


# --- The icon file ------------------------------------------------------------------------


def test_logo_icon_writes_an_ico_of_the_files_and_the_sizes_between(uploaded):
    path = logo.logo_icon(uploaded)

    assert path == uploaded / "launcher" / f"logo-{ID}.ico"
    entries = _parse_ico(path.read_bytes())
    assert [(width, height) for width, height, _ in entries] == [
        (side, side) for side in (16, 32, 48, 64, 96, 192)
    ]
    assert [entries[i][2] for i in (0, 1, 5)] == [png(16), png(32), png(192)], "files as stored"
    for side, _, image in entries[2:5]:
        assert pngscale.decode(image) == pngscale.Image(side, side, COLOR * side * side)
    assert sorted(p.name for p in path.parent.iterdir()) == [path.name], "no temporary left"


def test_a_192_pixel_file_that_cannot_be_decoded_gives_the_three_files(data_dir):
    _database(data_dir, json.dumps(ID))
    _asset_set(data_dir, **{"icon-192": png(192, interlace=1)})

    path = logo.logo_icon(data_dir)

    assert path is not None
    assert _parse_ico(path.read_bytes()) == [
        (16, 16, png(16)),
        (32, 32, png(32)),
        (192, 192, png(192, interlace=1)),
    ]


def test_the_smaller_copies_are_made_once_for_an_unchanged_file(uploaded, monkeypatch):
    calls: list[bytes] = []
    real = pngscale.scaled

    def scaled(data, sides):
        calls.append(data)
        return real(data, sides)

    monkeypatch.setattr(pngscale, "scaled", scaled)
    first = logo.logo_icon(uploaded)
    assert first is not None
    first.unlink()

    assert logo.logo_icon(uploaded) == first
    assert len(_parse_ico(first.read_bytes())) == 6
    assert calls == [png(192)]


def test_logo_icon_rewrites_a_changed_file_and_keeps_an_equal_one(uploaded):
    path = logo.logo_icon(uploaded)
    assert path is not None
    first = path.stat().st_mtime_ns
    assert logo.logo_icon(uploaded) == path
    assert path.stat().st_mtime_ns == first, "an equal icon is not written again"

    path.write_bytes(b"damaged")

    assert logo.logo_icon(uploaded) == path
    assert _parse_ico(path.read_bytes())[0][2] == png(16)


def test_without_a_logo_nothing_is_written(data_dir):
    _database(data_dir, None)
    _asset_set(data_dir)

    assert logo.logo_icon(data_dir) is None
    assert not (data_dir / "launcher").exists()


def test_remove_other_icons_keeps_the_current_one_and_foreign_files(uploaded):
    current = logo.logo_icon(uploaded)
    folder = uploaded / "launcher"
    old = folder / f"logo-{OTHER_ID}.ico"
    old.write_bytes(b"old")
    (folder / "notes.txt").write_text("mine", encoding="utf-8")

    assert logo.remove_other_icons(uploaded, keep=current) == [old]

    assert sorted(p.name for p in folder.iterdir()) == [f"logo-{ID}.ico", "notes.txt"]
    assert logo.remove_other_icons(uploaded, keep=None) == [current]


def test_the_icon_is_written_through_a_new_private_file_and_no_temporary_stays(
    uploaded, monkeypatch
):
    names: list[str] = []
    real_replace = os.replace

    def replace(src, dst):
        names.append(Path(src).name)
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    path = logo.logo_icon(uploaded)
    path.unlink()
    assert logo.logo_icon(uploaded) == path

    assert len(names) == 2
    assert names[0] != names[1], "each write uses a name of its own"
    assert all(logo._TEMPORARY_ICON.fullmatch(n) for n in names)
    assert sorted(p.name for p in path.parent.iterdir()) == [path.name]


def test_a_failed_write_removes_its_temporary_file(uploaded, monkeypatch):
    def replace(src, dst):
        raise PermissionError("in use")

    monkeypatch.setattr(os, "replace", replace)

    assert logo.logo_icon(uploaded) is None
    assert list((uploaded / "launcher").iterdir()) == []


def test_remove_other_icons_removes_only_its_own_stale_temporary_files(uploaded):
    current = logo.logo_icon(uploaded)
    folder = uploaded / "launcher"
    stale = folder / f".logo-{OTHER_ID}.ico.4242.0a1b2c3d.tmp"
    stale.write_bytes(b"half")
    foreign = [
        folder / ".other.tmp",
        folder / f".logo-{ID}.ico.tmp",
        folder / "x.ico.1.0a1b2c3d.tmp",
    ]
    for path in foreign:
        path.write_bytes(b"mine")

    assert logo.remove_other_icons(uploaded, keep=current) == [stale]

    assert all(path.exists() for path in foreign)


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="needs O_NOFOLLOW")
def test_a_link_swapped_in_after_the_check_is_not_followed(data_dir, tmp_path, monkeypatch):
    folder = _asset_set(data_dir)
    outside = tmp_path / "outside.png"
    outside.write_bytes(png(16))
    target = folder / "favicon-16.png"
    real_resolve = Path.resolve

    def resolve(self, strict=False):
        result = real_resolve(self, strict=strict)
        if self == target:  # the check passes; then the file is swapped for a link
            target.unlink()
            target.symlink_to(outside)
        return result

    monkeypatch.setattr(Path, "resolve", resolve)

    assert logo._read_png(target, folder.resolve(), 16, 16 * 1024) is None


def test_a_file_over_its_cap_is_refused_by_its_size(data_dir):
    folder = _asset_set(data_dir, **{"favicon-16": png(16) + b"\0" * 16 * 1024})

    assert logo._read_png(folder / "favicon-16.png", folder.resolve(), 16, 16 * 1024) is None


# --- The tray's watch ---------------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_the_tray_looks_for_a_new_logo_at_most_once_a_minute(tmp_path):
    clock = Clock()
    answers: list[Path | None] = [None, tmp_path / "a.ico", tmp_path / "b.ico", None]
    calls: list[Path] = []

    def find(data_dir: Path) -> Path | None:
        calls.append(data_dir)
        return answers[len(calls) - 1]

    watch = tray.LogoWatch(tmp_path, find=find, clock=clock)

    assert watch.check() is False, "no logo, as before"
    clock.now += 59
    assert watch.check() is False
    assert len(calls) == 1, "not looked again within the minute"
    clock.now += 1
    assert watch.check() is True
    assert watch.current == tmp_path / "a.ico"
    clock.now += 60
    assert watch.check() is True
    assert watch.current == tmp_path / "b.ico"
    clock.now += 60
    assert watch.check() is True, "back to polder.ico after a reset"
    assert watch.current is None


def test_a_failing_lookup_falls_back_to_polder_ico(tmp_path):
    def find(data_dir: Path) -> Path | None:
        raise RuntimeError("broken")

    watch = tray.LogoWatch(tmp_path, find=find, current=tmp_path / "a.ico")

    assert watch.check() is True
    assert watch.current is None


def test_a_checkout_without_a_data_dir_never_looks(tmp_path):
    def find(data_dir: Path) -> Path | None:
        raise AssertionError("not called")

    watch = tray.LogoWatch(None, find=find)

    assert watch.check() is False
    assert watch.current is None


def test_the_watch_finds_a_real_upload(uploaded):
    watch = tray.LogoWatch(uploaded)

    assert watch.check() is True
    assert watch.current == uploaded / "launcher" / f"logo-{ID}.ico"
