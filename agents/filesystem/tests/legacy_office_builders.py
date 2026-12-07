"""Builders for tiny synthetic legacy Office files (pure Python, nothing checked in).

``build_cfb`` writes an OLE2 compound file (version 3, 512-byte sectors, mini stream
for streams under 4096 bytes), ``build_doc`` a Word 97 document and ``build_xls`` a
BIFF8 workbook on top of it. They write only what the readers need, from the public
file format specifications; no word processor, no spreadsheet library and no binary
fixture is involved. The ``*_streams`` / ``*_bytes`` variants hand back the raw parts
so a test can corrupt exactly one field.
"""

import datetime as dt
import struct
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

CFB_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
ENDOFCHAIN = 0xFFFFFFFE
FREESECT = 0xFFFFFFFF
FATSECT = 0xFFFFFFFD
NOSTREAM = 0xFFFFFFFF
SECTOR = 512
MINI_SECTOR = 64
MINI_CUTOFF = 4096

# Word 97 file information block offsets (see legacy_office.py for the walk).
FIB_SIZE = 0x400
OFF_FLAGS = 0x0A
OFF_CCP_TEXT = 0x4C
OFF_FC_CLX = 0x1A2
OFF_FC_BTE_CHPX = 0xFA  # fcPlcfBteChpx, lcbPlcfBteChpx: the character formatting pages
SPRM_DELETED = struct.pack("<HB", 0x0800, 1)  # sprmCFRMarkDel on: a tracked deletion


def _ceil(n: int, size: int) -> int:
    return -(-n // size)


@dataclass
class CfbLayout:
    """Where the parts of a built compound file sit, for targeted corruption."""

    fat_offset: int = 0  # file offset of the first FAT sector
    fat_entries: int = 0
    dir_offset: int = 0  # file offset of the first directory sector
    entry_offset: dict[str, int] = field(default_factory=dict)  # stream name -> entry offset
    first_sector: dict[str, int] = field(default_factory=dict)  # stream name -> first sector
    sectors: dict[str, list[int]] = field(default_factory=dict)  # stream name -> its sectors


def sector_offset(sector: int) -> int:
    return SECTOR * (sector + 1)


def _entry(name: str, kind: int, left: int, right: int, child: int, start: int, size: int) -> bytes:
    raw = (name + "\0").encode("utf-16-le") if name else b""
    return struct.pack(
        "<64sHBBIII16sIQQIQ",
        raw.ljust(64, b"\0"),
        len(raw),
        kind,
        1,
        left,
        right,
        child,
        b"\0" * 16,
        0,
        0,
        0,
        start,
        size,
    )


def cfb_layout(streams: Mapping[str, bytes], *, filler_entries: int = 0) -> tuple[bytes, CfbLayout]:
    """A compound file holding ``streams`` (a flat directory), plus where its parts are.

    ``filler_entries`` adds that many one-byte streams that point at distinct (made-up)
    mini sectors, enough for olefile to load and cross-check them. The directory is then
    a balanced tree: olefile builds the tree recursively, a flat chain of thousands of
    entries would exceed Python's recursion limit.
    """
    layout = CfbLayout()
    fat: list[int] = []
    body = bytearray()

    def alloc(data: bytes) -> tuple[int, list[int]]:
        count = _ceil(len(data), SECTOR)
        if count == 0:
            return ENDOFCHAIN, []
        first = len(fat)
        ids = list(range(first, first + count))
        fat.extend([*ids[1:], ENDOFCHAIN])
        body.extend(data.ljust(count * SECTOR, b"\0"))
        return first, ids

    mini_data = bytearray()
    mini_fat: list[int] = []
    mini_start: dict[str, int] = {}
    for name, data in streams.items():
        if len(data) >= MINI_CUTOFF:
            continue
        count = _ceil(len(data), MINI_SECTOR)
        first = len(mini_fat)
        mini_start[name] = first if count else ENDOFCHAIN
        mini_fat.extend(range(first + 1, first + count))
        mini_fat.extend([ENDOFCHAIN] if count else [])
        mini_data.extend(data.ljust(count * MINI_SECTOR, b"\0"))

    start: dict[str, int] = {}
    for name, data in streams.items():
        if len(data) >= MINI_CUTOFF:
            start[name], layout.sectors[name] = alloc(data)
        else:
            start[name] = mini_start[name]
    root_start, _ = alloc(bytes(mini_data))
    mini_fat.extend([FREESECT] * (-len(mini_fat) % (SECTOR // 4)))
    minifat_start, minifat_ids = alloc(struct.pack(f"<{len(mini_fat)}I", *mini_fat))

    fillers = [f"f{i:07d}" for i in range(filler_entries)]
    order = sorted([*streams, *fillers], key=lambda n: (len(n), n.upper()))
    if fillers:
        left = [NOSTREAM] * (len(order) + 1)
        right_of = [NOSTREAM] * (len(order) + 1)

        def balance(low: int, high: int) -> int:  # entry numbers are 1-based
            if low > high:
                return NOSTREAM
            mid = (low + high) // 2
            left[mid] = balance(low, mid - 1)
            right_of[mid] = balance(mid + 1, high)
            return mid

        child = balance(1, len(order))
    else:
        left = [NOSTREAM] * (len(order) + 1)
        right_of = [i + 2 if i + 1 < len(order) else NOSTREAM for i in range(-1, len(order))]
        child = 1 if order else NOSTREAM
    entries = [_entry("Root Entry", 5, NOSTREAM, NOSTREAM, child, root_start, len(mini_data))]
    for i, name in enumerate(order):
        if name in streams:
            first, size = start[name], len(streams[name])
        else:  # a filler: one byte, in a mini sector of its own
            first, size = i + 1000, 1
        entries.append(_entry(name, 2, left[i + 1], right_of[i + 1], NOSTREAM, first, size))
    while len(entries) % 4:
        entries.append(_entry("", 0, NOSTREAM, NOSTREAM, NOSTREAM, 0, 0))
    dir_start, dir_ids = alloc(b"".join(entries))

    n_fat = 1
    while n_fat * (SECTOR // 4) < len(fat) + n_fat:
        n_fat += 1
    if n_fat > 109:
        raise ValueError("the builder writes at most 109 FAT sectors")
    fat_start = len(fat)
    fat.extend([FATSECT] * n_fat)
    fat.extend([FREESECT] * (-len(fat) % (SECTOR // 4)))
    body.extend(struct.pack(f"<{len(fat)}I", *fat))

    header = bytearray(SECTOR)
    header[0:8] = CFB_MAGIC
    struct.pack_into("<HHHHH", header, 24, 0x003E, 3, 0xFFFE, 9, 6)
    struct.pack_into("<IIIII", header, 40, 0, n_fat, dir_start, 0, MINI_CUTOFF)
    struct.pack_into("<IIII", header, 60, minifat_start, len(minifat_ids), ENDOFCHAIN, 0)
    difat = [fat_start + i for i in range(n_fat)] + [FREESECT] * (109 - n_fat)
    struct.pack_into("<109I", header, 76, *difat)

    layout.fat_offset = sector_offset(fat_start)
    layout.fat_entries = len(fat)
    layout.dir_offset = sector_offset(dir_ids[0])
    for i, name in enumerate(order):
        layout.entry_offset[name] = layout.dir_offset + 128 * (i + 1)
        if name in start:
            layout.first_sector[name] = start[name]
    return bytes(header) + bytes(body), layout


def cfb_bytes(streams: Mapping[str, bytes], *, filler_entries: int = 0) -> bytes:
    return cfb_layout(streams, filler_entries=filler_entries)[0]


def build_cfb(path: Path, streams: Mapping[str, bytes], *, filler_entries: int = 0) -> Path:
    """Write a compound file holding ``streams`` to ``path`` and return the path."""
    path.write_bytes(cfb_bytes(streams, filler_entries=filler_entries))
    return path


# --- Word 97 ------------------------------------------------------------------


def _story_piece(text: str, compressed: bool | None) -> tuple[str, bool]:
    if compressed is None:
        try:
            text.encode("cp1252")
            compressed = True
        except UnicodeEncodeError:
            compressed = False
    return text, compressed


def _fkp_page(runs: Sequence[tuple[int, int, bytes]]) -> bytes:
    """One CHPX FKP (512 bytes) for ``runs`` of (first fc, end fc, grpprl)."""
    page = bytearray(SECTOR)
    struct.pack_into(f"<{len(runs) + 1}I", page, 0, *[r[0] for r in runs], runs[-1][1])
    rgb = 4 * (len(runs) + 1)
    top = SECTOR - 1
    placed: dict[bytes, int] = {}
    for j, (_, _, props) in enumerate(runs):
        if not props:
            continue
        if props not in placed:
            top = (top - 1 - len(props)) & ~1
            assert top >= rgb + len(runs), "too many runs for one page"
            page[top : top + 1 + len(props)] = bytes([len(props)]) + props
            placed[props] = top
        page[rgb + j] = placed[props] // 2
    page[SECTOR - 1] = len(runs)
    return bytes(page)


def doc_streams(
    story: str | Sequence[tuple[str, bool]] = "",
    *,
    footer: str = "",
    nfib: int = 0x00C1,
    flags: int = 0x0200,
    ccp_text: int | None = None,
    prcs: Sequence[bytes] = (),
    clx_offset: int = 0,
    formatting: Sequence[tuple[int, int, bytes]] = (),
    page_runs: int = 100,
) -> dict[str, bytes]:
    """The WordDocument and table streams of a Word 97 document.

    ``story`` is either one string (cp1252-compressed when it fits, UTF-16 otherwise) or
    explicit ``(text, compressed)`` pieces. ``footer`` becomes one more piece after the
    main story (a footnote, say): it is in the piece table but outside ``ccpText``.
    ``flags`` is FibBase's flag word; bit 0x0200 picks ``1Table``. ``formatting`` lists
    (first character, end character, grpprl) character properties over the text, e.g.
    ``(0, 5, SPRM_DELETED)``; they are written as CHPX pages of ``page_runs`` runs each,
    at the end of the WordDocument stream (the last pages, one per 512 bytes).
    """
    pieces = [_story_piece(story, None)] if isinstance(story, str) else list(story)
    main_chars = sum(len(t) for t, _ in pieces)
    if footer:
        pieces.append(_story_piece(footer, True))

    text_bytes = bytearray()
    cps = [0]
    pcds = bytearray()
    spans: list[tuple[int, int, int, int]] = []  # first cp, last cp, file offset, bytes per char
    for text, compressed in pieces:
        offset = FIB_SIZE + len(text_bytes)
        spans.append((cps[-1], cps[-1] + len(text), offset, 1 if compressed else 2))
        if compressed:
            text_bytes.extend(text.encode("cp1252"))
            fc = (offset * 2) | 0x40000000
        else:
            text_bytes.extend(text.encode("utf-16-le"))
            fc = offset
        cps.append(cps[-1] + len(text))
        pcds.extend(struct.pack("<HIH", 0, fc, 0))
    plc = struct.pack(f"<{len(cps)}I", *cps) + bytes(pcds)
    clx = b"".join(b"\x01" + struct.pack("<H", len(p)) + p for p in prcs)
    clx += b"\x02" + struct.pack("<I", len(plc)) + plc

    def fc_of(cp: int) -> int:
        first, _, offset, width = next(sp for sp in spans if sp[0] <= cp <= sp[1])
        return offset + (cp - first) * width

    word_tail = b""
    plc_bte = b""
    if formatting:
        runs: list[tuple[int, int, bytes]] = []
        at = FIB_SIZE
        for first, last, props in sorted(formatting):
            if fc_of(first) > at:
                runs.append((at, fc_of(first), b""))
            runs.append((fc_of(first), fc_of(last), props))
            at = fc_of(last)
        if at < FIB_SIZE + len(text_bytes):
            runs.append((at, FIB_SIZE + len(text_bytes), b""))
        groups = [runs[i : i + page_runs] for i in range(0, len(runs), page_runs)]
        word_tail = b"\0" * (-len(text_bytes) % SECTOR) + b"".join(_fkp_page(g) for g in groups)
        first_page = (FIB_SIZE + len(text_bytes) + SECTOR - 1) // SECTOR
        plc_bte = struct.pack(
            f"<{len(groups) + 1}I{len(groups)}I",
            *[g[0][0] for g in groups],
            groups[-1][-1][1],
            *range(first_page, first_page + len(groups)),
        )

    fib = bytearray(FIB_SIZE)
    struct.pack_into("<HH", fib, 0, 0xA5EC, nfib)
    struct.pack_into("<H", fib, OFF_FLAGS, flags)
    struct.pack_into("<H", fib, 0x20, 14)
    struct.pack_into("<H", fib, 0x3E, 22)
    struct.pack_into("<I", fib, OFF_CCP_TEXT, main_chars if ccp_text is None else ccp_text)
    struct.pack_into("<H", fib, 0x98, 0x5D)
    struct.pack_into("<II", fib, OFF_FC_CLX, clx_offset, len(clx))
    struct.pack_into("<II", fib, OFF_FC_BTE_CHPX, clx_offset + len(clx), len(plc_bte))
    table_name = "1Table" if flags & 0x0200 else "0Table"
    return {
        "WordDocument": bytes(fib) + bytes(text_bytes) + word_tail,
        table_name: b"\0" * clx_offset + clx + plc_bte,
    }


def build_doc(path: Path, story: str | Sequence[tuple[str, bool]] = "", **kwargs: object) -> Path:
    """Write a Word 97 document whose main story is ``story`` (see :func:`doc_streams`)."""
    return build_cfb(path, doc_streams(story, **kwargs))  # type: ignore[arg-type]


# --- Excel (BIFF8) ------------------------------------------------------------


@dataclass(frozen=True)
class XlsError:
    """An error cell; ``code`` is the BIFF error code (7 is #DIV/0!)."""

    code: int


def _rec(record: int, payload: bytes = b"") -> bytes:
    return struct.pack("<HH", record, len(payload)) + payload


def biff_record(record: int, payload: bytes = b"") -> bytes:
    """One BIFF record: opcode, length, payload (for ``xls_stream(sheet_extras=...)``)."""
    return _rec(record, payload)


def _xl_string(text: str, length_bytes: int) -> bytes:
    try:
        chars, flag = text.encode("latin-1"), 0
    except UnicodeEncodeError:
        chars, flag = text.encode("utf-16-le"), 1
    return struct.pack("<H" if length_bytes == 2 else "<B", len(text)) + bytes([flag]) + chars


def _serial(value: dt.date | dt.time, datemode: int) -> float:
    if isinstance(value, dt.time):
        return (value.hour * 3600 + value.minute * 60 + value.second) / 86400
    if not isinstance(value, dt.datetime):
        value = dt.datetime(value.year, value.month, value.day)
    epoch = dt.datetime(1904, 1, 1) if datemode else dt.datetime(1899, 12, 30)
    delta = value - epoch
    return delta.days + delta.seconds / 86400


# XF index per cell kind: 15 General, 16 date (14), 17 date+time (22), 18 time (18).
_XF_FORMATS = [0] * 15 + [0, 14, 22, 18]


def xls_stream(
    sheets: Mapping[str, Sequence[Sequence[object]]],
    *,
    datemode: int = 0,
    encrypted: bool = False,
    bof_version: int = 0x0600,
    sheet_extras: Mapping[str, bytes] | None = None,
    globals_extras: bytes = b"",
    sst: bytes | None = None,
    sheet_bof: int = 0x0809,
    visibility: Mapping[str, int] | None = None,
) -> bytes:
    """The ``Workbook`` stream of a BIFF8 workbook.

    Cells: ``str`` text, ``int``/``float`` numbers, ``bool``, :class:`XlsError`, ``date``
    / ``datetime`` / ``time`` (a number cell with a date format), ``None`` (no cell).
    ``encrypted`` adds a FILEPASS record; ``bof_version`` is the version in the BOF.
    ``sheet_extras`` maps a sheet name to raw records written after its cells;
    ``globals_extras`` are raw records written into the globals before the sheet records;
    ``sst`` replaces the generated shared string table (raw SST and CONTINUE records);
    ``sheet_bof`` is the opcode of every worksheet's BOF record; ``visibility`` maps a sheet
    name to the visibility byte of its BOUNDSHEET record (1 hidden, 2 very hidden).
    """
    strings: list[str] = []
    for rows in sheets.values():
        for row in rows:
            for cell in row:
                if isinstance(cell, str) and cell not in strings:
                    strings.append(cell)
    total = sum(1 for rows in sheets.values() for row in rows for c in row if isinstance(c, str))

    def bof(kind: int, opcode: int = 0x0809) -> bytes:
        return _rec(opcode, struct.pack("<HHHHII", bof_version, kind, 0x0DBB, 0x07CC, 0, 6))

    table = b"".join(_xl_string(s, 2) for s in strings)
    head = bof(0x0005) + (_rec(0x002F, b"\x01\x00\x01\x00\x01\x00") if encrypted else b"")
    head += _rec(0x0042, struct.pack("<H", 1200)) + _rec(0x0022, struct.pack("<H", datemode))
    for i, fmt in enumerate(_XF_FORMATS):
        style = 0x0004 if i < 15 else 0
        head += _rec(0x00E0, struct.pack("<HHHBBBBIiH", 0, fmt, style, 0, 0, 0, 0, 0, 0, 0))
    head += _rec(0x00FC, struct.pack("<II", total, len(strings)) + table) if sst is None else sst
    head += globals_extras

    sheet_streams: list[bytes] = []
    for title, rows in sheets.items():
        width = max((len(r) for r in rows), default=0)
        body = bytearray(
            bof(0x0010, sheet_bof) + _rec(0x0200, struct.pack("<IIHHH", 0, len(rows), 0, width, 0))
        )
        for r, row in enumerate(rows):
            for c, cell in enumerate(row):
                if cell is None:
                    continue
                if isinstance(cell, bool):
                    body += _rec(0x0205, struct.pack("<HHHBB", r, c, 15, int(cell), 0))
                elif isinstance(cell, XlsError):
                    body += _rec(0x0205, struct.pack("<HHHBB", r, c, 15, cell.code, 1))
                elif isinstance(cell, str):
                    index = strings.index(cell)
                    body += _rec(0x00FD, struct.pack("<HHHI", r, c, 15, index))
                elif isinstance(cell, int | float):
                    body += _rec(0x0203, struct.pack("<HHHd", r, c, 15, float(cell)))
                elif isinstance(cell, dt.datetime):
                    serial = _serial(cell, datemode)
                    body += _rec(0x0203, struct.pack("<HHHd", r, c, 17, serial))
                elif isinstance(cell, dt.date):
                    body += _rec(0x0203, struct.pack("<HHHd", r, c, 16, _serial(cell, datemode)))
                elif isinstance(cell, dt.time):
                    body += _rec(0x0203, struct.pack("<HHHd", r, c, 18, _serial(cell, datemode)))
                else:
                    raise TypeError(f"unsupported cell {cell!r}")
        extra = (sheet_extras or {}).get(title, b"")
        sheet_streams.append(bytes(body) + extra + _rec(0x000A))

    names = list(sheets)
    bound = [_rec(0x0085, struct.pack("<IBB", 0, 0, 0) + _xl_string(n, 1)) for n in names]
    globals_len = len(head) + sum(len(b) for b in bound) + 4  # the closing EOF record
    offset = globals_len
    out = bytearray(head)
    for name, sheet in zip(names, sheet_streams, strict=True):
        hidden = (visibility or {}).get(name, 0)
        out += _rec(0x0085, struct.pack("<IBB", offset, hidden, 0) + _xl_string(name, 1))
        offset += len(sheet)
    out += _rec(0x000A)
    for sheet in sheet_streams:
        out += sheet
    return bytes(out)


def build_xls(
    path: Path,
    sheets: Mapping[str, Sequence[Sequence[object]]],
    *,
    stream_name: str = "Workbook",
    **kwargs: object,
) -> Path:
    """Write a BIFF8 workbook to ``path`` (see :func:`xls_stream` for the cell types)."""
    return build_cfb(path, {stream_name: xls_stream(sheets, **kwargs)})  # type: ignore[arg-type]


def biff5_stream(
    sheets: Mapping[str, Sequence[Sequence[object]]],
    *,
    globals_extras: bytes = b"",
    sheet_extras: Mapping[str, bytes] | None = None,
    codepage: int | None = 1252,
    encoding: str = "cp1252",
) -> bytes:
    """The ``Book`` stream of a BIFF5 (Excel 5.0/95) workbook.

    Cells: ``str`` (a LABEL record: BIFF5 has no shared strings), ``int``/``float``,
    ``bool``, ``date``/``datetime`` (a number with a date format, as in BIFF8), ``None``.
    ``globals_extras`` and ``sheet_extras`` as for :func:`xls_stream`. Text and sheet names
    are byte strings in ``encoding``; ``codepage`` is the value of the CODEPAGE record
    (None writes no CODEPAGE record).
    """

    def bof(kind: int) -> bytes:
        return _rec(0x0809, struct.pack("<HHHH", 0x0500, kind, 0x0DBB, 0x07CC))

    head = bof(0x0005)
    if codepage is not None:
        head += _rec(0x0042, struct.pack("<H", codepage))
    head += _rec(0x0022, b"\0\0")
    for i, fmt in enumerate(_XF_FORMATS):
        style = 0x0004 if i < 15 else 0
        head += _rec(0x00E0, struct.pack("<HHHBBIi", 0, fmt, style, 0, 0, 0, 0))
    head += globals_extras

    sheet_streams: list[bytes] = []
    for title, rows in sheets.items():
        body = bytearray(bof(0x0010))
        for r, row in enumerate(rows):
            for c, cell in enumerate(row):
                if cell is None:
                    continue
                if isinstance(cell, bool):
                    body += _rec(0x0205, struct.pack("<HHHBB", r, c, 15, int(cell), 0))
                elif isinstance(cell, str):
                    raw = cell.encode(encoding)
                    body += _rec(0x0204, struct.pack("<HHHH", r, c, 15, len(raw)) + raw)
                elif isinstance(cell, int | float):
                    body += _rec(0x0203, struct.pack("<HHHd", r, c, 15, float(cell)))
                elif isinstance(cell, dt.datetime):
                    body += _rec(0x0203, struct.pack("<HHHd", r, c, 17, _serial(cell, 0)))
                elif isinstance(cell, dt.date):
                    body += _rec(0x0203, struct.pack("<HHHd", r, c, 16, _serial(cell, 0)))
                else:
                    raise TypeError(f"unsupported cell {cell!r}")
        extra = (sheet_extras or {}).get(title, b"")
        sheet_streams.append(bytes(body) + extra + _rec(0x000A))

    names = [n.encode(encoding) for n in sheets]
    offset = len(head) + sum(4 + 7 + len(n) for n in names) + 4  # the closing EOF record
    out = bytearray(head)
    for name, sheet in zip(names, sheet_streams, strict=True):
        out += _rec(0x0085, struct.pack("<IBBB", offset, 0, 0, len(name)) + name)
        offset += len(sheet)
    out += _rec(0x000A)
    for sheet in sheet_streams:
        out += sheet
    return bytes(out)
