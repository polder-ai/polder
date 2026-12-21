"""Tests for the pure-Python ``.lnk`` reader (#453): what a shortcut starts, without COM.

Every shortcut here is built in the test by :func:`build_lnk`, field by field as [MS-SHLLINK]
lays them out: the header, an optional ID list, the ``LinkInfo`` (ANSI, or with the Unicode
fields; a local path, a network share, or both), and the ``StringData``. Runs on every OS.

uv run pytest packages/launcher/tests/test_lnk.py -q
"""

from __future__ import annotations

import random
import struct
import uuid
from pathlib import Path

import pytest

from polder_launcher import lnk

CLSID = uuid.UUID("00021401-0000-0000-C000-000000000046").bytes_le
#: A ``LinkTargetIDList``: its ``IDListSize`` (6), then one ``ItemID`` (its own size, 4, which
#: counts its two size bytes, then two bytes of data) and the two-byte ``TerminalID``. The reader
#: skips it unread, so the data need not name a real Shell item.
ID_LIST = struct.pack("<H", 6) + struct.pack("<H", 4) + b"\x1f\x50" + b"\x00\x00"
POLDER = r"C:\Polder"  # hygiene: allow
UMLAUT = r"C:\Pölder"  # hygiene: allow
SHARE = r"\\host.example.test\share"
NETWORK_SUFFIX = r"Pölder\Polder.cmd"
UNICODE_DIR = POLDER + r"\pölder-0.1.0"
CMD = POLDER + r"\Polder.cmd"
ICO = POLDER + r"\polder.ico"


def _link_info(
    base: bytes,
    suffix: bytes = b"",
    *,
    base_unicode: str | None = None,
    suffix_unicode: str = "",
    flags: int = 0x1,
) -> bytes:
    """A ``LinkInfo``: a ``VolumeID``, ``LocalBasePath``, ``CommonPathSuffix``, and with
    ``base_unicode`` the Unicode offsets (header size 0x24) and strings."""
    header_size = 0x24 if base_unicode is not None else 0x1C
    volume = struct.pack("<IIII", 0x11, 3, 0x12345678, 0x10) + b"\x00"
    base_z = base + b"\x00"
    suffix_z = suffix + b"\x00"
    volume_offset = header_size
    base_offset = volume_offset + len(volume)
    suffix_offset = base_offset + len(base_z)
    body = volume + base_z + suffix_z
    offsets_unicode = b""
    tail = b""
    if base_unicode is not None:
        base_unicode_z = base_unicode.encode("utf-16-le") + b"\x00\x00"
        suffix_unicode_z = suffix_unicode.encode("utf-16-le") + b"\x00\x00"
        base_unicode_offset = header_size + len(body)
        suffix_unicode_offset = base_unicode_offset + len(base_unicode_z)
        offsets_unicode = struct.pack("<II", base_unicode_offset, suffix_unicode_offset)
        tail = base_unicode_z + suffix_unicode_z
    size = header_size + len(body) + len(tail)
    head = struct.pack(
        "<IIIIIII", size, header_size, flags, volume_offset, base_offset, 0, suffix_offset
    )
    return head + offsets_unicode + body + tail


def _z(text: str, unicode: bool) -> bytes:
    """``text`` NUL-terminated: UTF-16LE, or ANSI with ``?`` for each character outside ASCII."""
    if unicode:
        return text.encode("utf-16-le") + b"\x00\x00"
    return text.encode("ascii", errors="replace") + b"\x00"


def network_link_info(
    net_name: str,
    suffix: str,
    *,
    device: str | None = None,
    unicode: bool = True,
    local: str | None = None,
) -> bytes:
    """A ``LinkInfo`` that names a network share, as ``IShellLinkW`` writes one for a target on
    a share or a mapped drive: a ``CommonNetworkRelativeLink`` with ``NetName`` (and
    ``DeviceName`` with ``device``) and the ``CommonPathSuffix``. ``unicode`` adds the Unicode
    offsets and strings to both headers; ``local`` adds a ``VolumeID`` and ``LocalBasePath``.
    """
    header_size = 0x24 if unicode else 0x1C
    link_head = 0x1C if unicode else 0x14
    net_z = _z(net_name, False)
    device_z = b"" if device is None else _z(device, False)
    net_at = link_head
    device_at = 0 if device is None else net_at + len(net_z)
    link_body = net_z + device_z
    link_unicode = b""
    if unicode:
        net_unicode_at = link_head + len(link_body)
        net_unicode_z = _z(net_name, True)
        device_unicode_at = 0 if device is None else net_unicode_at + len(net_unicode_z)
        link_unicode = struct.pack("<II", net_unicode_at, device_unicode_at)
        link_body += net_unicode_z + (b"" if device is None else _z(device, True))
    link_flags = 0x2 | (0x1 if device is not None else 0)  # ValidNetType, ValidDevice
    link_size = link_head + len(link_body)
    network = (
        struct.pack("<IIIII", link_size, link_flags, net_at, device_at, 0x00020000)
        + link_unicode
        + link_body
    )
    flags = 0x2
    body = b""
    volume_at = base_at = 0
    if local is not None:
        flags |= 0x1
        volume_at = header_size
        body += struct.pack("<IIII", 0x11, 3, 0x12345678, 0x10) + b"\x00"
        base_at = header_size + len(body)
        body += _z(local, False)
    network_at = header_size + len(body)
    body += network
    suffix_at = header_size + len(body)
    body += _z(suffix, False)
    offsets_unicode = b""
    if unicode:
        base_unicode_at = 0
        if local is not None:
            base_unicode_at = header_size + len(body)
            body += _z(local, True)
        suffix_unicode_at = header_size + len(body)
        body += _z(suffix, True)
        offsets_unicode = struct.pack("<II", base_unicode_at, suffix_unicode_at)
    size = header_size + len(body)
    head = struct.pack(
        "<IIIIIII", size, header_size, flags, volume_at, base_at, network_at, suffix_at
    )
    return head + offsets_unicode + body


def _string(text: str, unicode: bool) -> bytes:
    raw = text.encode("utf-16-le") if unicode else text.encode("ascii")
    return struct.pack("<H", len(raw) // 2 if unicode else len(raw)) + raw


def build_lnk(
    target: str | None,
    *,
    working_dir: str | None = None,
    arguments: str | None = None,
    icon_location: str | None = None,
    icon_index: int = 0,
    description: str | None = None,
    relative_path: str | None = None,
    unicode: bool = True,
    link_info_unicode: bool | None = None,
    suffix: str = "",
    id_list: bytes | None = None,
    extra_flags: int = 0,
    link_info: bytes | None = None,
) -> bytes:
    """A shortcut file whose ``LinkInfo`` names ``target`` (none for None).

    ``unicode`` picks UTF-16 ``StringData`` (``IsUnicode``); ``link_info_unicode`` (default:
    the same) adds the Unicode ``LinkInfo`` fields, with an ANSI path of ``?`` for each
    character outside ASCII, as Windows writes it. ``suffix`` is split off the target into
    ``CommonPathSuffix``. ``link_info`` replaces the ``LinkInfo`` built from ``target``.
    """
    with_unicode_info = unicode if link_info_unicode is None else link_info_unicode
    flags = extra_flags
    parts: list[bytes] = []
    if id_list is not None:
        flags |= lnk.HAS_LINK_TARGET_ID_LIST
        parts.append(id_list)
    if link_info is not None:
        flags |= lnk.HAS_LINK_INFO
        parts.append(link_info)
    elif target is not None:
        flags |= lnk.HAS_LINK_INFO
        base = target[: len(target) - len(suffix)] if suffix else target
        ansi = base.encode("ascii", errors="replace")
        if with_unicode_info:
            parts.append(
                _link_info(ansi, suffix.encode("ascii"), base_unicode=base, suffix_unicode=suffix)
            )
        else:
            parts.append(_link_info(ansi, suffix.encode("ascii")))
    for flag, value in (
        (lnk.HAS_NAME, description),
        (lnk.HAS_RELATIVE_PATH, relative_path),
        (lnk.HAS_WORKING_DIR, working_dir),
        (lnk.HAS_ARGUMENTS, arguments),
        (lnk.HAS_ICON_LOCATION, icon_location),
    ):
        if value is not None:
            flags |= flag
            parts.append(_string(value, unicode))
    if unicode:
        flags |= lnk.IS_UNICODE
    header = struct.pack(
        "<I16sIIQQQIiIHHII",
        lnk.HEADER_SIZE,
        CLSID,
        flags,
        0x20,  # FILE_ATTRIBUTE_ARCHIVE
        0,
        0,
        0,
        0,
        icon_index,
        1,  # SW_SHOWNORMAL
        0,
        0,
        0,
        0,
    )
    assert len(header) == lnk.HEADER_SIZE
    return header + b"".join(parts) + b"\x00\x00\x00\x00"  # the terminal block of ExtraData


# ---------------------------------------------------------------------------
# What a shortcut starts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("id_list", [None, ID_LIST], ids=["without-id-list", "with-id-list"])
def test_a_unicode_shortcut_reads_every_field(id_list: bytes | None) -> None:
    data = build_lnk(
        UNICODE_DIR + r"\Polder.cmd",
        working_dir=UNICODE_DIR,
        arguments="--no-tray",
        icon_location=UNICODE_DIR + r"\polder.ico",
        icon_index=2,
        description="Start Polder",
        relative_path=r".\Polder.cmd",
        id_list=id_list,
    )

    link = lnk.parse(data)

    assert link == lnk.ShellLink(
        target=UNICODE_DIR + r"\Polder.cmd",
        working_dir=UNICODE_DIR,
        arguments="--no-tray",
        icon_location=UNICODE_DIR + r"\polder.ico",
        icon_index=2,
        description="Start Polder",
    )


@pytest.mark.parametrize("id_list", [None, ID_LIST], ids=["without-id-list", "with-id-list"])
def test_an_ansi_shortcut_reads_every_field(id_list: bytes | None) -> None:
    data = build_lnk(
        CMD,
        working_dir=POLDER,
        icon_location=ICO,
        description="Start Polder",
        unicode=False,
        id_list=id_list,
    )

    link = lnk.parse(data)

    assert link is not None
    assert link.target == CMD
    assert link.working_dir == POLDER
    assert link.arguments is None
    assert link.icon_location == ICO
    assert link.description == "Start Polder"


def test_the_unicode_path_wins_over_the_ansi_one() -> None:
    data = build_lnk(UMLAUT + r"\Polder.cmd", unicode=False, link_info_unicode=True)

    link = lnk.parse(data)

    assert link is not None
    assert link.target == UMLAUT + r"\Polder.cmd", "not the ANSI path with a question mark"


@pytest.mark.parametrize("unicode", [False, True], ids=["ansi", "unicode"])
def test_the_common_path_suffix_follows_the_local_base_path(unicode: bool) -> None:
    data = build_lnk(CMD, suffix="Polder.cmd", link_info_unicode=unicode)

    link = lnk.parse(data)

    assert link is not None
    assert link.target == CMD


def test_a_shortcut_without_link_info_has_no_target() -> None:
    data = build_lnk(None, working_dir=POLDER, id_list=ID_LIST)

    link = lnk.parse(data)

    assert link is not None
    assert link.target is None, "the ID list is never resolved"
    assert link.working_dir == POLDER


def test_a_link_info_that_names_neither_form_has_no_target() -> None:
    data = bytearray(build_lnk(CMD, unicode=False))
    flags_at = lnk.HEADER_SIZE + 8  # LinkInfoFlags
    data[flags_at : flags_at + 4] = struct.pack("<I", 0)

    link = lnk.parse(bytes(data))

    assert link is not None
    assert link.target is None
    assert link.network_target is None


@pytest.mark.parametrize("unicode", [True, False], ids=["unicode", "ansi"])
@pytest.mark.parametrize(
    ("device", "expected"),
    [
        pytest.param("Z:", "Z:\\" + NETWORK_SUFFIX, id="mapped-drive"),
        pytest.param(None, SHARE + "\\" + NETWORK_SUFFIX, id="unc-share"),
    ],
)
def test_a_target_on_a_share_is_read_only_as_its_network_form(
    unicode: bool, device: str | None, expected: str
) -> None:
    info = network_link_info(SHARE, NETWORK_SUFFIX, device=device, unicode=unicode)
    data = build_lnk(None, link_info=info, working_dir="Z:", unicode=unicode, id_list=ID_LIST)

    link = lnk.parse(data)

    assert link is not None
    assert link.target is None, "no local path: nothing may be looked at"
    if unicode:
        assert link.network_target == expected
    else:  # the ANSI fields of a shortcut that has no Unicode ones
        assert link.network_target == expected.replace("ö", "?")
    assert link.working_dir == "Z:"


def test_the_network_form_without_a_suffix_is_the_share_itself() -> None:
    data = build_lnk(None, link_info=network_link_info(SHARE + "\\", ""))

    link = lnk.parse(data)

    assert link is not None
    assert link.network_target == SHARE + "\\"


def test_a_link_info_with_both_forms_reads_both() -> None:
    info = network_link_info(SHARE, "Polder.cmd", device="Z:", local=POLDER + "\\")
    data = build_lnk(None, link_info=info)

    link = lnk.parse(data)

    assert link is not None
    assert link.target == CMD
    assert link.network_target == r"Z:\Polder.cmd"  # hygiene: allow


def test_force_no_link_info_ignores_the_link_info() -> None:
    data = build_lnk(CMD, extra_flags=lnk.FORCE_NO_LINK_INFO)

    link = lnk.parse(data)

    assert link is not None
    assert link.target is None


# ---------------------------------------------------------------------------
# Anything else reads as None, never as an error
# ---------------------------------------------------------------------------


def _valid() -> bytes:
    return build_lnk(
        CMD,
        working_dir=POLDER,
        icon_location=ICO,
        description="Start Polder",
        id_list=ID_LIST,
    )


def test_every_truncation_reads_as_none() -> None:
    data = _valid()
    # The last four bytes are the ExtraData terminator, which the reader does not need.
    for size in range(len(data) - 4):
        assert lnk.parse(data[:size]) is None, f"cut at {size} bytes"


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda d: b"lnk", id="not-a-shortcut"),
        pytest.param(lambda d: b"", id="empty"),
        pytest.param(lambda d: struct.pack("<I", 0x4D) + d[4:], id="header-size"),
        pytest.param(lambda d: d[:4] + bytes(16) + d[20:], id="clsid"),
        pytest.param(
            lambda d: d[:76] + struct.pack("<H", 0xFFFF) + d[78:], id="id-list-past-the-end"
        ),
    ],
)
def test_a_damaged_header_reads_as_none(change: object) -> None:
    assert callable(change)
    assert lnk.parse(change(_valid())) is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param(0, 0xFFFF, id="link-info-size-past-the-end"),
        pytest.param(0, 4, id="link-info-size-too-small"),
        pytest.param(4, 0x10, id="link-info-header-too-small"),
        pytest.param(4, 0xFFFF, id="link-info-header-past-its-end"),
        pytest.param(0x10, 0xFFFF, id="ansi-base-path-offset-outside"),
        pytest.param(0x18, 0xFFFF, id="ansi-suffix-offset-outside"),
        pytest.param(0x1C, 0xFFFF, id="unicode-base-path-offset-outside"),
        pytest.param(0x20, 0xFFFF, id="unicode-suffix-offset-outside"),
    ],
)
def test_a_damaged_link_info_reads_as_none(field: int, value: int) -> None:
    # The ANSI fields count only without the Unicode ones.
    unicode = field >= 0x1C
    data = bytearray(build_lnk(CMD, unicode=unicode, id_list=ID_LIST))
    at = lnk.HEADER_SIZE + len(ID_LIST) + field
    data[at : at + 4] = struct.pack("<I", value)

    assert lnk.parse(bytes(data)) is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param(0x10, 4, id="ansi-base-path-inside-the-header"),
        pytest.param(0x18, 0x10, id="ansi-suffix-inside-the-header"),
        pytest.param(0x1C, 8, id="unicode-base-path-inside-the-header"),
        pytest.param(0x20, 0x20, id="unicode-suffix-inside-the-header"),
    ],
)
def test_a_string_offset_into_the_link_info_header_reads_as_none(field: int, value: int) -> None:
    unicode = field >= 0x1C
    data = bytearray(build_lnk(CMD, unicode=unicode))
    at = lnk.HEADER_SIZE + field
    data[at : at + 4] = struct.pack("<I", value)

    assert lnk.parse(bytes(data)) is None


def _network(field: int | None, value: int, *, at_link: bool) -> bytes:
    """A shortcut to a mapped drive with ``value`` at ``field`` of its ``LinkInfo`` or, with
    ``at_link``, of its ``CommonNetworkRelativeLink``."""
    info = bytearray(network_link_info(SHARE, NETWORK_SUFFIX, device="Z:"))
    if field is not None:
        base = struct.unpack_from("<I", info, 0x14)[0] if at_link else 0
        info[base + field : base + field + 4] = struct.pack("<I", value)
    return build_lnk(None, link_info=bytes(info))


@pytest.mark.parametrize(
    ("field", "value", "at_link"),
    [
        pytest.param(0x14, 0, False, id="no-network-link"),
        pytest.param(0x14, 8, False, id="network-link-inside-the-header"),
        pytest.param(0x14, 0xFFFF, False, id="network-link-past-the-end"),
        pytest.param(0, 0x10, True, id="network-link-size-too-small"),
        pytest.param(0, 0xFFFF, True, id="network-link-size-past-the-end"),
        pytest.param(8, 0, True, id="no-net-name"),
        pytest.param(8, 0x16, True, id="net-name-inside-the-unicode-header"),
        pytest.param(8, 0xFFFF, True, id="net-name-outside"),
        pytest.param(0xC, 0xFFFF, True, id="device-name-outside"),
        pytest.param(0x14, 0x10, True, id="unicode-net-name-inside-the-header"),
        pytest.param(0x14, 0xFFFF, True, id="unicode-net-name-outside"),
        pytest.param(0x18, 0xFFFF, True, id="unicode-device-name-outside"),
    ],
)
def test_a_damaged_network_link_reads_as_none(field: int, value: int, at_link: bool) -> None:
    assert lnk.parse(_network(None, 0, at_link=False)) is not None, "the undamaged one reads"

    assert lnk.parse(_network(field, value, at_link=at_link)) is None


def test_an_unterminated_path_reads_as_none() -> None:
    data = bytearray(build_lnk(CMD, unicode=False))
    info = lnk.HEADER_SIZE
    base = info + struct.unpack_from("<I", data, info + 0x10)[0]
    # The LinkInfo now ends just before the NUL of its LocalBasePath.
    data[info : info + 4] = struct.pack("<I", data.index(b"\x00", base) - info)

    assert lnk.parse(bytes(data)) is None


def test_a_string_past_the_end_reads_as_none() -> None:
    data = build_lnk(None, working_dir="C:")
    assert lnk.parse(data) is not None
    damaged = data[: lnk.HEADER_SIZE] + struct.pack("<H", 0x7FFF) + data[lnk.HEADER_SIZE + 2 :]

    assert lnk.parse(damaged) is None


@pytest.mark.parametrize("network", [False, True], ids=["local", "network"])
def test_random_damage_never_raises(network: bool) -> None:
    data = _network(None, 0, at_link=False) if network else _valid()
    rng = random.Random(453)
    for _ in range(3000):
        damaged = bytearray(data)
        for _ in range(rng.randint(1, 8)):
            damaged[rng.randrange(len(damaged))] = rng.randrange(256)
        result = lnk.parse(bytes(damaged))
        assert result is None or isinstance(result, lnk.ShellLink)


def test_a_file_larger_than_the_cap_is_not_read(tmp_path: Path) -> None:
    data = _valid()
    padded = data + bytes(lnk.MAX_BYTES - len(data) + 1)
    assert lnk.parse(padded) is None
    path = tmp_path / "big.lnk"
    path.write_bytes(padded)

    assert lnk.read(path) is None


def test_read_takes_a_file_and_never_raises(tmp_path: Path) -> None:
    path = tmp_path / "Polder.lnk"
    path.write_bytes(_valid())

    link = lnk.read(path)

    assert link is not None
    assert link.target == CMD
    assert lnk.read(tmp_path / "missing.lnk") is None
    assert lnk.read(tmp_path) is None, "a folder is not a shortcut"
