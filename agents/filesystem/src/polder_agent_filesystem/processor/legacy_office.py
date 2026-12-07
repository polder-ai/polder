"""Built-in readers for legacy Word 97+ (.doc) and Excel (.xls) files.

Both formats are OLE2 compound files (CFB). The readers need no LibreOffice, no
network and no runtime download: ``olefile`` opens the container, a small Word
piece-table walk recovers the text of a .doc, and ``xlrd`` reads the cells of an
.xls. What they do NOT recover: images (nothing is harvested natively), Word
6.0/95 and older, Excel 4.0 and older, and encrypted files. Those raise
:class:`LegacyUnsupported` with a reason, so the caller can report them instead of
retrying on every run.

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
- What olefile or xlrd would do before any of those checks is checked first, on the raw
  bytes, following the same structures they follow: the directory size of the container
  (``CFB_MAX_DIR_ENTRIES``, through the FAT as olefile builds it), the shared strings and
  every sheet of a workbook (the cells xlrd would allocate, ``XLS_MAX_SHEET_CELLS``). What
  cannot be followed is refused rather than left to the library: the checks fail closed.
- xlrd sees only the records that cell text needs (an allowlist, ``_GLOBALS_KEPT`` and
  ``_SHEET_KEPT``); every other record is switched off in a copy of the stream, so a
  record type nobody thought of cannot reach one of xlrd's costly paths. Nothing in xlrd
  or olefile is patched.

Messages name structure only, never document content: they reach logs and, later,
summary lines.

The .doc text is the main story only, characters ``[0, ccpText)``: footnotes, headers,
comments and text boxes are not read. Text that Word tracks as deleted (sprmCFRMarkDel in
the character formatting) is left out, as the .docx reader leaves it out; hidden text is
kept, as there. Styles are not read, so a style that deletes text is not seen.
"""

import logging
import os
import re
import struct
import time
from array import array
from bisect import bisect_right
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from itertools import pairwise
from pathlib import Path
from typing import BinaryIO

import olefile
import xlrd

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
#: Cells one worksheet may take in xlrd's grid. xlrd pads every row up to its last
#: column, so one cell at column 255 in each of 65,535 rows (under 1 MB of file) becomes
#: 16.7 million cells (165 MB). The budget counts rows x width as xlrd allocates them;
#: 5 million (about 50 MB of padding, 65,536 rows of 76 columns) is above any sheet
#: that was typed or exported for reading.
XLS_MAX_SHEET_CELLS = 5_000_000
#: XF (cell format) records, and FORMAT (number format) records, each, in a workbook.
#: xlrd builds an object of about 800 bytes per XF record of 24 bytes; Excel 97-2003
#: writes at most about 4,000 of either.
XLS_MAX_FORMATS = 8192
#: Characters of cell text read from a workbook, all sheets together; the rest is cut,
#: as a Word story is cut at DOC_MAX_CHARS. Cells can share one string: 2,048 cells that
#: name one 65,535-character shared string turn 95 KB of file into 134 million characters.
XLS_MAX_CHARS = 10_000_000
#: Characters of a number format (FORMAT record). Excel allows 255; xlrd's date check is
#: quadratic in a format's length (a 64 KB format of "[" takes it 1.1 s).
XLS_MAX_FORMAT_CHARS = 255
#: Rich-text formatting runs in the shared strings, all together. xlrd builds a tuple per
#: run (about 120 bytes for 4 bytes of file) even without formatting_info; real workbooks
#: format a few runs in a few strings. 65,536 runs cost it about 8 MB. Phonetic data is
#: only skipped by xlrd, so it needs no cap.
XLS_MAX_SST_RUNS = 65_536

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
_BIFF_BOFS = (_BIFF_BOF, *_BIFF_OLD_BOFS)  # xlrd takes any of them for a worksheet
_BIFF_EOF = 0x000A
_BIFF_FILEPASS = 0x002F
_BIFF_BOUNDSHEET = 0x0085
_BIFF_CONTINUE = 0x003C
_BIFF_SST = 0x00FC
_BIFF_XF = 0x00E0
_BIFF_FORMAT = 0x041E
_BIFF_LABEL = 0x0204
_BIFF_RSTRING = 0x00D6
_BIFF_MULRK = 0x00BD
_BIFF_STRING = 0x0207
_BIFF_FORMULAS = frozenset({0x0006, 0x0206, 0x0406})
_BIFF_WORKSHEET = 0x0010  # the substream type in a worksheet's BOF
_BIFF5 = 0x0500
_BIFF8 = 0x0600
_BIFF_MAX_COL = 255  # BIFF8 sheets are 256 columns wide
_BIFF_IGNORED = 0x0FFF  # not a record xlrd knows: it skips it

# xlrd gets a copy of the workbook stream in which every record that the text of a cell
# does not need carries _BIFF_IGNORED as its opcode: an allowlist, so a record nobody
# thought of cannot reach one of xlrd's costly paths. Among those switched off: DIMENSIONS
# (resets xlrd's row count, so the same rows are allocated again and again), NAME (each
# name may double the formula text of the one before), HLINK and QUICKTIP (a dict entry
# per cell of a range), OBJ, TXO, NOTE, EXTERNSHEET, SUPBOOK, EXTERNNAME, a BOF inside the
# globals, and FONT, STYLE, PALETTE, ROW, COLINFO and the like, which xlrd only reads with
# formatting_info. A CONTINUE record is kept only behind a kept record that reads it.
#
# Kept in the workbook globals (xlrd's parse_globals, formatting_info=False):
_GLOBALS_KEPT = frozenset(
    {
        _BIFF_EOF,  # ends the globals
        _BIFF_BOUNDSHEET,  # a worksheet's name, place and offset (charts are switched off)
        _BIFF_SST,  # the shared strings, with the CONTINUE records right behind it
        0x0042,  # CODEPAGE: how BIFF5 byte strings decode
        0x0022,  # DATEMODE: the 1900 or the 1904 date system
        _BIFF_XF,  # which number format a cell has: a date is a number with a date format
        _BIFF_FORMAT,  # the number format strings that tell which XFs are dates
    }
)
# Kept in a worksheet (xlrd's Sheet.read): the records it stores as a cell, and the EOF.
_SHEET_KEPT = frozenset(
    {
        _BIFF_EOF,  # ends the sheet
        0x0203,  # NUMBER
        0x027E,  # RK: a number in 30 bits
        _BIFF_MULRK,  # a run of RK numbers in one row
        0x00FD,  # LABELSST: text from the shared strings
        _BIFF_LABEL,  # text in the record itself (BIFF5, and some BIFF8 writers)
        0x0205,  # BOOLERR: a boolean or an error value
        *_BIFF_FORMULAS,  # FORMULA (BIFF5-8, and the BIFF3/4 opcodes xlrd accepts): its result
    }
)
# Kept only where xlrd reads them as part of a formula's text result: one SHRFMLA, ARRAY
# or TABLEOP may sit between the FORMULA and its STRING record, and the STRING may go on
# in CONTINUE records. RSTRING (text with rich-text runs) is rewritten to LABEL: the same
# text, without the list of runs xlrd would keep (16 times the record's size).
_FORMULA_INTERLUDE = frozenset({0x04BC, 0x0221, 0x0236, 0x0037, 0x0021, 0x0036})
# Records xlrd stores as a cell: the cell budget counts them. BLANK and MULBLANK are
# switched off (xlrd skips them without formatting_info anyway).
_BIFF_CELLS = (_SHEET_KEPT - {_BIFF_EOF, _BIFF_MULRK}) | {_BIFF_RSTRING}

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


def _next_record(data: bytes, pos: int) -> tuple[int, int]:
    """(opcode, offset of the record after it) of the BIFF record at ``pos``.

    A stream that ends before a record does, or before an EOF that should come, is
    refused: xlrd would read on into nothing or into another substream.
    """
    if pos + 4 > len(data):
        raise LegacyCorrupt("workbook stream ends before an EOF record")
    record, length = struct.unpack_from("<HH", data, pos)
    following = pos + 4 + length
    if following > len(data):
        raise LegacyCorrupt("a record runs past the end of the workbook stream")
    return record, following


def _switch_off(out: bytearray, pos: int) -> None:
    """Give the record at ``pos`` an opcode xlrd skips."""
    struct.pack_into("<H", out, pos, _BIFF_IGNORED)


def _walk_globals(data: bytes, out: bytearray, deadline: _Deadline) -> tuple[list[int], int]:
    """Walk the workbook globals as xlrd's ``parse_globals`` does: up to the first EOF.

    Refuses old BIFF versions and encryption (xlrd does not tell those from damage),
    checks the shared string table and counts the format records, and switches off in
    ``out`` every record outside ``_GLOBALS_KEPT``. Returns the stream offsets of the
    worksheets (charts and macro sheets are not read) and the offset after the EOF.
    """
    if len(data) < 8:
        raise LegacyCorrupt("workbook stream is too short")
    opcode, length = struct.unpack_from("<HH", data, 0)
    if opcode in _BIFF_OLD_BOFS:
        raise LegacyUnsupported("biff-too-old")
    if opcode != _BIFF_BOF or length < 4 or 4 + length > len(data):
        raise LegacyCorrupt("workbook stream does not start with a BOF record")
    if _u16(data, 4) < _BIFF5:
        raise LegacyUnsupported("biff-too-old")
    biff8 = _u16(data, 4) == _BIFF8  # xlrd takes the workbook's version from this BOF only
    pos = 4 + length
    sheets: list[int] = []
    formats = {_BIFF_XF: 0, _BIFF_FORMAT: 0}
    steps = 0
    while True:
        steps += 1
        if steps % 4096 == 0:
            deadline.check()
        record, following = _next_record(data, pos)
        if record == _BIFF_FILEPASS:
            raise LegacyUnsupported("encrypted")
        if record == _BIFF_EOF:
            return sheets, following
        if record == _BIFF_SST:
            following = _check_sst(data, pos, deadline)
        elif record == _BIFF_BOUNDSHEET:
            if following - pos < 10:
                raise LegacyCorrupt("truncated sheet record in the workbook globals")
            offset, _visibility, kind = struct.unpack_from("<iBB", data, pos + 4)
            if kind == 0:
                sheets.append(offset)
            else:
                _switch_off(out, pos)  # a chart, macro sheet or module: xlrd never reads it
        elif record in formats:
            formats[record] += 1
            if formats[record] > XLS_MAX_FORMATS:
                raise LegacyCorrupt(f"workbook holds more than {XLS_MAX_FORMATS} format records")
            if record == _BIFF_FORMAT:
                _check_format(data, pos, following, biff8)
        elif record not in _GLOBALS_KEPT:
            _switch_off(out, pos)
        pos = following


def _check_format(data: bytes, pos: int, following: int, biff8: bool) -> None:
    """Refuse a FORMAT record at ``pos`` whose format string is longer than
    ``XLS_MAX_FORMAT_CHARS``, read as xlrd's ``handle_format`` reads it.

    After the 2-byte format index comes the string: in BIFF8 with a 16-bit character count
    (then an options byte, an optional rich-text count and phonetic size, the characters),
    in BIFF5/7 with an 8-bit count. A record longer than the longest format allowed, its
    optional header fields included, is refused as well.
    """
    length = following - pos - 4
    if biff8:
        chars = _u16(data, pos + 6) if length >= 4 else 0
        longest = 2 + 2 + 1 + 2 + 4 + 2 * XLS_MAX_FORMAT_CHARS
    else:
        chars = data[pos + 6] if length >= 3 else 0
        longest = 2 + 1 + XLS_MAX_FORMAT_CHARS
    if chars > XLS_MAX_FORMAT_CHARS or length > longest:
        raise LegacyCorrupt(f"a number format is longer than {XLS_MAX_FORMAT_CHARS} characters")


def _check_sst(data: bytes, pos: int, deadline: _Deadline) -> int:
    """Check the shared string table at ``pos`` as xlrd's ``unpack_SST_table`` reads it.

    The table is the SST record and the CONTINUE records right behind it. A string count
    that is negative or above what the bytes can hold (a string takes 3 bytes at least) is
    refused. Then the strings are walked the way xlrd walks them, without decoding them:
    a negative phonetic size would send xlrd back over the same bytes for every string
    still to come, and strings that run past the table would make it read the last record
    again (with ``python -O``, which skips xlrd's assert). Both are refused, so xlrd reads
    every byte of the table once. Returns the offset after the table.
    """
    size = len(data)
    first_end = pos + 4 + _u16(data, pos + 2)
    if first_end - pos - 4 < 8:
        raise LegacyCorrupt("shared string table is truncated")
    end = first_end
    total = first_end - pos - 12  # string bytes: everything after the 8-byte header
    while end + 4 <= size and _u16(data, end) == _BIFF_CONTINUE:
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
    all_runs = 0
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
            all_runs += runs
            if all_runs > XLS_MAX_SST_RUNS:
                raise LegacyCorrupt(
                    f"shared strings hold more than {XLS_MAX_SST_RUNS} formatting runs"
                )
        if options & 0x04:  # phonetic text: its size in bytes
            if at + 4 > part_end:
                raise LegacyCorrupt("a shared string header is cut off")
            phonetic = struct.unpack_from("<i", data, at)[0]
            at += 4
            if phonetic < 0:
                raise LegacyCorrupt("a shared string has a negative phonetic size")
        got = 0
        while True:  # the characters, possibly continued in the next records
            width = 2 if options & 0x01 else 1
            avail = min((part_end - at) // width, chars - got)
            at += avail * width
            got += avail
            if got == chars:
                break
            at, part_end = next_part(part_end)
            if at == part_end:
                raise LegacyCorrupt("an empty record continues a shared string")
            options = data[at]  # a continued string restates its width
            at += 1
        while runs:  # 4 bytes per formatting run, possibly in the next records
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


def _walk_sheet(data: bytes, start: int, out: bytearray, deadline: _Deadline) -> tuple[int, int]:
    """Walk the worksheet at ``start`` (its BOF is checked) as xlrd's ``Sheet.read`` does.

    Switches off in ``out`` every record outside ``_SHEET_KEPT`` (an embedded chart whole,
    BOF to EOF), keeps the records xlrd reads as a formula's text result, and rewrites
    RSTRING to LABEL. Returns (offset after the closing EOF, cells xlrd would allocate).
    """
    pos = start + 4 + _u16(data, start + 2)
    widest: dict[int, int] = {}  # row -> its last column
    text_result = 0  # 1: a FORMULA wants its STRING, 2: so does the interlude, 3: in STRING
    steps = 0
    while True:
        steps += 1
        if steps % 4096 == 0:
            deadline.check()
        record, following = _next_record(data, pos)
        if text_result == 3 and record == _BIFF_CONTINUE:
            pos = following  # the STRING goes on: xlrd reads it (and ignores the rest)
            continue
        if text_result in (1, 2):
            if record == _BIFF_STRING:
                text_result = 3
            elif text_result == 1 and record in _FORMULA_INTERLUDE:
                text_result = 2
            else:
                raise LegacyCorrupt("a formula's text result is missing")
            pos = following
            continue
        text_result = 0
        if record == _BIFF_EOF:
            return following, _padded_cells(widest)
        if record in _BIFF_BOFS:  # an embedded chart: xlrd skips to the first EOF
            _switch_off(out, pos)
            pos = following
            while True:
                steps += 1
                if steps % 4096 == 0:
                    deadline.check()
                inner, following = _next_record(data, pos)
                _switch_off(out, pos)
                pos = following
                if inner == _BIFF_EOF:
                    break
            continue
        if record in _BIFF_CELLS or record == _BIFF_MULRK:
            length = following - pos - 4
            if (record in _BIFF_CELLS and length >= 4) or length >= 6:
                row, col = struct.unpack_from("<HH", data, pos + 4)
                if record == _BIFF_MULRK:
                    col = _u16(data, following - 2)  # the last column of the run
                if col > _BIFF_MAX_COL:
                    raise LegacyCorrupt("a cell lies beyond the last column of the sheet")
                if col > widest.get(row, -1):
                    widest[row] = col
            if record == _BIFF_RSTRING:
                struct.pack_into("<H", out, pos, _BIFF_LABEL)
            elif (
                record in _BIFF_FORMULAS
                and length >= 16
                and data[pos + 16 : pos + 18] == b"\xff\xff"  # the result is not a number
                and data[pos + 10] == 0  # but text, in the records that follow
            ):
                text_result = 1
        else:
            _switch_off(out, pos)
        pos = following


def _padded_cells(widest: dict[int, int]) -> int:
    """Cells xlrd allocates for rows whose last cell is at ``widest``: every row up to the
    last one exists, and each is padded out to its own last column."""
    if not widest:
        return 0
    return sum(widest.values()) + len(widest) + (max(widest) + 1 - len(widest))


def _prepare_stream(data: bytes, deadline: _Deadline) -> bytes:
    """The workbook stream as xlrd gets it: only the records the cell text needs.

    Walks the globals and every worksheet substream (the offsets come from the globals and
    are bounds checked here, not trusted), refuses a sheet that would take more than
    ``XLS_MAX_SHEET_CELLS`` cells, and returns a copy in which every other record carries
    an opcode xlrd skips. Worksheets must not overlap each other or the globals: xlrd would
    read the same bytes more than once, and a record that one walk switches off could sit
    inside a record another walk checked.
    """
    out = bytearray(data)
    sheets, end_of_previous = _walk_globals(data, out, deadline)
    for start in sorted(sheets):
        if start < 0 or start + 4 > len(data):
            raise LegacyCorrupt("a worksheet offset lies outside the workbook stream")
        if start < end_of_previous:
            raise LegacyCorrupt("worksheets overlap each other or the workbook globals")
        opcode, length = struct.unpack_from("<HH", data, start)
        if (
            opcode not in _BIFF_BOFS
            or not 4 <= length <= 20
            or start + 4 + length > len(data)
            or _u16(data, start + 6) != _BIFF_WORKSHEET
        ):
            raise LegacyCorrupt("a worksheet offset does not point at a worksheet BOF record")
        end_of_previous, cells = _walk_sheet(data, start, out, deadline)
        if cells > XLS_MAX_SHEET_CELLS:
            raise LegacyCorrupt(f"a sheet spans more than {XLS_MAX_SHEET_CELLS} cells")
    return bytes(out)


def _number_text(value: float) -> str:
    """A number the way openpyxl reads it from an .xlsx: whole values without ``.0``."""
    if value == value and abs(value) < 1e15 and value == int(value):
        return str(int(value))
    return str(value)


def _cell_text(ctype: int, value: object, datemode: int) -> str:
    """One cell as ``_read_xlsx_text`` renders the same cell; empty when there is none."""
    if ctype == xlrd.XL_CELL_TEXT:
        return str(value).strip()
    if ctype == xlrd.XL_CELL_NUMBER:
        return _number_text(float(value))  # type: ignore[arg-type]
    if ctype == xlrd.XL_CELL_DATE:
        number = float(value)  # type: ignore[arg-type]
        try:
            moment = xlrd.xldate_as_datetime(number, datemode)
        except (ValueError, OverflowError):
            return _number_text(number)
        return str(moment.time()) if 0 <= number < 1 else str(moment)
    if ctype == xlrd.XL_CELL_BOOLEAN:
        return str(bool(value))
    if ctype == xlrd.XL_CELL_ERROR:
        return str(xlrd.error_text_from_code.get(value, "#N/A"))
    return ""


def _xls_text(stream: bytes, max_rows_per_sheet: int, deadline: _Deadline) -> str:
    """Cells of the BIFF ``stream`` of a workbook, laid out like ``_read_xlsx_text``.

    xlrd gets the bare BIFF stream, not the file: its own compound-file parser follows a
    mini-stream chain with no loop check, so a looping chain would grow memory until the
    process dies. The stream here was read through olefile, which bounds it.
    """
    parts: list[str] = []
    book = None
    with open(os.devnull, "w", encoding="utf-8") as sink:
        try:
            book = xlrd.open_workbook(
                file_contents=stream,
                logfile=sink,
                on_demand=True,
                ragged_rows=True,
                formatting_info=False,
            )
            budget = XLS_MAX_CHARS  # cell characters still to take, over all sheets
            for index in range(book.nsheets):
                deadline.check()
                sheet = book.sheet_by_index(index)
                try:
                    rows: list[str] = []
                    for r_idx in range(sheet.nrows):
                        if r_idx >= max_rows_per_sheet:
                            logger.info("Sheet row cap reached (%d)", max_rows_per_sheet)
                            break
                        if r_idx % 512 == 0:
                            deadline.check()
                        cells: list[str] = []
                        for ctype, value in zip(
                            sheet.row_types(r_idx), sheet.row_values(r_idx), strict=False
                        ):
                            text = _cell_text(ctype, value, book.datemode)
                            if len(text) > budget:  # checked before the cell is taken
                                text = text[:budget]
                            budget -= len(text)
                            if text:
                                cells.append(text)
                            if not budget:
                                break
                        if cells:
                            rows.append(" | ".join(cells))
                        if not budget:
                            break
                    if rows:
                        parts.append(f"[sheet: {sheet.name}]\n" + "\n".join(rows))
                finally:
                    book.unload_sheet(index)
                if not budget:
                    logger.info("Workbook text cut at %d characters", XLS_MAX_CHARS)
                    break
        except (LegacyUnsupported, LegacyCorrupt):
            raise
        except Exception as e:  # xlrd raises XLRDError, CompDocError and, on bad input, worse
            raise LegacyCorrupt(f"damaged workbook ({type(e).__name__})") from e
        finally:
            if book is not None:
                book.release_resources()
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
        prepared = _prepare_stream(stream, deadline)
        del stream
        return _xls_text(prepared, max_rows_per_sheet, deadline)
    except (LegacyUnsupported, LegacyCorrupt, OSError):
        raise
    except Exception as e:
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
