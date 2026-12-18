"""Read a Windows shortcut (``.lnk``) in pure Python, without COM or a child process (#453).

The launcher only needs to know what an existing ``Polder.lnk`` starts. This module reads the
Shell Link Binary File Format ([MS-SHLLINK]) far enough for that:

- the ``ShellLinkHeader`` (size ``0x4C`` and the ``LinkCLSID``
  ``00021401-0000-0000-C000-000000000046``), its ``LinkFlags`` and ``IconIndex``;
- the ``LinkTargetIDList`` is skipped, never resolved;
- the ``LinkInfo``: ``LocalBasePath`` plus ``CommonPathSuffix``, the Unicode fields when the
  header has them (``LinkInfoHeaderSize`` of ``0x24`` or more), else the ANSI ones; and, when it
  names a network share, the ``CommonNetworkRelativeLink``: its ``DeviceName`` (a mapped drive
  such as ``Z:``) or else its ``NetName`` (``\\\\server\\share``), Unicode when it has them;
- the ``StringData``: description (``NAME_STRING``), relative path, working directory,
  arguments, and icon location, UTF-16 when ``IsUnicode`` is set.

The local path is :attr:`ShellLink.target`. The network form is kept apart, in
:attr:`ShellLink.network_target`: ``IShellLinkW`` writes only that form for a target on a mapped
drive or a share. It is text to compare and to show, never a path to look at, as probing it may
reach the network. A shortcut with only an ID list has no target of either kind: the ID list is
not resolved, so nothing is guessed. Anything malformed or truncated reads as None, as does a
string offset that points into a header. A file larger than :data:`MAX_BYTES` is not read.
Nothing here raises on bad input, and nothing is written.

ANSI strings are in the code page of the computer that wrote the shortcut. On Windows they are
decoded with that computer's code page (``mbcs``), elsewhere as Windows-1252; a byte that does
not decode makes the field unreadable rather than a guess.
"""

from __future__ import annotations

import codecs
import struct
import uuid
from dataclasses import dataclass
from pathlib import Path

#: A ``.lnk`` file larger than this is not read: Polder's shortcut is well under 4 KiB.
MAX_BYTES = 64 * 1024
HEADER_SIZE = 0x4C
LINK_CLSID = uuid.UUID("00021401-0000-0000-C000-000000000046").bytes_le

# LinkFlags
HAS_LINK_TARGET_ID_LIST = 0x00000001
HAS_LINK_INFO = 0x00000002
HAS_NAME = 0x00000004
HAS_RELATIVE_PATH = 0x00000008
HAS_WORKING_DIR = 0x00000010
HAS_ARGUMENTS = 0x00000020
HAS_ICON_LOCATION = 0x00000040
IS_UNICODE = 0x00000080
FORCE_NO_LINK_INFO = 0x00000100

# LinkInfoFlags
VOLUME_ID_AND_LOCAL_BASE_PATH = 0x00000001
COMMON_NETWORK_RELATIVE_LINK_AND_PATH_SUFFIX = 0x00000002

# CommonNetworkRelativeLinkFlags
VALID_DEVICE = 0x00000001

#: ``LinkInfoHeaderSize`` without and with the Unicode offsets.
LINK_INFO_HEADER_MIN = 0x1C
LINK_INFO_HEADER_UNICODE = 0x24
#: ``CommonNetworkRelativeLink`` header size without and with the Unicode offsets; it has them
#: when ``NetNameOffset`` is past the short header.
NETWORK_LINK_HEADER_MIN = 0x14
NETWORK_LINK_HEADER_UNICODE = 0x1C

_ANSI = "mbcs" if hasattr(codecs, "mbcs_decode") else "cp1252"


@dataclass(frozen=True)
class ShellLink:
    """What a shortcut starts, as far as Polder reads it. A field the file lacks is None."""

    target: str | None
    working_dir: str | None = None
    arguments: str | None = None
    icon_location: str | None = None
    icon_index: int = 0
    description: str | None = None
    #: The network form of the target (under a mapped drive letter, else under the share's UNC
    #: name) when the ``LinkInfo`` names a share: text to compare and show only, never to look at.
    network_target: str | None = None


class _Malformed(Exception):
    """The bytes are not a shortcut this module reads."""


def _u16(data: bytes, offset: int) -> int:
    if offset < 0 or offset + 2 > len(data):
        raise _Malformed
    value: int = struct.unpack_from("<H", data, offset)[0]
    return value


def _u32(data: bytes, offset: int) -> int:
    if offset < 0 or offset + 4 > len(data):
        raise _Malformed
    value: int = struct.unpack_from("<I", data, offset)[0]
    return value


def _ansi_raw(block: bytes, offset: int, minimum: int) -> bytes:
    """The bytes of a NUL-terminated ANSI string at ``offset``, past the ``minimum`` bytes of
    its header, which must end inside ``block``."""
    if offset < minimum or offset >= len(block):
        raise _Malformed
    end = block.find(b"\x00", offset)
    if end < 0:
        raise _Malformed
    return block[offset:end]


def _ansi_z(block: bytes, offset: int, minimum: int) -> str:
    """:func:`_ansi_raw`, decoded."""
    return _ansi_raw(block, offset, minimum).decode(_ANSI)


def _unicode_z(block: bytes, offset: int, minimum: int) -> str:
    """A NUL-terminated UTF-16LE string at ``offset``, past the ``minimum`` bytes of its
    header, which must end inside ``block``."""
    if offset < minimum or offset >= len(block):
        raise _Malformed
    for end in range(offset, len(block) - 1, 2):
        if block[end] == 0 and block[end + 1] == 0:
            return block[offset:end].decode("utf-16-le")
    raise _Malformed


def _string(block: bytes, ansi_at: int, unicode_at: int | None, minimum: int) -> str:
    """The Unicode string at ``unicode_at`` when there is one (a nonzero offset), else the ANSI
    one at ``ansi_at``; "" when neither offset is set."""
    if unicode_at:
        return _unicode_z(block, unicode_at, minimum)
    return _ansi_z(block, ansi_at, minimum) if ansi_at else ""


def _join(base: str, suffix: str) -> str:
    """A network name and ``CommonPathSuffix``, which starts after the separator."""
    if not suffix:
        return base
    return base + suffix if base.endswith("\\") else base + "\\" + suffix


def _network_name(info: bytes, header_size: int) -> str:
    """The ``CommonNetworkRelativeLink`` of a ``LinkInfo``: its ``DeviceName`` (a mapped drive
    letter) when it has one, else its ``NetName``; the Unicode form when there is one.

    Every string it names must lie past its header and end inside it, also the ones not used;
    an ANSI one is decoded only when it is used.
    """
    start = _u32(info, 0x14)
    if start < header_size:
        raise _Malformed
    size = _u32(info, start)
    if size < NETWORK_LINK_HEADER_MIN or start + size > len(info):
        raise _Malformed
    block = info[start : start + size]
    flags = _u32(block, 4)
    net_at = _u32(block, 8)
    has_unicode = net_at > NETWORK_LINK_HEADER_MIN
    head = NETWORK_LINK_HEADER_UNICODE if has_unicode else NETWORK_LINK_HEADER_MIN
    if head > size:
        raise _Malformed
    net = _ansi_raw(block, net_at, head)
    device = _ansi_raw(block, _u32(block, 0xC), head) if flags & VALID_DEVICE else None
    net_unicode = device_unicode = None
    if has_unicode:
        if net_unicode_at := _u32(block, 0x14):
            net_unicode = _unicode_z(block, net_unicode_at, head)
        if flags & VALID_DEVICE and (device_unicode_at := _u32(block, 0x18)):
            device_unicode = _unicode_z(block, device_unicode_at, head)
    if device_unicode:
        return device_unicode
    if device:
        return device.decode(_ANSI)
    return net_unicode or net.decode(_ANSI)


def _link_info(info: bytes) -> tuple[str | None, str | None]:
    """The local path (``LocalBasePath`` + ``CommonPathSuffix``) and the network form of a
    ``LinkInfo``; None for one it does not name."""
    header_size = _u32(info, 4)
    if header_size < LINK_INFO_HEADER_MIN or header_size > len(info):
        raise _Malformed
    flags = _u32(info, 8)
    unicode = header_size >= LINK_INFO_HEADER_UNICODE
    suffix = _string(info, _u32(info, 0x18), _u32(info, 0x20) if unicode else None, header_size)
    local: str | None = None
    if flags & VOLUME_ID_AND_LOCAL_BASE_PATH:
        base_at = _u32(info, 0x10)
        if not base_at:
            raise _Malformed
        base = _string(info, base_at, _u32(info, 0x1C) if unicode else None, header_size)
        local = (base + suffix) or None
    network: str | None = None
    if flags & COMMON_NETWORK_RELATIVE_LINK_AND_PATH_SUFFIX:
        network = _join(_network_name(info, header_size), suffix) or None
    return local, network


def _parse(data: bytes) -> ShellLink:
    if len(data) < HEADER_SIZE or _u32(data, 0) != HEADER_SIZE or data[4:20] != LINK_CLSID:
        raise _Malformed
    flags = _u32(data, 20)
    icon_index: int = struct.unpack_from("<i", data, 56)[0]
    offset = HEADER_SIZE
    if flags & HAS_LINK_TARGET_ID_LIST:
        offset += 2 + _u16(data, offset)  # skipped, never resolved
    target: str | None = None
    network_target: str | None = None
    if flags & HAS_LINK_INFO:
        size = _u32(data, offset)
        if size < LINK_INFO_HEADER_MIN or offset + size > len(data):
            raise _Malformed
        if not flags & FORCE_NO_LINK_INFO:
            target, network_target = _link_info(data[offset : offset + size])
        offset += size
    strings: list[str | None] = []
    unicode = bool(flags & IS_UNICODE)
    for flag in (HAS_NAME, HAS_RELATIVE_PATH, HAS_WORKING_DIR, HAS_ARGUMENTS, HAS_ICON_LOCATION):
        if not flags & flag:
            strings.append(None)
            continue
        count = _u16(data, offset)
        offset += 2
        length = count * 2 if unicode else count
        if offset + length > len(data):
            raise _Malformed
        raw = data[offset : offset + length]
        strings.append(raw.decode("utf-16-le") if unicode else raw.decode(_ANSI))
        offset += length
    description, _relative, working_dir, arguments, icon_location = strings
    return ShellLink(
        target=target,
        working_dir=working_dir,
        arguments=arguments,
        icon_location=icon_location,
        icon_index=icon_index,
        description=description,
        network_target=network_target,
    )


def parse(data: bytes) -> ShellLink | None:
    """The shortcut in ``data``; None when it is not one, is cut short, or is too large."""
    if len(data) > MAX_BYTES:
        return None
    try:
        return _parse(data)
    except (_Malformed, struct.error, UnicodeDecodeError, ValueError):
        return None


def read(path: Path) -> ShellLink | None:
    """The shortcut at ``path``; None when it cannot be read or is not a shortcut."""
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_BYTES + 1)
    except OSError:
        return None
    return parse(data)
