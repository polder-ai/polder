"""Built-in readers for legacy Word 97+ (.doc) and Excel (.xls) files.

Both formats are OLE2 compound files (CFB). The readers need no LibreOffice, no
network and no runtime download: ``olefile`` opens the container, a small Word
piece-table walk recovers the text of a .doc, and a small BIFF5/BIFF8 record walk
recovers the cells of an .xls (text, numbers, dates, booleans, error values and the
cached results of formulas). What they do NOT recover: images (nothing is harvested
natively), Word 6.0/95 and older, Excel 4.0 and older, and encrypted files. Those
raise :class:`LegacyUnsupported` with a reason, so the caller can report them instead
of retrying on every run.

The input is hostile by default: a share holds files from anyone. Rules this module
keeps:

- Every size, count and offset read from the file is checked against what the file
  and the module limits allow BEFORE it is used to allocate, slice or loop.
- olefile runs with ``DEFECT_INCORRECT``: structures that break the CFB specification
  (a stream larger than its FAT, a chain index outside the FAT, a stream referenced
  twice) raise instead of being skipped. The CFB header counts olefile loops over (FAT,
  DIFAT, MiniFAT sectors) are checked first, because olefile iterates them as declared.
- Anything malformed ends as :class:`LegacyCorrupt`; no ``IndexError``,
  ``struct.error`` or ``MemoryError`` leaves this module.
- Loops over file-controlled counts check a wall-clock deadline (``DEADLINE_S``).
- What olefile would do before any of those checks is checked first, on the raw bytes,
  following the same structures it follows: the directory size of the container
  (``CFB_MAX_DIR_ENTRIES``, through the FAT as olefile builds it). What cannot be followed
  is refused rather than left to the library: the check fails closed. Nothing in olefile
  is patched.
- The workbook reader reads every record once, and only the records that cell text needs;
  every other record type is stepped over by its length. Memory stays linear in the size
  of the workbook stream: a cell is kept as 11 bytes (row, column, and where its value
  sits in the stream) and its text is made only when it is written out; a string shared
  by many cells is held once and cut to the characters still allowed before it is
  decoded (``XLS_MAX_CHARS``).

Messages name structure only, never document content: they reach logs and, later,
summary lines.

The .doc text is the main story only, characters ``[0, ccpText)``: footnotes, headers,
comments and text boxes are not read. Text that Word tracks as deleted (sprmCFRMarkDel in
the character formatting) is left out, as the .docx reader leaves it out; hidden text is
kept, as there. Styles are not read, so a style that deletes text is not seen.
"""

import datetime as dt
import logging
import os
import re
import struct
import time
from array import array
from bisect import bisect_right
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import BinaryIO

import olefile

logger = logging.getLogger("filesystem.legacy_office")

# olefile logs every defect it meets (ERROR before it raises, WARNING otherwise). It is
# silent by default; pin that, so a hostile file cannot fill the log with structure
# messages that the ParseError already carries once.
logging.getLogger("olefile").setLevel(logging.CRITICAL + 1)

# --- Limits (module constants; tests lower them) ------------------------------

#: Pieces in the Word piece table. Real documents have a few hundred at most.
DOC_MAX_PIECES = 100_000
#: Size of the Clx structure (properties plus piece table) in MB.
DOC_MAX_CLX_MB = 16
#: Characters read from the main story; a longer story is cut here.
DOC_MAX_CHARS = 10_000_000
#: Pages (512 bytes each) of character formatting. Real documents need a few thousand per
#: ten million characters; this allows 25 MB of them.
DOC_MAX_CHPX_PAGES = 50_000
#: Nesting depth of Word fields (a field inside the instruction or result of a field).
FIELD_DEPTH = 32
#: Wall-clock seconds one file may take inside this module's own loops.
DEADLINE_S = 60.0
#: Directory entries (128 bytes each, free ones included) of a compound file. olefile
#: compares every stream with all earlier ones while it opens the file (quadratic, and
#: before any deadline here): 40,000 entries take about 4 s, 8,192 about 0.15 s. A Word
#: document with several hundred embedded objects holds a few thousand; more is hostile.
CFB_MAX_DIR_ENTRIES = 8192
#: Cells kept from one worksheet (only the rows up to ``max_rows_per_sheet``; a cell
#: written twice counts twice). A cell takes 11 bytes while its sheet is read, so this
#: bounds a sheet at about 55 MB whatever the size limit of the file; 5 million is above
#: any sheet that was typed or exported for reading.
XLS_MAX_SHEET_CELLS = 5_000_000
#: A sheet keeps its empty cells, so a value stays in its column, when at least this share of
#: the cells in the rows and columns it uses is filled. In a sheet with a few cells far apart
#: they would only be separators. Also for .xlsx (``parser_registry``).
MIN_GRID_FILL = 0.2
#: Sheets (BOUNDSHEET records, of any kind) in a workbook. Each costs a name and an offset
#: while the workbook is read, and a header in the text; real workbooks hold a few dozen,
#: and 4,096 keeps the sheet table under 1 MB.
XLS_MAX_SHEETS = 4096
#: Characters of cell text read from a workbook, all sheets together; the rest is cut,
#: as a Word story is cut at DOC_MAX_CHARS. Cells can share one string: 2,048 cells that
#: name one 65,535-character shared string turn 95 KB of file into 134 million characters.
#: Only cell text counts: the " | " separators, newlines and sheet headers come on top.
XLS_MAX_CHARS = 10_000_000
#: Characters of a number format (FORMAT record) that is checked for a date format. Excel
#: allows 255; a longer format is not a date format, and is not decoded.
XLS_MAX_FORMAT_CHARS = 255

_MB = 1024 * 1024

# --- Format constants ---------------------------------------------------------

_CFB_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_CFB_ENDOFCHAIN = 0xFFFFFFFE
_CFB_FREESECT = 0xFFFFFFFF

_W_IDENT = 0xA5EC  # FibBase.wIdent of every Word 97+ document
_NFIB_WORD97 = 0xC0  # FibBase.nFib below this is Word 6.0/95 or older
_F_ENCRYPTED = 0x0100
_F_WHICH_TABLE = 0x0200
_F_OBFUSCATED = 0x8000
_FIB_CSW = 14  # FibRgW97 holds 14 16-bit values
_FIB_CSLW = 22  # FibRgLw97 holds 22 32-bit values
_FIB_MIN_FCLCB = 0x5D  # FibRgFcLcb97 holds 93 (fc, lcb) pairs
_OFF_CSW = 0x20
_OFF_CSLW = 0x3E
_OFF_CCP_TEXT = 0x4C  # the 4th value of FibRgLw97
_OFF_CB_FCLCB = 0x98
_OFF_FC_BTE_CHPX = 0xFA  # pair 12 of FibRgFcLcb97: the character formatting pages
_OFF_FC_CLX = 0x1A2  # pair 33 of FibRgFcLcb97
_FIB_NEEDED = _OFF_FC_CLX + 8

_BIFF_BOF = 0x0809
_BIFF_OLD_BOFS = (0x0009, 0x0209, 0x0409)  # BIFF2, BIFF3, BIFF4
_BIFF_BOFS = (_BIFF_BOF, *_BIFF_OLD_BOFS)  # any of them opens a worksheet or a chart in it
_BIFF_EOF = 0x000A
_BIFF_FILEPASS = 0x002F
_BIFF_CODEPAGE = 0x0042  # how BIFF5 byte strings decode
_BIFF_DATEMODE = 0x0022  # the 1900 or the 1904 date system
_BIFF_BOUNDSHEET = 0x0085  # a sheet's offset, visibility, kind and name
_BIFF_CONTINUE = 0x003C
_BIFF_SST = 0x00FC  # the shared strings, with the CONTINUE records right behind it
_BIFF_XF = 0x00E0  # which number format a cell has: a date is a number with a date format
_BIFF_FORMAT = 0x041E  # a number format string
_BIFF_NUMBER = 0x0203
_BIFF_RK = 0x027E  # a number in 30 bits
_BIFF_MULRK = 0x00BD  # a run of RK numbers in one row
_BIFF_LABELSST = 0x00FD  # text from the shared strings
_BIFF_LABEL = 0x0204  # text in the record itself (BIFF5, and some BIFF8 writers)
_BIFF_RSTRING = 0x00D6  # the same, followed by rich-text runs (not read)
_BIFF_BOOLERR = 0x0205  # a boolean or an error value
_BIFF_STRING = 0x0207  # the text result of the FORMULA before it
_BIFF_FORMULAS = frozenset({0x0006, 0x0206, 0x0406})  # BIFF5-8, and the BIFF3/4 opcodes
# One SHRFMLA, ARRAY or TABLEOP record may sit between a FORMULA and its STRING record.
_FORMULA_INTERLUDE = frozenset({0x04BC, 0x0221, 0x0236, 0x0037, 0x0021, 0x0036})
_BIFF_GLOBALS = 0x0005  # the substream type in the workbook's first BOF
_BIFF_WORKSHEET = 0x0010  # the substream type in a worksheet's BOF
_BIFF5 = 0x0500
_BIFF8 = 0x0600
_BIFF_MAX_COL = 255  # sheets are 256 columns wide
# Shortest payload of each cell record: row, column, XF index, then the value.
_CELL_SIZES = {
    _BIFF_NUMBER: 14,
    _BIFF_RK: 10,
    _BIFF_LABELSST: 10,
    _BIFF_LABEL: 8,
    _BIFF_RSTRING: 8,
    _BIFF_BOOLERR: 8,
    **dict.fromkeys(_BIFF_FORMULAS, 16),
}

# Number formats Excel knows by index (no FORMAT record needed), and the ones of them that
# show a date or a time (ECMA-376 part 1, 18.8.30, and the CJK and Thai ranges).
_BUILTIN_FORMATS = frozenset({*range(0, 23), *range(27, 63), *range(67, 82)})
_BUILTIN_DATE_FORMATS = frozenset(
    {*range(14, 23), *range(27, 37), *range(45, 48), *range(50, 59), *range(71, 82)}
)
_FORMAT_SKIPPED = frozenset("$-+/(): ")  # signs and separators: neither date nor number
_FORMAT_NOT_DATES = frozenset({"0.00E+00", "##0.0E+0", "General", "GENERAL", "general", "@"})
_FORMAT_DATE_CHARS = "ymdhsYMDHS"  # year, month or minute, day, hour, second
_FORMAT_NUMBER_CHARS = "0#?"  # digit placeholders

# Code pages of BIFF5 byte strings ([MS-XLS] 2.4.52 CodePage) that Python decodes. Text in
# any other code page is read as Latin-1, which keeps every ASCII character.
_CODEPAGES = {
    367: "ascii",
    **{cp: f"cp{cp}" for cp in (437, 720, 737, 775, 850, 852, 855, 857, 858, 860, 861, 862)},
    **{cp: f"cp{cp}" for cp in (863, 864, 865, 866, 869, 874, 932, 949, 950)},
    936: "gbk",
    1200: "utf-16-le",
    **{cp: f"cp{cp}" for cp in range(1250, 1259)},
    1361: "johab",
    10000: "mac-roman",
    10006: "mac-greek",
    10007: "mac-cyrillic",
    10029: "mac-latin2",
    10079: "mac-iceland",
    10081: "mac-turkish",
    32768: "mac-roman",
    32769: "cp1252",
}
_NO_CODEPAGE = "latin-1"  # BIFF5 without a CODEPAGE record

_ERROR_TEXTS = {  # BIFF error codes as Excel writes them; any other code reads as #N/A
    0x00: "#NULL!",
    0x07: "#DIV/0!",
    0x0F: "#VALUE!",
    0x17: "#REF!",
    0x1D: "#NAME?",
    0x24: "#NUM!",
    0x2A: "#N/A",
}
_EPOCH_1900 = dt.datetime(1899, 12, 31)  # serial 1 is 1900-01-01
_EPOCH_1900_LEAP = dt.datetime(1899, 12, 30)  # from serial 60 on: Excel counts 1900-02-29
_EPOCH_1904 = dt.datetime(1904, 1, 1)
# Control characters and line separators in a sheet name, written as a space: the name
# goes into a "[sheet: ...]" line, which it must not end or forge.
_NAME_CONTROLS = dict.fromkeys([*range(0x20), *range(0x7F, 0xA0), 0x2028, 0x2029], " ")

# What a kept cell holds: the kind of its value in the low 3 bits, and above them the
# stream offset of that value.
_K_NUMBER = 0  # an XF index, then a double (NUMBER, and a FORMULA's number result)
_K_RK = 1  # an XF index, then an RK number (RK, and each number of a MULRK)
_K_SHARED = 2  # a shared string index
_K_LABEL = 3  # a LABEL or RSTRING record
_K_BOOL = 4  # a boolean byte
_K_ERROR = 5  # an error code byte
_K_STRING = 6  # the STRING record holding a FORMULA's text result
_K_EMPTY = 7  # a FORMULA whose result is an empty string, or of a type not known

# Control characters inside Word text (see the cleanup rules in _TextCleaner).
_DROP = dict.fromkeys([*range(0, 7), 0x08, *range(0x0E, 0x13), *range(0x16, 0x1E), 0x1F])
_TRANSLATE = {**_DROP, 0x1E: "-", 0xA0: " "}
_SPECIAL = re.compile("[\x07\x0b\x0c\x0d\x13\x14\x15]")


class LegacyUnsupported(Exception):
    """A readable file in a format this module does not read; ``reason`` says which.

    Reasons: ``encrypted``, ``word-6/95``, ``biff-too-old``, ``rtf``, ``html``.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class LegacyCorrupt(Exception):
    """The file is damaged, hostile or beyond a limit; the message names the structure."""


class _Deadline:
    """Wall-clock budget of one file; ``check`` raises LegacyCorrupt once it is spent."""

    def __init__(self) -> None:
        self._limit = DEADLINE_S
        self._end = time.monotonic() + self._limit

    def check(self) -> None:
        if time.monotonic() > self._end:
            raise LegacyCorrupt(f"parsing exceeded the {self._limit:g} s time limit")


# --- Compound file access -----------------------------------------------------


def _u16(data: bytes, offset: int) -> int:
    return int(struct.unpack_from("<H", data, offset)[0])


def _u32(data: bytes, offset: int) -> int:
    return int(struct.unpack_from("<I", data, offset)[0])


def _check_cfb_header(header: bytes, size: int) -> None:
    """Refuse a header whose counts would make olefile loop or allocate beyond the file.

    olefile iterates the DIFAT, FAT and MiniFAT sector counts as the header declares them;
    a legitimate file cannot declare more sectors than it holds.
    """
    if len(header) < 512 or header[:8] != _CFB_MAGIC:
        raise LegacyCorrupt("not a compound file")
    shift = struct.unpack_from("<H", header, 30)[0]
    if shift not in (9, 12):
        raise LegacyCorrupt("invalid sector size in the compound file header")
    sector = 1 << shift
    sectors = (size + sector - 1) // sector
    per_fat = sector // 4
    num_dir = _u32(header, 40)
    num_fat = _u32(header, 44)
    num_minifat = _u32(header, 64)
    num_difat = _u32(header, 72)
    if (
        num_fat > sectors // per_fat + 2
        or num_difat > num_fat
        or num_minifat > sectors
        or num_dir > sectors
    ):
        raise LegacyCorrupt("compound file header counts more sectors than the file holds")


def _check_cfb_directory(fp: BinaryIO, header: bytes, size: int) -> None:
    """Refuse a directory of more than ``CFB_MAX_DIR_ENTRIES`` entries, without olefile.

    The FAT is located the way olefile's ``loadfat`` locates it, not the way the header
    says: the header's 109 slots up to the first free or end-of-chain value (olefile
    ignores the header's FAT sector count there), then, when the header declares DIFAT
    sectors, that many DIFAT sectors of 127 slots each (1023 with 4096-byte sectors), each
    read up to its first free or end-of-chain value. The directory sector chain is then
    walked through that FAT for at most as many sectors as the cap allows, so a chain that
    loops or runs on is cut off at that count. The check fails closed: whatever olefile
    would refuse on the way (a FAT or DIFAT sector outside the file, a DIFAT count that
    does not match the FAT count, a chain that leaves the FAT) is refused here, so no
    detour around the walk reaches olefile. The header counts are bounded by
    ``_check_cfb_header``, which runs first.
    """
    sector = 1 << _u16(header, 30)
    per_fat = sector // 4
    per_difat = per_fat - 1  # the last slot of a DIFAT sector links to the next one
    in_file = (size + sector - 1) // sector - 1  # olefile's sector count of the file

    def read_at(sector_number: int, offset: int, count: int) -> bytes:
        fp.seek((sector_number + 1) * sector + offset)
        raw = fp.read(count)
        if len(raw) < count:
            raise LegacyCorrupt("a compound file sector lies outside the file")
        return raw

    fat_sectors: list[int] = []

    def add_fat_sectors(values: Iterable[int]) -> None:
        for value in values:
            if value in (_CFB_ENDOFCHAIN, _CFB_FREESECT):
                return
            if (value + 2) * sector > size:  # olefile reads every FAT sector in full
                raise LegacyCorrupt("a compound file FAT sector lies outside the file")
            fat_sectors.append(value)

    add_fat_sectors(struct.unpack_from("<109I", header, 76))
    num_fat = _u32(header, 44)
    num_difat = _u32(header, 72)
    if num_difat:
        if num_fat <= 109 or num_difat != -(-(num_fat - 109) // per_difat):
            raise LegacyCorrupt("compound file DIFAT count does not match its FAT count")
        difat = _u32(header, 68)
        if difat >= in_file:
            raise LegacyCorrupt("compound file DIFAT starts outside the file")
        for _ in range(num_difat):  # bounded by the file size through _check_cfb_header
            values = struct.unpack(f"<{per_fat}I", read_at(difat, 0, sector))
            add_fat_sectors(values[:per_difat])
            difat = values[per_difat]
        if difat not in (_CFB_ENDOFCHAIN, _CFB_FREESECT):
            raise LegacyCorrupt("compound file DIFAT does not end where its count says")

    fat_entries = min(len(fat_sectors) * per_fat, in_file)
    limit = -(-CFB_MAX_DIR_ENTRIES // (sector // 128))  # directory sectors the cap allows
    current = _u32(header, 48)
    for visited in range(limit + 1):
        if current == _CFB_ENDOFCHAIN:
            return
        if visited == limit:
            raise LegacyCorrupt(
                f"compound file directory holds more than {CFB_MAX_DIR_ENTRIES} entries"
            )
        if current >= fat_entries:
            raise LegacyCorrupt("compound file directory chain leaves the FAT")
        raw = read_at(fat_sectors[current // per_fat], 4 * (current % per_fat), 4)
        current = _u32(raw, 0)


@contextmanager
def _open_ole(path: Path) -> Iterator[tuple[olefile.OleFileIO, int]]:
    """Open a compound file strictly; yields (container, file size in bytes)."""
    with open(path, "rb") as fp:
        size = os.fstat(fp.fileno()).st_size
        header = fp.read(512)
        _check_cfb_header(header, size)
        _check_cfb_directory(fp, header, size)
        fp.seek(0)
        try:
            ole = olefile.OleFileIO(fp, raise_defects=olefile.DEFECT_INCORRECT)
        except Exception as e:  # olefile raises assorted types on hostile input
            raise LegacyCorrupt(f"unreadable compound file ({type(e).__name__})") from e
        try:
            yield ole, size
        finally:
            ole.close()


def ole_streams(path: str | Path, names: Iterable[str]) -> frozenset[str]:
    """The ``names`` that exist as streams in the compound file at ``path``.

    Empty for anything else: a file that is not a compound file, a damaged one, an
    unreadable one. Never raises; this is the sniff behind the parsers' and the
    upload's type checks.
    """
    try:
        with _open_ole(Path(path)) as (ole, _size):
            return frozenset(
                n for n in names if ole.exists(n) and ole.get_type(n) == olefile.STGTY_STREAM
            )
    except Exception:  # a sniff answers yes or no and never raises
        return frozenset()


def ole_has_stream(path: str | Path, names: Iterable[str]) -> bool:
    """True when the compound file at ``path`` holds a stream named any of ``names``."""
    return bool(ole_streams(path, names))


def _read_stream(ole: olefile.OleFileIO, name: str, file_size: int) -> bytes:
    """One stream's bytes; its declared size must fit in the file before it is read."""
    try:
        declared = ole.get_size(name)
    except Exception as e:
        raise LegacyCorrupt(f"stream {name} is missing or unreadable") from e
    if declared > file_size:
        raise LegacyCorrupt(f"stream {name} declares more bytes than the file holds")
    try:
        data: bytes = ole.openstream(name).read()
    except Exception as e:
        raise LegacyCorrupt(f"stream {name} is damaged ({type(e).__name__})") from e
    return data


def foreign_format(path: str | Path, kind: str) -> str | None:
    """The reason a non-compound file is a format we refuse, or None.

    ``kind`` is ``"doc"`` or ``"xls"``. Looks at the first bytes only:
    ``rtf`` and ``html`` for text formats saved under a legacy extension, ``word-6/95``
    for Word 1.x/2.x files (no compound container), ``biff-too-old`` for raw BIFF2-4
    workbooks (Excel 2.x-4.x write no compound container either).
    """
    with open(path, "rb") as f:
        head = f.read(512)
    text = head.lstrip(b"\xef\xbb\xbf").lstrip()[:64].lower()
    if text.startswith(b"{\\rtf"):
        return "rtf"
    if text.startswith((b"<html", b"<!doctype html", b"<head", b"<body", b"<table", b"<meta")):
        return "html"
    if kind == "doc" and head[:2] in (b"\x9b\xa5", b"\xdb\xa5"):
        return "word-6/95"
    if kind == "xls" and len(head) >= 4:
        opcode, length = struct.unpack_from("<HH", head, 0)
        if opcode in _BIFF_OLD_BOFS and 4 <= length <= 20:
            return "biff-too-old"
    return None


# --- .doc ---------------------------------------------------------------------


class _TextCleaner:
    """Turns Word main-story text into plain text, one piece at a time.

    Rules (the piece table hands over raw story characters):

    - fields: ``0x13`` begins, ``0x14`` separates instruction from result, ``0x15``
      ends. The instruction is dropped, the result kept; fields nest up to
      ``FIELD_DEPTH``. A field without a separator has no result.
    - ``0x0D`` (paragraph), ``0x0C`` (page/section break): blank line. ``0x0B``
      (line break): newline.
    - ``0x07``: end of a table cell, written as `` | ``. A second ``0x07`` right after
      one is the end-of-row mark: it turns the trailing separator into a newline.
    - ``0x1E`` (non-breaking hyphen): ``-``. ``0xA0`` (non-breaking space): a space.
    - every other control character (pictures, anchors, footnote marks) is dropped.
    """

    def __init__(self, deadline: _Deadline) -> None:
        self._deadline = deadline
        self._out: list[str] = []
        self._fields: list[bool] = []  # True once the field is in its result part
        self._hidden = 0  # fields still in their instruction part
        self._after_cell = False
        self._ticks = 0

    def feed(self, text: str) -> None:
        text = text.translate(_TRANSLATE)
        pos = 0
        for match in _SPECIAL.finditer(text):
            self._ticks += 1
            if self._ticks % 4096 == 0:
                self._deadline.check()
            if match.start() > pos:
                self._plain(text[pos : match.start()])
            pos = match.end()
            self._special(match.group())
        if pos < len(text):
            self._plain(text[pos:])

    def _plain(self, segment: str) -> None:
        if not self._hidden:
            self._out.append(segment)
            self._after_cell = False

    def _special(self, ch: str) -> None:
        if ch == "\x13":
            if len(self._fields) >= FIELD_DEPTH:
                raise LegacyCorrupt(f"fields nested deeper than {FIELD_DEPTH}")
            self._fields.append(False)
            self._hidden += 1
        elif ch == "\x14":
            if self._fields and not self._fields[-1]:
                self._fields[-1] = True
                self._hidden -= 1
        elif ch == "\x15":
            if self._fields and not self._fields.pop():
                self._hidden -= 1
        elif self._hidden:
            return
        elif ch == "\x07":
            if self._after_cell:
                if self._out and self._out[-1] == " | ":
                    self._out.pop()
                self._out.append("\n")
                self._after_cell = False
            else:
                self._out.append(" | ")
                self._after_cell = True
        else:
            self._out.append("\n" if ch == "\x0b" else "\n\n")
            self._after_cell = False

    def result(self) -> str:
        lines = "".join(self._out).split("\n")
        text = "\n".join(line.strip() for line in lines)
        return re.sub(r"\n{3,}", "\n\n", text).strip()


def _plc_pcd(table: bytes, fc_clx: int, lcb_clx: int, deadline: _Deadline) -> bytes:
    """The PlcPcd (piece table) inside the Clx structure of the table stream."""
    if lcb_clx == 0:
        raise LegacyCorrupt("document has no piece table")
    if lcb_clx > DOC_MAX_CLX_MB * _MB:
        raise LegacyCorrupt(f"piece table structure larger than {DOC_MAX_CLX_MB} MB")
    end = fc_clx + lcb_clx
    if end > len(table):
        raise LegacyCorrupt("piece table structure lies outside the table stream")
    pos = fc_clx
    steps = 0
    while pos < end:
        steps += 1
        if steps % 1024 == 0:
            deadline.check()
        kind = table[pos]
        if kind == 0x01:  # Prc: property modifiers of the pieces, skipped
            if pos + 3 > end:
                raise LegacyCorrupt("truncated property record in the piece table structure")
            pos += 3 + _u16(table, pos + 1)
            if pos > end:
                raise LegacyCorrupt("property record runs past the piece table structure")
        elif kind == 0x02:  # Pcdt: the piece table itself
            if pos + 5 > end:
                raise LegacyCorrupt("truncated piece table header")
            length = _u32(table, pos + 1)
            start = pos + 5
            if start + length > end:
                raise LegacyCorrupt("piece table runs past its structure")
            return table[start : start + length]
        else:
            raise LegacyCorrupt("unknown record in the piece table structure")
    raise LegacyCorrupt("piece table structure holds no piece table")


_SPRM_CF_RMARK_DEL = 0x0800  # character is a tracked deletion
_SPRM_OPERAND_SIZE = {0: 1, 1: 1, 2: 2, 3: 4, 4: 2, 5: 2, 7: 3}  # by spra; 6 is variable
# What stays of a deleted run: the characters _TextCleaner reads as structure (cell,
# paragraph and page ends, line break, field marks). Every other byte becomes NUL.
_KEEP_STRUCTURE = bytes(c if c in b"\x07\x0b\x0c\x0d\x13\x14\x15" else 0 for c in range(256))


def _chpx_marks_deletion(word: bytes, pos: int, end: int) -> bool:
    """Whether the character properties word[pos:end] end with sprmCFRMarkDel switched on.

    The operand is a toggle: 1 on, 0 off, 0x80 as the style has it, 0x81 the opposite. Styles
    are not read, so a style is taken to leave deletion off: 0x81 is on, 0x80 is off.
    """
    deleted = False
    while pos + 2 <= end:
        sprm = _u16(word, pos)
        pos += 2
        size = _SPRM_OPERAND_SIZE.get(sprm >> 13)
        if size is None:  # spra 6: a length byte, then that many bytes
            if pos >= end:
                raise ValueError("a property has no length")
            size = 1 + word[pos]
        if pos + size > end:
            raise ValueError("a property runs past its group")
        if sprm == _SPRM_CF_RMARK_DEL:
            deleted = word[pos] in (0x01, 0x81)
        pos += size
    return deleted


def _deleted_runs(
    word: bytes, table: bytes, fc_plc: int, lcb_plc: int, deadline: _Deadline
) -> tuple[array, array]:
    """The (start, end) byte offsets in ``word`` of the runs Word tracks as deleted.

    Reads PlcBteChpx (in ``table``) for the pages of character formatting, and every run
    in them. Offsets must grow from run to run, which bounds the work and the memory.
    Raises ValueError for a structure that does not hold together.
    """
    starts: array = array("I")
    ends: array = array("I")
    if lcb_plc == 0:
        return starts, ends
    if lcb_plc < 12 or (lcb_plc - 4) % 8 or fc_plc + lcb_plc > len(table):
        raise ValueError("the character formatting table has an invalid size")
    count = (lcb_plc - 4) // 8
    if count > DOC_MAX_CHPX_PAGES:
        raise ValueError(f"{count} formatting pages exceed the limit of {DOC_MAX_CHPX_PAGES}")
    numbers = struct.unpack_from(f"<{count}I", table, fc_plc + 4 * (count + 1))
    last = 0
    for i, number in enumerate(numbers):
        if i % 64 == 0:
            deadline.check()
        page = (number & 0x3FFFFF) * 512
        if page + 512 > len(word):
            raise ValueError("a formatting page lies outside the WordDocument stream")
        runs = word[page + 511]
        offsets = page + 4 * (runs + 1)
        if runs == 0 or offsets + runs > page + 511:
            raise ValueError("a formatting page has an invalid run count")
        fcs = struct.unpack_from(f"<{runs + 1}I", word, page)
        for j in range(runs):
            if fcs[j] < last or fcs[j + 1] <= fcs[j]:
                raise ValueError("formatting runs do not grow")
            last = fcs[j + 1]
            if not word[offsets + j]:
                continue
            at = page + 2 * word[offsets + j]
            if at >= page + 511 or at + 1 + word[at] > page + 511:
                raise ValueError("a run's properties lie outside its page")
            if _chpx_marks_deletion(word, at + 1, at + 1 + word[at]):
                if ends and ends[-1] == fcs[j]:
                    ends[-1] = fcs[j + 1]
                else:
                    starts.append(fcs[j])
                    ends.append(fcs[j + 1])
    return starts, ends


def _blank_deleted(
    chunk: bytes, start: int, width: int, deleted: tuple[array, array], deadline: _Deadline
) -> bytes:
    """``chunk`` (the characters of one piece, ``width`` bytes each, from file offset
    ``start``) with the text of deleted runs blanked out; structure characters stay."""
    starts, ends = deleted
    end = start + len(chunk)
    i = max(bisect_right(starts, start) - 1, 0)
    if i >= len(starts) or starts[i] >= end:
        return chunk
    out = bytearray(chunk)
    while i < len(starts) and starts[i] < end:
        if ends[i] <= start:
            # The run bisect lands on can end before this piece; its stop would come out
            # negative, and a negative slice end blanks text from the far end.
            i += 1
            continue
        first = max(-(-(starts[i] - start) // width), 0)
        stop = min(-(-(ends[i] - start) // width), len(chunk) // width)
        if width == 1:
            out[first:stop] = out[first:stop].translate(_KEEP_STRUCTURE)
        else:
            for k in range(first, stop):
                if k % 65536 == 0:
                    deadline.check()
                if out[2 * k + 1] or not _KEEP_STRUCTURE[out[2 * k]]:
                    out[2 * k : 2 * k + 2] = b"\0\0"
        i += 1
    return bytes(out)


def _decode_pieces(
    plc: bytes,
    word: bytes,
    ccp_text: int,
    deadline: _Deadline,
    cleaner: _TextCleaner,
    deleted: tuple[array, array],
) -> None:
    """Walk the pieces that cover the main story and feed their text to the cleaner.

    Text in the ``deleted`` runs (tracked deletions) is left out."""
    if len(plc) < 16 or (len(plc) - 4) % 12 != 0:
        raise LegacyCorrupt("piece table has an invalid size")
    count = (len(plc) - 4) // 12
    if count > DOC_MAX_PIECES:
        raise LegacyCorrupt(f"{count} pieces exceed the limit of {DOC_MAX_PIECES}")
    cps = struct.unpack_from(f"<{count + 1}I", plc, 0)
    if cps[0] != 0 or any(a >= b for a, b in pairwise(cps)):
        raise LegacyCorrupt("piece table character positions are not strictly increasing")
    if cps[-1] < ccp_text:
        raise LegacyCorrupt("piece table covers fewer characters than the main story declares")
    wanted = min(ccp_text, DOC_MAX_CHARS)
    if ccp_text > DOC_MAX_CHARS:
        logger.info("Word story of %d characters cut at %d", ccp_text, DOC_MAX_CHARS)
    consumed = 0
    base = (count + 1) * 4
    for i in range(count):
        if i % 256 == 0:
            deadline.check()
        if cps[i] >= wanted:
            break
        take = min(cps[i + 1], wanted) - cps[i]
        fc_raw = _u32(plc, base + i * 8 + 2)
        compressed = bool(fc_raw & 0x40000000)
        fc = fc_raw & 0x3FFFFFFF
        start, length = (fc // 2, take) if compressed else (fc, take * 2)
        if start + length > len(word):
            raise LegacyCorrupt("a piece lies outside the WordDocument stream")
        consumed += length
        if consumed > len(word):
            # Pieces of one document never share bytes; this is amplification.
            raise LegacyCorrupt("pieces overlap in the WordDocument stream")
        chunk = word[start : start + length]
        if deleted[0]:
            chunk = _blank_deleted(chunk, start, 1 if compressed else 2, deleted, deadline)
        if compressed:
            # Undefined cp1252 bytes (0x81, 0x8D, ...) decode to U+FFFD and are dropped.
            cleaner.feed(chunk.decode("cp1252", errors="replace").replace("�", ""))
        else:
            cleaner.feed(chunk.decode("utf-16-le", errors="replace"))


def read_doc_text(path: str | Path) -> str:
    """Text of a Word 97-2003 document (main story), paragraphs as blank-line blocks.

    Raises LegacyUnsupported (``word-6/95``, ``encrypted``) or LegacyCorrupt. The
    file must be a compound file with a ``WordDocument`` stream.
    """
    deadline = _Deadline()
    try:
        with _open_ole(Path(path)) as (ole, size):
            word = _read_stream(ole, "WordDocument", size)
            if len(word) < 12 or _u16(word, 0) != _W_IDENT:
                raise LegacyCorrupt("WordDocument stream has no Word file information block")
            if _u16(word, 2) < _NFIB_WORD97:
                raise LegacyUnsupported("word-6/95")
            flags = _u16(word, 0x0A)
            if flags & (_F_ENCRYPTED | _F_OBFUSCATED):
                raise LegacyUnsupported("encrypted")
            if len(word) < _FIB_NEEDED:
                raise LegacyCorrupt("Word file information block is truncated")
            if (
                _u16(word, _OFF_CSW) != _FIB_CSW
                or _u16(word, _OFF_CSLW) != _FIB_CSLW
                or _u16(word, _OFF_CB_FCLCB) < _FIB_MIN_FCLCB
            ):
                raise LegacyCorrupt("Word file information block has an unexpected layout")
            ccp_text = _u32(word, _OFF_CCP_TEXT)
            fc_clx = _u32(word, _OFF_FC_CLX)
            lcb_clx = _u32(word, _OFF_FC_CLX + 4)
            table = _read_stream(ole, "1Table" if flags & _F_WHICH_TABLE else "0Table", size)
        plc = _plc_pcd(table, fc_clx, lcb_clx, deadline)
        try:
            deleted = _deleted_runs(
                word,
                table,
                _u32(word, _OFF_FC_BTE_CHPX),
                _u32(word, _OFF_FC_BTE_CHPX + 4),
                deadline,
            )
        except (ValueError, struct.error) as e:
            # A damaged formatting table must not cost the whole document: its text is
            # read as if nothing were deleted.
            logger.debug("Word character formatting unreadable (%s); tracked deletions kept", e)
            deleted = (array("I"), array("I"))
        del table
        cleaner = _TextCleaner(deadline)
        _decode_pieces(plc, word, ccp_text, deadline, cleaner, deleted)
        return cleaner.result()
    except (LegacyUnsupported, LegacyCorrupt, OSError):
        raise
    except Exception as e:  # the last guard: hostile bytes never leak a raw error type
        raise LegacyCorrupt(f"damaged Word document ({type(e).__name__})") from e


# --- .xls ---------------------------------------------------------------------


def _next_record(data: bytes, pos: int, limit: int | None = None) -> tuple[int, int]:
    """(opcode, offset of the record after it) of the BIFF record at ``pos``.

    A stream that ends before a record does, or before an EOF that should come, is
    refused. ``limit`` is where the next worksheet starts: a record that reaches past it
    belongs to two sheets, whose bytes would be read twice.
    """
    if pos + 4 > len(data):
        raise LegacyCorrupt("workbook stream ends before an EOF record")
    record, length = struct.unpack_from("<HH", data, pos)
    following = pos + 4 + length
    if following > len(data):
        raise LegacyCorrupt("a record runs past the end of the workbook stream")
    if limit is not None and following > limit:
        raise LegacyCorrupt("worksheets overlap each other or the workbook globals")
    return record, following


class _SharedStrings:
    """The shared string table: every string stripped, as UTF-16-LE in one buffer.

    A buffer and an array of end offsets rather than a list of str: a short string costs
    about 60 bytes as a Python object, here 2 bytes per character and 4 per string (the
    buffer is at most twice the size of the stream).
    """

    def __init__(self) -> None:
        self._text = bytearray()
        self._ends = array("I", [0])

    def __len__(self) -> int:
        return len(self._ends) - 1

    def add(self, text: str) -> None:
        self._text += text.encode("utf-16-le")
        self._ends.append(len(self._text))

    def get(self, index: int, limit: int) -> str:
        """String ``index``, cut to ``limit`` characters BEFORE it is decoded: many cells
        may name one long string."""
        start = self._ends[index]
        # A character takes 2 or 4 bytes, so 4 * limit bytes hold at least limit of them.
        stop = min(self._ends[index + 1], start + 4 * limit)
        return self._text[start:stop].decode("utf-16-le", "replace")[:limit]


@dataclass
class _Workbook:
    """The workbook stream and what its globals say about reading the sheets."""

    data: bytes
    biff8: bool
    deadline: _Deadline
    encoding: str = _NO_CODEPAGE  # of BIFF5 byte strings; BIFF8 strings carry their own
    datemode: int = 0  # 0: the 1900 date system, 1: the 1904 one
    date_xfs: bytearray = field(default_factory=bytearray)  # per XF index: 1 for a date
    strings: _SharedStrings = field(default_factory=_SharedStrings)
    sheets: list[tuple[str, int]] = field(default_factory=list)  # (name, offset) per worksheet
    end: int = 0  # offset after the EOF of the globals


@dataclass
class _Cells:
    """The cells kept from one worksheet, in stream order: 11 bytes each."""

    rows: array = field(default_factory=lambda: array("H"))
    cols: array = field(default_factory=lambda: array("B"))
    refs: array = field(default_factory=lambda: array("Q"))  # offset << 3 | _K_* kind
    cut: bool = False  # the sheet has cells at or beyond the row cap


def _string_at(book: _Workbook, pos: int, end: int, count_size: int) -> str:
    """The string at ``pos`` in a record that ends at ``end``; characters past ``end`` are
    not read.

    A count of ``count_size`` bytes comes first. In BIFF8 an options byte follows (bit 0:
    UTF-16 characters, else 8-bit Latin-1 ones; bit 3: a rich-text run count follows; bit
    2: a phonetic size follows), then the characters; an empty string may lack the options
    byte. In BIFF5 the count is of bytes, in the workbook's code page.
    """
    data = book.data
    if pos + count_size > end:
        raise LegacyCorrupt("a string is cut off")
    count = data[pos] if count_size == 1 else _u16(data, pos)
    pos += count_size
    if not book.biff8:
        return data[pos : min(pos + count, end)].decode(book.encoding, "replace")
    if not count:
        return ""
    if pos >= end:
        raise LegacyCorrupt("a string is cut off")
    options = data[pos]
    pos += 1 + (2 if options & 0x08 else 0) + (4 if options & 0x04 else 0)
    if options & 0x01:
        return data[pos : min(pos + 2 * count, end)].decode("utf-16-le", "replace")
    return data[pos : min(pos + count, end)].decode("latin-1")


def _read_globals(data: bytes, deadline: _Deadline) -> _Workbook:
    """Read the workbook globals: the first BOF of the stream up to the first EOF.

    Refuses old BIFF versions and encryption; reads the shared strings, the code page, the
    date system, which XF indexes show a date, and the worksheets in their order (charts,
    macro sheets and modules are skipped; hidden worksheets are read).
    """
    if len(data) < 8:
        raise LegacyCorrupt("workbook stream is too short")
    opcode, length = struct.unpack_from("<HH", data, 0)
    if opcode in _BIFF_OLD_BOFS:
        raise LegacyUnsupported("biff-too-old")
    if opcode != _BIFF_BOF or not 4 <= length <= 20 or 4 + length > len(data):
        raise LegacyCorrupt("workbook stream does not start with a BOF record")
    version, kind = struct.unpack_from("<HH", data, 4)
    if version < _BIFF5:
        raise LegacyUnsupported("biff-too-old")
    if version not in (_BIFF5, _BIFF8) or kind != _BIFF_GLOBALS:
        raise LegacyCorrupt("workbook stream does not start with the workbook globals")
    book = _Workbook(data, biff8=version == _BIFF8, deadline=deadline)
    # FORMAT index -> whether it is a date format: one entry per 16-bit index at most.
    formats: dict[int, bool] = {}
    # The format index of each XF a cell can name: its 16-bit XF index reaches no further.
    xf_formats = array("H")
    sheets = 0
    pos = 4 + length
    steps = 0
    while True:
        steps += 1
        if steps % 4096 == 0:
            deadline.check()
        record, following = _next_record(data, pos)
        payload, size = pos + 4, following - pos - 4
        if record == _BIFF_FILEPASS:
            raise LegacyUnsupported("encrypted")
        if record == _BIFF_EOF:
            break
        if record == _BIFF_SST:  # a later table replaces an earlier one
            book.strings = _SharedStrings()
            following = _read_sst(data, pos, book.strings, deadline)
        elif record == _BIFF_BOUNDSHEET:
            if size < 7:
                raise LegacyCorrupt("truncated sheet record in the workbook globals")
            sheets += 1
            if sheets > XLS_MAX_SHEETS:
                raise LegacyCorrupt(f"workbook holds more than {XLS_MAX_SHEETS} sheets")
            offset, _visibility, sheet_kind = struct.unpack_from("<iBB", data, payload)
            if sheet_kind == 0:  # a worksheet, visible or not
                book.sheets.append((_string_at(book, payload + 6, following, 1), offset))
        elif record == _BIFF_FORMAT:
            key, is_date = _read_format(book, pos, following)
            formats[key] = is_date  # a later record replaces an earlier one
        elif record == _BIFF_XF:
            if size < (20 if book.biff8 else 16):
                raise LegacyCorrupt("truncated cell format record")
            if len(xf_formats) <= 0xFFFF:
                key = _u16(data, payload + 2)
                # Excel resolves the format when it meets the XF: an index that no FORMAT
                # record so far defines, and Excel does not know, is General. A FORMAT record
                # that defines a known index again later still decides whether it is a date.
                xf_formats.append(key if key in formats or key in _BUILTIN_FORMATS else 0)
        elif record in (_BIFF_CODEPAGE, _BIFF_DATEMODE):
            if size < 2:
                raise LegacyCorrupt("truncated code page or date system record")
            value = _u16(data, payload)
            if record == _BIFF_CODEPAGE:
                book.encoding = _CODEPAGES.get(value, _NO_CODEPAGE)
            else:
                book.datemode = 1 if value else 0
        pos = following
    book.end = following
    book.date_xfs = bytearray(formats.get(key, key in _BUILTIN_DATE_FORMATS) for key in xf_formats)
    return book


def _read_format(book: _Workbook, pos: int, following: int) -> tuple[int, bool]:
    """(format index, whether it is a date format) of the FORMAT record at ``pos``.

    After the 2-byte index comes the string: in BIFF8 with a 16-bit character count (then
    an options byte, an optional rich-text count and phonetic size, the characters), in
    BIFF5 with an 8-bit count. A string longer than ``XLS_MAX_FORMAT_CHARS`` (Excel allows
    255) is not a date format; it is not decoded, so the date check never reads more than
    that many characters.
    """
    data = book.data
    size = following - pos - 4
    if size < (4 if book.biff8 else 3):
        raise LegacyCorrupt("truncated number format record")
    key = _u16(data, pos + 4)
    chars = _u16(data, pos + 6) if book.biff8 else data[pos + 6]
    if chars > XLS_MAX_FORMAT_CHARS:
        return key, False
    return key, _is_date_format(_string_at(book, pos + 6, following, 2 if book.biff8 else 1))


def _drop_bracketed(text: str) -> str:
    """``text`` without its ``[...]`` sections (colors, conditions, locales, elapsed-time
    codes such as ``[h]``), from left to right; a ``[`` that no ``]`` follows stays, and so
    does what follows it. Linear: no search goes back over text it has passed."""
    out: list[str] = []
    pos = 0
    while True:
        start = text.find("[", pos)
        stop = text.find("]", start + 1) if start >= 0 else -1
        if stop < 0:
            out.append(text[pos:])
            return "".join(out)
        out.append(text[pos:start])
        pos = stop + 1


def _is_date_format(text: str) -> bool:
    """Whether a number format shows a number as a date or a time.

    A heuristic, the one other readers of .xls files use, so a cell reads as it does
    there: quoted text, the character after a backslash, an underscore or an asterisk,
    signs and separators are dropped, then every ``[...]`` section. What remains is a date
    format when it holds more date characters (y, m, d, h, s, either case) than digit
    placeholders (0, # and ?), unless it is General, @ or one of the two scientific
    formats. One pass per step, over at most ``XLS_MAX_FORMAT_CHARS`` characters.
    """
    kept: list[str] = []
    quoted = escaped = False
    for ch in text:
        if escaped:
            escaped = False
        elif quoted:
            quoted = ch != '"'
        elif ch == '"':
            quoted = True
        elif ch in ("\\", "_", "*"):
            escaped = True
        elif ch not in _FORMAT_SKIPPED:
            kept.append(ch)
    reduced = _drop_bracketed("".join(kept))
    if reduced in _FORMAT_NOT_DATES:
        return False
    dates = sum(reduced.count(ch) for ch in _FORMAT_DATE_CHARS)
    numbers = sum(reduced.count(ch) for ch in _FORMAT_NUMBER_CHARS)
    return dates > numbers


def _read_sst(data: bytes, pos: int, strings: _SharedStrings, deadline: _Deadline) -> int:
    """Read the shared string table at ``pos`` into ``strings``; returns the offset after it.

    The table is the SST record and the CONTINUE records right behind it. A string count
    that is negative or above what the bytes can hold (a string takes 3 bytes at least) is
    refused. A string may go on in the next record, which then starts with a new options
    byte: its characters may switch between 8-bit and UTF-16 there. Rich-text runs and
    phonetic data are stepped over, across records too. A negative phonetic size (it would
    go back over the same bytes) and strings that run past the table are refused, so every
    byte of the table is read once.
    """
    size = len(data)
    first_end = pos + 4 + _u16(data, pos + 2)
    if first_end - pos - 4 < 8:
        raise LegacyCorrupt("shared string table is truncated")
    end = first_end
    total = first_end - pos - 12  # string bytes: everything after the 8-byte header
    parts = 0
    while end + 4 <= size and _u16(data, end) == _BIFF_CONTINUE:
        parts += 1
        if parts % 4096 == 0:
            deadline.check()
        part_end = end + 4 + _u16(data, end + 2)
        if part_end > size:
            raise LegacyCorrupt("a record runs past the end of the workbook stream")
        total += part_end - end - 4
        end = part_end
    count = struct.unpack_from("<i", data, pos + 8)[0]
    if count < 0 or count > total // 3:
        raise LegacyCorrupt("shared string table counts more strings than it holds")

    def next_part(part_end: int) -> tuple[int, int]:
        """(first byte, end) of the CONTINUE record that follows the one ending at part_end."""
        if part_end >= end:
            raise LegacyCorrupt("a shared string runs past the end of its table")
        return part_end + 4, part_end + 4 + _u16(data, part_end + 2)

    at, part_end = pos + 12, first_end
    for i in range(count):
        if i % 4096 == 4095:
            deadline.check()
        if at + 3 > part_end:
            raise LegacyCorrupt("a shared string header is cut off")
        chars, options = _u16(data, at), data[at + 2]
        at += 3
        runs = phonetic = 0
        if options & 0x08:  # rich text: a count of formatting runs
            if at + 2 > part_end:
                raise LegacyCorrupt("a shared string header is cut off")
            runs = _u16(data, at)
            at += 2
        if options & 0x04:  # phonetic text: its size in bytes
            if at + 4 > part_end:
                raise LegacyCorrupt("a shared string header is cut off")
            phonetic = struct.unpack_from("<i", data, at)[0]
            at += 4
            if phonetic < 0:
                raise LegacyCorrupt("a shared string has a negative phonetic size")
        utf16 = bytearray()  # the parts of a string that goes on in the next records
        got = 0
        while True:  # the characters, possibly continued in the next records
            width = 2 if options & 0x01 else 1
            avail = min((part_end - at) // width, chars - got)
            chunk = data[at : at + avail * width]
            at += avail * width
            got += avail
            if got == chars and not utf16:  # all of it in one record: the common case
                text = (
                    chunk.decode("utf-16-le", "replace") if width == 2 else chunk.decode("latin-1")
                )
                break
            utf16 += chunk if width == 2 else chunk.decode("latin-1").encode("utf-16-le")
            if got == chars:
                text = utf16.decode("utf-16-le", "replace")
                break
            at, part_end = next_part(part_end)
            if at == part_end:
                raise LegacyCorrupt("an empty record continues a shared string")
            options = data[at]  # a continued string restates its width
            at += 1
        strings.add(text.strip())
        while runs:  # 4 bytes per run, stepped over a record at a time, not one by one
            if at == part_end:
                at, part_end = next_part(part_end)
            if at + 4 > part_end:
                raise LegacyCorrupt("a shared string's formatting runs are cut off")
            take = min(runs, (part_end - at) // 4)
            at += 4 * take
            runs -= take
        at += phonetic
        if at >= part_end:
            if part_end >= end:
                if i != count - 1:
                    raise LegacyCorrupt("shared strings run past the end of their table")
                break
            over = at - part_end
            at, part_end = next_part(part_end)
            at += over
    return end


def _sheet_limits(book: _Workbook) -> list[int]:
    """For each worksheet, the offset of the next one in the stream (or the stream's end).

    The offsets come from the globals and are bounds checked here, before any sheet is
    read, not trusted: each must point at a worksheet BOF behind the globals, and no two
    may be the same. A sheet's records must end by its limit: worksheets that overlapped
    each other or the globals would have bytes read twice.
    """
    data = book.data
    by_offset = sorted(range(len(book.sheets)), key=lambda i: book.sheets[i][1])
    limits = [len(data)] * len(book.sheets)
    for rank, index in enumerate(by_offset):
        if rank % 1024 == 1023:
            book.deadline.check()
        start = book.sheets[index][1]
        if start < 0 or start + 4 > len(data):
            raise LegacyCorrupt("a worksheet offset lies outside the workbook stream")
        if start < book.end:
            raise LegacyCorrupt("worksheets overlap each other or the workbook globals")
        opcode, length = struct.unpack_from("<HH", data, start)
        if (
            opcode not in _BIFF_BOFS
            or not 4 <= length <= 20
            or start + 4 + length > len(data)
            or _u16(data, start + 6) != _BIFF_WORKSHEET
        ):
            raise LegacyCorrupt("a worksheet offset does not point at a worksheet BOF record")
        if rank + 1 < len(by_offset):
            limits[index] = book.sheets[by_offset[rank + 1]][1]
            if limits[index] == start:
                raise LegacyCorrupt("two worksheets overlap: they start at the same offset")
    return limits


def _read_sheet(book: _Workbook, start: int, limit: int, max_rows: int) -> _Cells:
    """The cells of the worksheet whose BOF is at ``start``, read up to its EOF.

    Keeps the cells of rows below ``max_rows``, each as where its value sits in the stream;
    every record that holds no cell is stepped over, and so is a cell beyond the last
    column, which no sheet shows. A chart embedded in the sheet (a BOF
    inside it) is skipped up to the first EOF. A FORMULA whose result is text must be
    followed by its STRING record, behind at most one SHRFMLA, ARRAY or TABLEOP record;
    CONTINUE records right behind the STRING belong to it.
    """
    data = book.data
    deadline = book.deadline
    cells = _Cells()

    def keep(row: int, col: int, kind: int, at: int) -> None:
        if col > _BIFF_MAX_COL:
            return
        if row >= max_rows:
            cells.cut = True
            return
        if len(cells.refs) >= XLS_MAX_SHEET_CELLS:
            raise LegacyCorrupt(f"a sheet holds more than {XLS_MAX_SHEET_CELLS} cells")
        cells.rows.append(row)
        cells.cols.append(col)
        cells.refs.append(at << 3 | kind)

    pos = start + 4 + _u16(data, start + 2)
    steps = 0
    while True:
        steps += 1
        if steps % 4096 == 0:
            deadline.check()
        record, following = _next_record(data, pos, limit)
        payload, size = pos + 4, following - pos - 4
        if record == _BIFF_EOF:
            return cells
        if record in _BIFF_BOFS:  # an embedded chart
            while record != _BIFF_EOF:
                steps += 1
                if steps % 4096 == 0:
                    deadline.check()
                record, following = _next_record(data, following, limit)
        elif record in _CELL_SIZES:
            if size < _CELL_SIZES[record]:
                raise LegacyCorrupt("a cell record is truncated")
            row, col = struct.unpack_from("<HH", data, payload)
            result = payload + 6  # the value, after row, column and XF index
            if record == _BIFF_NUMBER:
                keep(row, col, _K_NUMBER, payload + 4)
            elif record == _BIFF_RK:
                keep(row, col, _K_RK, payload + 4)
            elif record == _BIFF_LABELSST:
                if _u32(data, result) >= len(book.strings):
                    raise LegacyCorrupt("a cell names a shared string that does not exist")
                keep(row, col, _K_SHARED, result)
            elif record in (_BIFF_LABEL, _BIFF_RSTRING):
                keep(row, col, _K_LABEL, pos)
            elif record == _BIFF_BOOLERR:
                keep(row, col, _K_ERROR if data[result + 1] else _K_BOOL, result)
            elif data[result + 6 : result + 8] != b"\xff\xff":  # FORMULA: a number result
                keep(row, col, _K_NUMBER, payload + 4)
            elif data[result] in (1, 2):  # a boolean or an error code
                keep(row, col, _K_BOOL if data[result] == 1 else _K_ERROR, result + 2)
            elif data[result] != 0:  # 3: empty text, others: not a result Excel writes
                keep(row, col, _K_EMPTY, 0)
            else:  # text, in the STRING record that follows
                string = following
                record, following = _next_record(data, string, limit)
                if record in _FORMULA_INTERLUDE:
                    string = following
                    record, following = _next_record(data, string, limit)
                if record != _BIFF_STRING:
                    raise LegacyCorrupt("a formula's text result is missing")
                keep(row, col, _K_STRING, string)
                while True:  # CONTINUE records right behind the STRING belong to it
                    steps += 1
                    if steps % 4096 == 0:
                        deadline.check()
                    record, after = _next_record(data, following, limit)
                    if record != _BIFF_CONTINUE:
                        break
                    following = after
        elif record == _BIFF_MULRK:  # row, first column, 6 bytes per cell, last column
            if size < 6:
                raise LegacyCorrupt("a cell record is truncated")
            row, first = struct.unpack_from("<HH", data, payload)
            last = _u16(data, following - 2)
            if 6 + 6 * (last - first + 1) > size:
                raise LegacyCorrupt("a cell record is truncated")
            for k in range(min(last, _BIFF_MAX_COL) - first + 1):
                keep(row, first + k, _K_RK, payload + 4 + 6 * k)
        pos = following


def _rk_value(rk: int) -> float:
    """An RK number: in 30 bits either a signed integer (bit 1 set) or the top of a
    double; divided by 100 when bit 0 is set."""
    if rk & 0x02:
        value = float((rk - (1 << 32) if rk & 0x80000000 else rk) >> 2)
    else:
        value = struct.unpack("<d", struct.pack("<Q", (rk & 0xFFFFFFFC) << 32))[0]
    return value / 100 if rk & 0x01 else value


def _number_text(value: float) -> str:
    """A number the way openpyxl reads it from an .xlsx: whole values without ``.0``."""
    if value == value and abs(value) < 1e15 and value == int(value):
        return str(int(value))
    return str(value)


def _date_text(serial: float, datemode: int) -> str:
    """A date serial the way openpyxl reads a date cell from an .xlsx: a date and time, or
    the time alone below one day. Excel stores times to the millisecond; a time that rounds
    up to a whole day is the next day. A serial that no date can hold (negative, not a
    number, or beyond the year 9999) is written as a number: Excel shows no date for it
    either."""
    if not serial >= 0:  # negative, or not a number
        return _number_text(serial)
    if datemode:
        epoch = _EPOCH_1904
    elif serial < 60:
        epoch = _EPOCH_1900
    else:
        epoch = _EPOCH_1900_LEAP
    try:
        days = int(serial)
        millis = round((serial - days) * 86_400_000)
        moment = epoch + dt.timedelta(days=days, milliseconds=millis)
    except (ValueError, OverflowError):
        return _number_text(serial)
    return str(moment.time()) if days == 0 and millis < 86_400_000 else str(moment)


def _number_cell(book: _Workbook, xf: int, value: float) -> str:
    """A number cell: a date when its XF names a date format, else a plain number (also
    for an XF index the workbook does not define)."""
    if xf < len(book.date_xfs) and book.date_xfs[xf]:
        return _date_text(value, book.datemode)
    return _number_text(value)


def _string_result(book: _Workbook, pos: int) -> str:
    """The text of the STRING record at ``pos``, with the CONTINUE records that carry it on.

    Its count is of all the records together. In BIFF8 it counts characters, and each
    record's characters start with an options byte (bit 0: UTF-16). In BIFF5 it counts
    bytes in the workbook's code page, where a character may take two; they are decoded
    once, together.
    """
    data = book.data
    end = pos + 4 + _u16(data, pos + 2)
    if end - pos < 6:
        raise LegacyCorrupt("a formula's text result is truncated")
    expected = _u16(data, pos + 4)
    at = pos + 6
    text = bytearray()  # UTF-16-LE in BIFF8, code page bytes in BIFF5
    got = 0
    parts = 0
    while True:
        if book.biff8:
            if at >= end:
                if got == expected:  # an empty text written without its options byte
                    break
                raise LegacyCorrupt("a formula's text result is truncated")
            wide = data[at] & 0x01
            chunk = data[at + 1 : end]
            if wide:
                text += chunk[: len(chunk) & ~1]
                got += len(chunk) // 2
            else:
                text += chunk.decode("latin-1").encode("utf-16-le")
                got += len(chunk)
        else:
            text += data[at:end]
            got += end - at
        if got == expected:
            break
        if got > expected:
            raise LegacyCorrupt("a formula's text result is longer than its count")
        parts += 1
        if parts % 4096 == 0:
            book.deadline.check()
        record, following = _next_record(data, end)
        if record != _BIFF_CONTINUE:
            raise LegacyCorrupt("a formula's text result is cut off")
        at, end = end + 4, following
    return text.decode("utf-16-le" if book.biff8 else book.encoding, "replace")


def _cell_text(book: _Workbook, ref: int, limit: int) -> str:
    """One kept cell as ``_read_xlsx_text`` writes the same cell; empty when it has none.

    Text from the shared strings is cut to ``limit`` characters before it is decoded."""
    data = book.data
    kind, at = ref & 0x07, ref >> 3
    if kind == _K_SHARED:
        return book.strings.get(_u32(data, at), limit)
    if kind == _K_NUMBER:
        return _number_cell(book, _u16(data, at), struct.unpack_from("<d", data, at + 2)[0])
    if kind == _K_RK:
        return _number_cell(book, _u16(data, at), _rk_value(_u32(data, at + 2)))
    if kind == _K_LABEL:
        return _string_at(book, at + 10, at + 4 + _u16(data, at + 2), 2).strip()
    if kind == _K_STRING:
        return _string_result(book, at).strip()
    if kind == _K_BOOL:
        return str(bool(data[at]))
    if kind == _K_ERROR:
        return _ERROR_TEXTS.get(data[at], "#N/A")
    return ""


def _sheet_rows(book: _Workbook, cells: _Cells, budget: int) -> tuple[list[str], int]:
    """The rows of a sheet as ``_read_xlsx_text`` writes them: rows in order, cells in
    column order (a cell written twice keeps its last value), with a cell for every column
    the sheet uses, unless the sheet is mostly empty (:data:`MIN_GRID_FILL`). At most
    ``budget`` characters of cell text; returns the rows and what is left of it."""
    deadline = book.deadline
    rows, cols, refs = cells.rows, cells.cols, cells.refs
    out: list[str] = []
    if not refs:
        return out, budget
    # The row numbers walked: work for every row number up to the last one would let many
    # sheets with one cell in a far row cost far more than their bytes. Where the rows are
    # dense (no more than 4 per cell) that is every row number, which needs no object per
    # row; else only the rows that hold a cell, fewer than the cells.
    top = max(rows) + 1
    present: range | list[int]
    rank: range | dict[int, int]  # row number -> its place in ``present``
    if top <= 4 * len(rows):
        present = rank = range(top)
    else:
        present = sorted(set(rows))
        rank = {row: n for n, row in enumerate(present)}
    # A counting sort by that place: the cells of present[n] are order[starts[n]:starts[n
    # + 1]], in stream order. 4 bytes per cell and per row, and no Python object per cell.
    starts = array("I", bytes(4 * (len(present) + 1)))
    for i, row in enumerate(rows):
        if i % 65536 == 0:
            deadline.check()
        starts[rank[row] + 1] += 1
    for n in range(len(present)):
        starts[n + 1] += starts[n]
    order = array("I", bytes(4 * len(refs)))
    fill = array("I", starts)
    for i, row in enumerate(rows):
        if i % 65536 == 0:
            deadline.check()
        n = rank[row]
        order[fill[n]] = i
        fill[n] += 1
    del fill, rank
    columns = sorted(set(cols))  # at most 256
    used_rows = sum(starts[n + 1] > starts[n] for n in range(len(present)))
    if len(refs) < MIN_GRID_FILL * used_rows * len(columns):
        columns = []
    for n in range(len(present)):
        if n % 4096 == 0:
            deadline.check()
        latest: dict[int, int] = {}  # column -> its cell written last
        for k in range(starts[n], starts[n + 1]):
            if k % 65536 == 0:
                deadline.check()
            latest[cols[order[k]]] = order[k]
        texts: list[str] = []
        for j, col in enumerate(columns or sorted(latest)):
            if j % 64 == 63:
                deadline.check()
            cell = latest.get(col)
            text = "" if cell is None else _cell_text(book, refs[cell], budget)
            if len(text) > budget:  # checked before the cell is taken
                text = text[:budget]
            budget -= len(text)
            if text or columns:
                texts.append(text)
            if not budget:
                break
        if any(texts):
            out.append(" | ".join(texts))
        if not budget:
            break
    return out, budget


def _xls_text(data: bytes, max_rows_per_sheet: int, deadline: _Deadline) -> str:
    """Cells of the BIFF5/BIFF8 workbook stream ``data``, laid out like ``_read_xlsx_text``.

    One sheet at a time, in the order of the globals: only its cells are held while its
    rows are written. Reading stops once ``XLS_MAX_CHARS`` characters of cell text are
    taken.
    """
    book = _read_globals(data, deadline)
    limits = _sheet_limits(book)
    parts: list[str] = []
    budget = XLS_MAX_CHARS  # cell characters still to take, over all sheets
    for (name, start), limit in zip(book.sheets, limits, strict=True):
        deadline.check()
        cells = _read_sheet(book, start, limit, max_rows_per_sheet)
        if cells.cut:
            logger.info("Sheet row cap reached (%d)", max_rows_per_sheet)
        rows, budget = _sheet_rows(book, cells, budget)
        del cells
        if rows:
            parts.append(f"[sheet: {name.translate(_NAME_CONTROLS)}]\n" + "\n".join(rows))
        if not budget:
            logger.info("Workbook text cut at %d characters", XLS_MAX_CHARS)
            break
    return "\n\n".join(parts)


def read_xls_text(path: str | Path, max_rows_per_sheet: int = 2000) -> str:
    """Text of an Excel 5.0-2003 workbook, laid out like the .xlsx reader's output.

    Raises LegacyUnsupported (``encrypted``, ``biff-too-old``) or LegacyCorrupt. The
    file must be a compound file with a ``Workbook`` or ``Book`` stream.
    """
    deadline = _Deadline()
    target = Path(path)
    try:
        with _open_ole(target) as (ole, size):
            name = "Workbook" if ole.exists("Workbook") else "Book"
            stream = _read_stream(ole, name, size)
        return _xls_text(stream, max_rows_per_sheet, deadline)
    except (LegacyUnsupported, LegacyCorrupt, OSError):
        raise
    except Exception as e:  # the last guard: hostile bytes never leak a raw error type
        raise LegacyCorrupt(f"damaged workbook ({type(e).__name__})") from e


__all__ = [
    "DEADLINE_S",
    "DOC_MAX_CHARS",
    "DOC_MAX_CHPX_PAGES",
    "DOC_MAX_CLX_MB",
    "DOC_MAX_PIECES",
    "FIELD_DEPTH",
    "LegacyCorrupt",
    "LegacyUnsupported",
    "foreign_format",
    "ole_has_stream",
    "ole_streams",
    "read_doc_text",
    "read_xls_text",
]
