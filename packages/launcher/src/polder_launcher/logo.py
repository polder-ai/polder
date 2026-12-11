"""The uploaded logo as a Windows icon, for the tray and the Start menu shortcut (#234, #236).

An administrator can upload a logo in the web app (ADR 0012). The API gateway checks it and
stores one set of PNG files under a random asset id, and records that id as the setting
``branding.logo`` (``apps/api/src/settings/logo.service.ts`` and ``settings.service.ts``)::

    <data>/branding/<id>/favicon-16.png       16 x 16 pixels (and more sizes beside it)
    <data>/branding/<id>/favicon-32.png       32 x 32 pixels
    <data>/branding/<id>/icon-192.png         192 x 192 pixels
    <data>/db/threads.db                      table app_settings, key "branding.logo",
                                              value the id as a JSON string

This module reads both locally, with the standard library only: no gateway has to run, and
nothing goes over the network.

- :func:`current_logo_id` opens the database read-only and returns the stored id when it has
  the form the gateway generates (32 lower-case hex digits); anything else is None.
- :func:`logo_files` returns the 16, 32 and 192 pixel files of a set when each is a regular
  file directly inside ``<branding>/<id>/`` (no link out of it), at most the gateway's byte cap,
  with the PNG signature and an intact ``IHDR`` header of exactly the expected size.
- :func:`ico_bytes` wraps PNG images into an ``.ico`` file with PNG entries (Windows Vista and
  later read those), without an image library.
- :func:`logo_icon` writes that icon once per asset id into ``<data>/launcher/``, a folder only
  the launcher writes, and returns its path. Besides the three files it holds 48, 64 and 96
  pixel copies of the 192 pixel one (:mod:`polder_launcher.pngscale`): Windows stretches the
  next smaller entry for any size below the next larger one, so without them the Start menu on
  a 175% screen would show a stretched 32 pixel image. When the 192 pixel file is a form that
  module cannot read, the icon holds the three files only.

Every problem gives None, and the caller shows the bundle's ``polder.ico``. Only data-directory
mode is covered, which an installed bundle always uses: a checkout, or a database moved with
``threads.databasePath``, keeps ``polder.ico``. The logo's bytes are never logged.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import secrets
import sqlite3
import stat
import struct
import zlib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from polder_launcher import pngscale
from polder_sdk import paths

#: The gateway's setting row (LOGO_SETTING_KEY in settings.service.ts) and its database file.
LOGO_SETTING_KEY = "branding.logo"
DATABASE_NAME = "threads.db"
#: The asset id as the gateway generates it (LOGO_ID_PATTERN in shared-types).
LOGO_ID_PATTERN = re.compile(r"[0-9a-f]{32}")
#: The variants the icon is made of: file stem in the set, side in pixels, and the gateway's
#: byte cap for that variant (LOGO_VARIANT_MAX_BYTES in png-check.ts).
ICON_VARIANTS: tuple[tuple[str, int, int], ...] = (
    ("favicon-16", 16, 16 * 1024),
    ("favicon-32", 32, 32 * 1024),
    ("icon-192", 192, 256 * 1024),
)
#: The sides made from the largest variant, which the icon holds between the variants.
SCALED_SIDES = (48, 64, 96)
#: ``<data>/launcher/logo-<id>.ico``: the launcher's own folder; the gateway never touches it.
CACHE_DIR_NAME = "launcher"
ICON_PREFIX = "logo-"
ICON_SUFFIX = ".ico"
_CACHED_ICON = re.compile(rf"{ICON_PREFIX}[0-9a-f]{{32}}\{ICON_SUFFIX}")
#: The temporary file :func:`_write` makes: ``.<icon name>.<process id>.<8 hex digits>.tmp``.
_TEMPORARY_ICON = re.compile(
    rf"\.{ICON_PREFIX}[0-9a-f]{{32}}\{ICON_SUFFIX}\.\d+\.[0-9a-f]{{8}}\.tmp"
)
#: How long a read waits while the gateway writes the database; the tray retries a minute later.
DATABASE_TIMEOUT_S = 1.0

#: Open flags that exist on some platforms only: no following of a final link (POSIX), and no
#: newline translation (Windows).
_NO_FOLLOW = getattr(os, "O_NOFOLLOW", 0)
_BINARY = getattr(os, "O_BINARY", 0)

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_IHDR_LENGTH = 13
#: Signature, then the IHDR chunk: length, type, 13 bytes of data, CRC.
_PNG_HEADER_BYTES = len(PNG_SIGNATURE) + 8 + _IHDR_LENGTH + 4
#: The largest side an ICO directory entry can state (0 there means 256).
ICO_MAX_SIDE = 256


@dataclass(frozen=True)
class Logo:
    """The uploaded logo's files the icon is made of, in the order of :data:`ICON_VARIANTS`."""

    asset_id: str
    pngs: tuple[Path, ...]


def is_logo_id(value: object) -> bool:
    """Whether ``value`` is an asset id of the form the gateway generates."""
    return isinstance(value, str) and LOGO_ID_PATTERN.fullmatch(value) is not None


def png_size(data: bytes) -> tuple[int, int] | None:
    """Width and height of a PNG image, from its signature and ``IHDR`` chunk; None otherwise.

    Only the header is checked (signature, ``IHDR`` first with 13 bytes and a matching CRC, a
    non-zero size); the gateway checked every chunk on upload.
    """
    if len(data) < _PNG_HEADER_BYTES or not data.startswith(PNG_SIGNATURE):
        return None
    start = len(PNG_SIGNATURE)
    length, kind = struct.unpack(">I4s", data[start : start + 8])
    if length != _IHDR_LENGTH or kind != b"IHDR":
        return None
    body = data[start + 8 : start + 8 + _IHDR_LENGTH]
    (crc,) = struct.unpack(">I", data[start + 8 + _IHDR_LENGTH : _PNG_HEADER_BYTES])
    if zlib.crc32(kind + body) != crc:
        return None
    width, height = struct.unpack(">II", body[:8])
    if width == 0 or height == 0:
        return None
    return width, height


def current_logo_id(data_dir: Path) -> str | None:
    """The asset id of ``branding.logo`` in the gateway's database; None for the default logo.

    The database is opened read-only (``mode=ro``): the launcher never writes it. A missing
    file, a database without the table, a busy or unreadable one, and a value that is not an
    asset id all give None.
    """
    database = data_dir / paths.DB_DIR_NAME / DATABASE_NAME
    try:
        if not database.is_file():
            return None
        uri = f"{database.resolve().as_uri()}?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=DATABASE_TIMEOUT_S)) as conn:
            row = conn.execute(
                "SELECT value FROM app_settings WHERE key = ?", (LOGO_SETTING_KEY,)
            ).fetchone()
    except (OSError, sqlite3.Error):
        return None
    if row is None or not isinstance(row[0], str):
        return None
    try:
        value = json.loads(row[0])
    except ValueError:
        return None
    return value if is_logo_id(value) else None


def _read_png(path: Path, folder: Path, side: int, cap: int) -> bytes | None:
    """The bytes of ``path`` when it is a checked PNG of ``side`` pixels inside ``folder``."""
    try:
        if path.resolve(strict=True).parent != folder:
            return None
        # Open without following a link, then judge the open file: a swap after the check
        # above cannot make this read another file. (Windows has no O_NOFOLLOW; the parent
        # check above is what covers a link there.)
        fd = os.open(path, os.O_RDONLY | _NO_FOLLOW | _BINARY)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > cap:
                return None
            data = handle.read(cap + 1)
    except OSError:
        return None
    if len(data) > cap or png_size(data) != (side, side):
        return None
    return data


def _checked(branding_dir: Path, asset_id: str) -> list[tuple[Path, bytes]] | None:
    """Each icon variant of the set ``asset_id``, checked; None when one is missing or wrong."""
    if not is_logo_id(asset_id):
        return None
    candidate = branding_dir / asset_id
    try:
        if candidate.is_symlink():
            return None
        root = branding_dir.resolve(strict=True)
        folder = candidate.resolve(strict=True)
    except OSError:
        return None
    if folder != root / asset_id or not folder.is_dir():
        return None
    found: list[tuple[Path, bytes]] = []
    for stem, side, cap in ICON_VARIANTS:
        path = folder / f"{stem}.png"
        data = _read_png(path, folder, side, cap)
        if data is None:
            return None
        found.append((path, data))
    return found


def logo_files(branding_dir: Path, asset_id: str) -> Logo | None:
    """The 16, 32 and 192 pixel PNG files of the set ``asset_id`` in ``branding_dir``, checked."""
    found = _checked(branding_dir, asset_id)
    return None if found is None else Logo(asset_id, tuple(path for path, _ in found))


def uploaded_logo(data_dir: Path) -> Logo | None:
    """The current uploaded logo's 16, 32 and 192 pixel PNG files; None for the default logo."""
    asset_id = current_logo_id(data_dir)
    if asset_id is None:
        return None
    return logo_files(data_dir / paths.BRANDING_DIR_NAME, asset_id)


def ico_bytes(images: Sequence[bytes]) -> bytes:
    """An ``.ico`` file holding ``images`` (PNG files, at most 256 pixels a side) as entries.

    Raises:
        ValueError: no image, or one that is not a PNG or is larger than 256 pixels.
    """
    if not images:
        raise ValueError("an icon needs at least one image")
    entries: list[bytes] = []
    offset = 6 + 16 * len(images)
    for data in images:
        size = png_size(data)
        if size is None:
            raise ValueError("an icon image must be a PNG file")
        width, height = size
        if width > ICO_MAX_SIDE or height > ICO_MAX_SIDE:
            raise ValueError(f"an icon image is at most {ICO_MAX_SIDE} pixels a side")
        # Width, height (0 means 256), colors, reserved, planes, bits per pixel, size, offset.
        entries.append(
            struct.pack("<BBBBHHII", width % 256, height % 256, 0, 0, 1, 32, len(data), offset)
        )
        offset += len(data)
    # Reserved, type 1 (icon), count.
    return struct.pack("<HHH", 0, 1, len(images)) + b"".join(entries) + b"".join(images)


@functools.lru_cache(maxsize=1)
def _scaled(largest: bytes) -> tuple[bytes, ...]:
    """The :data:`SCALED_SIDES` copies of ``largest``, or none; kept for the tray's next look."""
    return pngscale.scaled(largest, SCALED_SIDES)


def icon_dir(data_dir: Path) -> Path:
    """``<data>/launcher``: where :func:`logo_icon` writes."""
    return data_dir / CACHE_DIR_NAME


def _write(target: Path, data: bytes) -> None:
    """Write ``data`` to ``target`` in one step, so no reader sees half an icon."""
    folder = target.parent
    # Not ensure_private_dir: that starts icacls on Windows, and the windowless tray would flash
    # a console. The folder inherits the data directory's owner-only access list there, and
    # gets 0700 here. The icon holds only the logo, which the gateway serves to anyone anyway.
    folder.mkdir(mode=paths.PRIVATE_MODE, exist_ok=True)
    temporary = folder / f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        # O_EXCL: a name that exists (or is a link) is never opened, only a new file is made.
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _BINARY, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def logo_icon(data_dir: Path) -> Path | None:
    """The ``.ico`` of the current uploaded logo, written when it is missing or differs.

    The file name carries the asset id, so a new logo is a new file, and Windows does not show
    an old icon it cached for the same path. None while the default logo applies, and on any
    problem: the caller then uses ``polder.ico``.
    """
    asset_id = current_logo_id(data_dir)
    if asset_id is None:
        return None
    found = _checked(data_dir / paths.BRANDING_DIR_NAME, asset_id)
    if found is None:
        return None
    *smaller, largest = (png for _, png in found)
    data = ico_bytes([*smaller, *_scaled(largest), largest])
    target = icon_dir(data_dir) / f"{ICON_PREFIX}{asset_id}{ICON_SUFFIX}"
    try:
        if not (target.is_file() and not target.is_symlink() and target.read_bytes() == data):
            _write(target, data)
    except OSError:
        return None
    return target


def remove_other_icons(data_dir: Path, keep: Path | None) -> list[Path]:
    """Delete the logo icons in ``<data>/launcher`` except ``keep``; returns what was deleted.

    Only names :func:`logo_icon` writes are touched: the icons, and the temporary files of a
    write that did not finish. A file that cannot be deleted (Explorer
    may have it open) stays; the next run tries again.
    """
    folder = icon_dir(data_dir)
    removed: list[Path] = []
    try:
        names = sorted(p.name for p in folder.iterdir())
    except OSError:
        return removed
    for name in names:
        path = folder / name
        if not (_CACHED_ICON.fullmatch(name) or _TEMPORARY_ICON.fullmatch(name)) or (
            keep is not None and path == keep
        ):
            continue
        with contextlib.suppress(OSError):
            path.unlink()
            removed.append(path)
    return removed
