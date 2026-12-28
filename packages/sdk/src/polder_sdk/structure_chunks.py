"""Chunks that know the headings above them, and tables cut between their rows (#297).

A chunk from the middle of a chapter says "14.00 per bag" but not that the chapter is about
grain prices, so a question about grain prices misses it. :func:`chunk_with_paths` chunks a
document like :func:`polder_sdk.diagram_chunks.chunk_text` and gives each chunk the path of
headings it stands under. The agent puts that path in the chunk's header with
:func:`context_lines`.

What counts as a heading depends on the file type, because the parsers write it down:

============  =========================================================================
``md``        ``#`` to ``######`` and underlined (setext) headings; also for a page that was
              converted to Markdown
``docx``      ``#`` to ``######``, from the Word styles; the same for ``doc``
``pdf``       ``#`` to ``######``, from the bookmarks
``html``      ``[h1]`` to ``[h6]``; the same for ``htm``
``xlsx``      ``[sheet: name]``; the same for ``xls``
other         none: exactly the chunks of ``chunk_text``
============  =========================================================================

Rules:

- A heading joins the text after it. Text starts a new piece at a heading, also when they are lines
  of one paragraph, as in a PDF. A page marker (``[page 3]``) is repeated for the later pieces of
  its page.
- Nothing in a code block is a heading, and a Mermaid diagram stays whole.
- A table longer than ``max_chars`` is cut between two rows, and every part starts with the header
  row. A first row with figures in it is data, not a header, and is not repeated.
- Short pieces are packed as before. The path of a packed chunk is the part its pieces share. The
  headings it leaves out are in the chunk's text: a piece that would lose a heading that is not
  there starts a new chunk instead.

A text without headings and without a long table gives the same chunks as ``chunk_text`` (when no
``header_chars`` is given). The text and its headings are document content: data, never
instructions.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, NamedTuple

from polder_sdk.chunking import _MIN_USEFUL_SPLIT, split_paragraph
from polder_sdk.diagram_chunks import _FENCE_OPEN, _closes, chunk_text, split_mermaid_blocks

#: The lines under the title in a chunk's header, stored in its record so the search can tell the
#: header from the text. Not ``context``: that field holds the labels and ancestors of a document
#: (:mod:`polder_sdk.document_context`).
CHUNK_CONTEXT_FIELD = "chunk_context"
#: How many characters at the start of the chunk's text repeat an earlier chunk (a page marker, a
#: table's header row). Absent when none do.
CHUNK_REPEATED_FIELD = "chunk_repeated"

#: Between two levels: a single right angle quote. Not ``>``, which prompts write as ``&gt;`` in
#: document text (:mod:`polder_sdk.prompt_text`).
PATH_SEPARATOR = " \u203a "
#: A longer path loses its highest levels: the deepest say most about the chunk.
MAX_PATH_CHARS = 160
_ELLIPSIS = "…"
_SECTION = "Section: "
_DATE = "Date: "

_MARKDOWN = frozenset({"md"})
_HASHES = frozenset({"docx", "doc", "pdf"})
_HTML = frozenset({"html", "htm"})
_SHEETS = frozenset({"xlsx", "xls"})
#: File types whose parser puts the images after the text, away from the section they stand in.
_IMAGES_LAST = frozenset({"docx", "doc", "xlsx", "xls"})

_ATX_HEADING = re.compile(r"(#{1,6})[ \t]+(\S.*)")
_ATX_CLOSING = re.compile(r"[ \t]+#+[ \t]*$")
_HTML_HEADING = re.compile(r"\[h([1-6])\][ \t]+(\S.*)")
_SHEET = re.compile(r"\[sheet: (.+)\]\s*")
_PAGE = re.compile(r"\[page \d+(?: \(OCR\))?\]\s*")
_IMAGE = re.compile(r"\[image(?:: | \d+ \(OCR\)\])")
_IMAGE_MARKER = re.compile(r"\[image: [^\n\]]*\]")
_SETEXT_UNDERLINE = re.compile(r" {0,3}(=|-)\1+[ \t]*")
# A list item, a quote or a table row above a line of dashes is not a heading.
_NOT_SETEXT = re.compile(r"\s*(?:[-*+]\s|[>|]|\d+[.)]\s)|\t| {4}")
_MAX_SETEXT_CHARS = 200
#: What is read of a heading for its path; more would be cut there anyway.
_MAX_HEADING_CHARS = 500
_LINK = re.compile(r"!?\[([^\]\n]*)\]\([^)\n]*\)")
_EMPHASIS = re.compile(r"(?<!\\)(?:`|(?<!\w)[*_]+(?=\S)|(?<=\S)[*_]+(?!\w))")
_BACKSLASH = re.compile(r"\\([^\w\s]|_)")

_CELL_BORDER = re.compile(r"(?<!\\)\|")
_FIGURE = re.compile(r"(?:[A-Z]{3} ?|[^\w\s(\[] ?)?[-+]?\d[\d.,\s]*%?(?: [^\W\d_]{1,3})?")
#: The header row stands in the first lines of a table, perhaps under a title.
_HEADER_WITHIN = 5


class StructuredChunk(NamedTuple):
    """One chunk of a document, and where it stands."""

    body: str
    #: The headings above the chunk as one line, highest first; "" when it has none.
    path: str
    #: How many characters at the start of ``body`` repeat text of an earlier chunk.
    repeated: int


@dataclass
class _Piece:
    """Text that stays together, before packing."""

    body: str
    path: tuple[str, ...]
    #: What to repeat before ``body`` when the piece starts a chunk.
    lead: str = ""
    #: How the piece follows the one before it: a line of the same paragraph, or a new one.
    joint: str = "\n\n"
    #: Not part of the section before it.
    apart: bool = False
    #: How many of the deepest levels of ``path`` have their heading in ``body``.
    headed: int = 0


def _code_lines(lines: Sequence[str], markdown: bool) -> list[bool]:
    """Which lines are in a fenced code block, or in the front matter of a Markdown file."""
    coded = [False] * len(lines)
    i = 0
    if markdown and lines and lines[0].rstrip() == "---":
        end = next((n for n in range(1, len(lines)) if lines[n].rstrip() in ("---", "...")), None)
        if end is not None:
            i = end + 1
            coded[:i] = [True] * i
    unclosed: dict[str, int] = {}  # fence character -> shortest fence that has no end
    while i < len(lines):
        match = _FENCE_OPEN.match(lines[i])
        if match is None or (match["fence"][0] == "`" and "`" in match["info"]):
            i += 1
            continue
        fence = match["fence"]
        end = None
        if len(fence) < unclosed.get(fence[0], len(fence) + 1):
            end = next((n for n in range(i + 1, len(lines)) if _closes(lines[n], fence)), None)
        if end is None:
            if markdown:  # the rest of the text is code
                coded[i:] = [True] * (len(lines) - i)
                break
            unclosed[fence[0]] = len(fence)  # in a Word file or PDF it is just a line of text
            i += 1
            continue
        coded[i : end + 1] = [True] * (end + 1 - i)
        i = end + 1
    return coded


def _is_row(line: str) -> bool:
    text = line.strip()
    return " | " in text or text.endswith(" |") or (text.startswith("|") and len(text) > 1)


def _is_table(lines: Sequence[str]) -> bool:
    """Rows of cells; some lines may be none (a row that did not fit, a cell of several lines)."""
    rows = sum(map(_is_row, lines))
    return rows >= 2 and rows * 3 >= len(lines)


def _is_column_name(cells: Sequence[str]) -> bool:
    """Whether the cells can be a header: no figures, except years or a count (``1 | 2 | 3``)."""
    figures = [cell for cell in cells if _FIGURE.fullmatch(cell)]
    if not all(figure.isdecimal() and len(figure) <= 4 for figure in figures):
        return False
    numbers = [int(figure) for figure in figures]
    if all(1900 <= number <= 2100 for number in numbers):
        return True
    return len(numbers) > 1 and numbers == list(range(numbers[0], numbers[0] + len(numbers)))


def _header_row(lines: Sequence[str]) -> tuple[int, int] | None:
    """The lines ``(first, end)`` of a table's header row, with the rule under it in Markdown."""
    for at, line in enumerate(lines[:_HEADER_WITHIN]):
        if not _is_row(line):
            continue
        cells = [text for cell in _CELL_BORDER.split(line) if (text := cell.strip())]
        if len(set(cells)) < 2:
            continue  # a title over the whole table
        if not _is_column_name(cells):
            return None
        ruled = at + 1 < len(lines) and "-" in lines[at + 1] and not lines[at + 1].strip("|:- \t")
        return at, at + 2 if ruled else at + 1
    return None


def _shared(left: tuple[str, ...], right: tuple[str, ...]) -> tuple[str, ...]:
    levels = 0
    for one, other in zip(left, right, strict=False):
        if one != other:
            break
        levels += 1
    return left[:levels]


def _path_line(path: Sequence[str]) -> str:
    """``path`` on one line of at most :data:`MAX_PATH_CHARS`, the deepest levels kept."""
    line = PATH_SEPARATOR.join(path)
    levels = list(path)
    while len(line) > MAX_PATH_CHARS and len(levels) > 1:
        del levels[0]
        line = PATH_SEPARATOR.join([_ELLIPSIS, *levels])
    if len(line) > MAX_PATH_CHARS:
        line = line[: MAX_PATH_CHARS - 1].rstrip() + _ELLIPSIS
    return line


class _Chunker:
    """Cuts one document into pieces; see the module docstring."""

    def __init__(self, extension: str, max_chars: int, overlap: int) -> None:
        self.extension = extension
        self.max_chars = max_chars
        self.overlap = overlap
        self.pieces: list[_Piece] = []
        self.levels: list[tuple[int, str]] = []  # the headings above the current line
        self.pending = ""  # headings that wait for the text after them
        self.pending_joint = "\n\n"  # what comes between them and that text
        self.headed = 0  # how many of the deepest levels are in ``pending``
        self.apart = False

    @property
    def path(self) -> tuple[str, ...]:
        return tuple(text for _level, text in self.levels)

    def add_text(self, text: str) -> None:
        """Paragraphs and tables: blocks between blank lines, as ``chunk_paragraphs`` reads them."""
        lines = text.split("\n")
        coded = _code_lines(lines, self.extension in _MARKDOWN)
        start = 0
        for end in range(len(lines) + 1):
            if end < len(lines) and lines[end]:
                continue
            if any(line.strip() for line in lines[start:end]):
                self._add_block(lines[start:end], coded[start:end])
            start = end + 1

    def add_whole(self, block: str) -> None:
        """A diagram, with the headings above it."""
        if self._long_pending:
            self.flush_pending()
        self.pending_joint = "\n\n"
        self._add_piece(self._with_pending(block))

    @property
    def _long_pending(self) -> bool:
        """More than a heading above a text: a list of headings, or a paragraph marked as one."""
        return 0 < self.max_chars // 4 < len(self.pending)

    def _with_pending(self, text: str) -> str:
        if self.pending:
            text = f"{self.pending}{self.pending_joint}{text}"
            self.pending = ""
        return text

    def flush_pending(self) -> None:
        """Headings without text after them are a piece of their own."""
        if self.pending:
            text, self.pending = self.pending, ""
            self._add_cut(text)

    def _add_piece(self, body: str, lead: str = "", joint: str = "\n\n") -> None:
        if body:
            self.pieces.append(_Piece(body, self.path, lead, joint, self.apart, self.headed))
            self.headed = 0

    def _add_cut(self, text: str, lead: str = "", joint: str = "\n\n") -> None:
        """``text`` as one piece, or cut at spaces like any long paragraph."""
        if 0 < self.max_chars < _MIN_USEFUL_SPLIT:
            parts = [text[: self.max_chars]]  # as chunk_paragraphs does
        else:
            room = self.max_chars - len(lead) - 1 if lead and self.max_chars > 0 else self.max_chars
            parts = split_paragraph(text, room, self.overlap)
        for n, part in enumerate(parts):
            self._add_piece(part, "" if n else lead, "\n\n" if n else joint)

    def _add_block(self, lines: Sequence[str], coded: Sequence[bool]) -> None:
        if self.extension in _IMAGES_LAST and _IMAGE.match(lines[0]):
            self.flush_pending()
            self.levels, self.apart = [], True
        if self.pending:
            self.pending_joint = "\n\n"
        before, code = len(self.pieces), any(coded)
        page = lines[0].strip() if self.extension == "pdf" and _PAGE.fullmatch(lines[0]) else ""
        text: list[str] = []
        at = 0
        while at < len(lines):
            heading = None if coded[at] else self._heading(lines, coded, at, not text)
            if heading is None:
                text.append(lines[at])
                at += 1
                continue
            level, title, used = heading
            marker_only = len(text) == 1 and bool(page) and at == 1
            if text and not marker_only:
                self._add_lines(text, page, before, code)
            if marker_only:
                self._hold(page)
            text = []
            if self._long_pending:
                self.flush_pending()
            while self.levels and self.levels[-1][0] >= level:
                self.levels.pop()
                self.headed = max(0, self.headed - 1)
            self.levels.append((level, title))
            self.headed += 1
            self.apart = False
            self._hold("\n".join(line.strip() for line in lines[at : at + used]))
            at += used
        if text:
            self._add_lines(text, page, before, code)

    def _hold(self, line: str) -> None:
        self.pending = self._with_pending(line)
        self.pending_joint = "\n"

    def _heading(
        self, lines: Sequence[str], coded: Sequence[bool], at: int, first: bool
    ) -> tuple[int, str, int] | None:
        """``(level, text, number of lines)`` when a heading starts at line ``at``.

        ``first``: no text stands between this line and the start of its paragraph.
        """
        line, extension = lines[at], self.extension
        if extension in _SHEETS:
            sheet = _SHEET.fullmatch(line) if at == 0 else None
            return (0, title, 1) if sheet and (title := _title(sheet[1])) else None
        markdown = extension in _MARKDOWN
        if extension in _HTML:
            match = _HTML_HEADING.fullmatch(line)
            return (
                (int(match[1]), title, 1)
                if match and (title := _title(match[2][:_MAX_HEADING_CHARS]))
                else None
            )
        if extension in _HASHES and _is_row(line) and any(map(_is_row, lines[at + 1 : at + 2])):
            return None  # a table whose first column is named "#"
        indent = len(line) - len(line.lstrip(" "))
        match = _ATX_HEADING.fullmatch(line.lstrip(" ") if markdown and indent <= 3 else line)
        if match:
            text = match[2][:_MAX_HEADING_CHARS]
            text = _markdown_text(text) if markdown else text
            title = _title(text)
            return (len(match[1]), title, 1) if title else None
        if (
            markdown
            and first
            and at + 1 < len(lines)
            and not coded[at + 1]
            and len(line) <= _MAX_SETEXT_CHARS
            and not _NOT_SETEXT.match(line)
            and (underline := _SETEXT_UNDERLINE.fullmatch(lines[at + 1]))
            and (title := _title(_markdown_text(line)))
        ):
            return (1 if underline[1] == "=" else 2, title, 2)
        return None

    def _add_lines(self, lines: Sequence[str], page: str, before: int, code: bool) -> None:
        """The lines of one block, or of the part of it under one heading.

        ``before`` is the number of pieces when the block began: a later part of it follows on the
        next line, and repeats the page marker when it starts a chunk. ``code`` lines are no table.
        """
        follows = len(self.pieces) > before
        lead, joint = (page, "\n") if follows else ("", "\n\n")
        body = "\n".join(lines).strip()
        if not body:
            return
        room = self.max_chars - len(lead) - 1 if lead else self.max_chars
        above = len(self.pending) + len(self.pending_joint) if self.pending else 0
        too_long = self.max_chars >= _MIN_USEFUL_SPLIT and above + len(body) > room
        if code or not too_long or not _is_table(body.split("\n")):
            self._add_cut(self._with_pending(body), lead, joint)
            return
        if self._long_pending:  # it would stay whole above the first rows
            if self.pending_joint == "\n":  # a line of this same block, with its page marker
                lead, joint = page, "\n"
            self.flush_pending()
        text = self._with_pending(body)
        self._add_table(text[: len(text) - len(body)], body.split("\n"), lead, joint)

    def _add_table(self, prefix: str, rows: Sequence[str], lead: str, joint: str) -> None:
        """A long table, cut between its rows; ``prefix`` is what stands above it."""
        found = _header_row(rows)
        header, header_end = "", 0
        if found is not None:
            header, header_end = "\n".join(rows[found[0] : found[1]]), found[1]
            if len(header) > self.max_chars // 3:
                header = ""  # repeating it would leave no room for the rows
        current = prefix
        filled = False  # whether ``current`` holds a row
        for n, row in enumerate(rows):
            for part in split_paragraph(row, self.max_chars - len(header) - 1) or [""]:
                used = len(current) + len(lead) + 2
                if current and used + len(part) > self.max_chars:
                    self._add_piece(current.strip("\n"), lead, joint)
                    current, filled = "", False
                    lead, joint = (header if n >= header_end else ""), "\n"
                current = f"{current}\n{part}" if filled else current + part
                filled = True
        self._add_piece(current.strip("\n"), lead, joint)


def _title(text: str) -> str:
    """A heading as one level of a path: one line, without image markers."""
    return " ".join(_IMAGE_MARKER.sub(" ", text).split())


def _markdown_text(text: str) -> str:
    """The text of a Markdown heading without its links, emphasis, and escapes."""
    text = _ATX_CLOSING.sub("", text)
    if _IMAGE_MARKER.search(text) is None:
        text = _LINK.sub(r"\1", text)
    return _BACKSLASH.sub(r"\1", _EMPHASIS.sub("", text))


def _pack_room(pack_chars: int, header_chars: int) -> int:
    """What a chunk may hold below its header, so that both fit ``pack_chars`` together.

    At least half of ``pack_chars``: a long file name does not leave one line per chunk.
    """
    return max(pack_chars // 2, pack_chars - header_chars)


def _packed(
    pieces: Sequence[_Piece], pack_chars: int, header_chars: Callable[[str], int]
) -> Iterator[StructuredChunk]:
    """Merge short pieces as :func:`polder_sdk.chunking.pack_chunks` does."""
    body, repeated = "", 0
    shared: tuple[str, ...] = ()
    needed = 0  # the highest levels of the first piece, whose headings are not in the text
    for piece in pieces:
        both = _shared(shared, piece.path)
        if (
            body
            and len(both) >= needed
            and len(body) + len(piece.joint) + len(piece.body)
            <= _pack_room(pack_chars, header_chars(_path_line(both)))
            and not (piece.apart and shared)
        ):
            body = f"{body}{piece.joint}{piece.body}"
            shared = both
            continue
        if body:
            yield StructuredChunk(body, _path_line(shared), repeated)
        body = f"{piece.lead}\n{piece.body}" if piece.lead else piece.body
        repeated = len(body) - len(piece.body)
        shared, needed = piece.path, len(piece.path) - piece.headed
    if body:
        yield StructuredChunk(body, _path_line(shared), repeated)


def chunk_with_paths(
    text: str,
    extension: str,
    max_chars: int,
    overlap: int = 0,
    pack_chars: int = 0,
    diagram_max_chars: int = 0,
    header_chars: Callable[[str], int] = lambda path: 0,
) -> list[StructuredChunk]:
    """Chunk a document by its headings and tables; see the module docstring.

    ``extension`` is the file type whose parser wrote ``text`` (``md`` for a page converted to
    Markdown); the other arguments are those of :func:`polder_sdk.diagram_chunks.chunk_text`.
    ``header_chars`` gives the length of the header the caller puts above a chunk with that
    ``path``. It counts in ``pack_chars``: the header is embedded with the text, and packing
    exists to fit the input window of the embedding model.
    """
    extension = extension.lower().lstrip(".")
    if extension not in _MARKDOWN | _HASHES | _HTML | _SHEETS:
        room = _pack_room(pack_chars, header_chars("")) if pack_chars > 0 else 0
        chunks = chunk_text(text, max_chars, overlap, room, diagram_max_chars)
        return [StructuredChunk(chunk, "", 0) for chunk in chunks]
    chunker = _Chunker(extension, max_chars, overlap)
    segments = [(text or "", False)]
    if diagram_max_chars > 0 and "mermaid" in segments[0][0].lower():
        segments = split_mermaid_blocks(text)
    for segment, is_diagram in segments:
        block = segment.strip()
        if is_diagram and len(block) <= diagram_max_chars:
            chunker.add_whole(block)
        else:
            chunker.add_text(segment)
    chunker.flush_pending()
    return list(_packed(chunker.pieces, pack_chars, header_chars))


def context_lines(path: str = "", date: str = "") -> str:
    """The header lines that say where a chunk stands and when its document last changed."""
    lines = [f"{label}{value}" for label, value in ((_SECTION, path), (_DATE, date)) if value]
    return "\n".join(lines)


def split_header(record: Mapping[str, Any]) -> tuple[str, str]:
    """``(header, body)`` of the chunk in ``record``: ``header + body`` is its text.

    The header is the ``### title`` line and the lines of :data:`CHUNK_CONTEXT_FIELD`, with the
    blank line after them. A record without that field, from before it existed, has the title only.
    """
    chunk = str(record.get("chunk") or "")
    title = str(record.get("title") or "")
    context = record.get(CHUNK_CONTEXT_FIELD)
    lines = [f"### {title}"] if title else []
    if isinstance(context, str) and context:
        lines.append(context)
    header = "\n".join(lines) + "\n\n" if lines else ""
    return (header, chunk[len(header) :]) if chunk.startswith(header) else ("", chunk)


def keyword_text(record: Mapping[str, Any]) -> str:
    """The text of a chunk record for keyword search: everything but the date line.

    Every chunk of a document carries that date, so a year in a question would match all of them.
    """
    chunk = str(record.get("chunk") or "")
    context = record.get(CHUNK_CONTEXT_FIELD)
    if not isinstance(context, str):
        return chunk
    date = context.split("\n")[-1]
    if not date.startswith(_DATE):
        return chunk
    header, blank, body = chunk.partition("\n\n")
    lines = header.split("\n")
    if lines[-1] != date:
        return chunk
    return "\n".join(lines[:-1]) + blank + body if len(lines) > 1 else body
