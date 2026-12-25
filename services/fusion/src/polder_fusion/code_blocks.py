"""Find the fenced code blocks in an answer, whole or while it is streamed.

The citation functions of :mod:`polder_fusion.citations` leave code alone: ``A[step-1]`` in a
Mermaid block is a node, not a citation. The whole answer and the stream go through the same
line scanner, :class:`CodeSplitter`, so they cannot disagree.

The rules are CommonMark's:

- a block opens with a line of three or more backticks or tildes; a backtick opener has no
  backtick in the rest of its line, so a code span on one line is no block;
- it closes with a line of the same character, at least as many, with only blanks after them and
  at most three columns of indent;
- a block that is never closed runs to the end of the answer, as the web app draws it;
- both fence lines belong to the block.

Two deliberate differences:

- An opener may be indented further, or follow a list marker (``- ```mermaid``), since models put
  blocks in lists. Missing such an opener would do harm: its closer would be read as an opener,
  and every citation after it would be lost. The closer may then be indented further too.
- A line longer than :data:`MAX_FENCE_LINE_LENGTH` is never a fence. That bounds what a stream
  holds back, and keeps the scan linear.

A block inside a blockquote (``> ```mermaid``) is not recognized; both its fence lines carry the
same prefix, so it hides nothing that follows.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from itertools import groupby
from typing import NamedTuple

#: A longer line is never a fence line.
MAX_FENCE_LINE_LENGTH = 200
#: Columns a closing fence may be indented (CommonMark).
_MAX_CLOSE_INDENT = 3

# What may stand before an opening fence: indentation and list markers.
_LIST_PREFIX = r"[ \t]*(?:(?:[-*+]|[0-9]{1,9}[.)])[ \t]+)*"
_OPEN_RE = re.compile(rf"({_LIST_PREFIX})(`{{3,}}(?=[^`\n]*\Z)|~{{3,}})[^\n]*\Z")
# The start of a line that further characters may still turn into an opening fence.
_MAY_OPEN_RE = re.compile(
    rf"{_LIST_PREFIX}"
    r"(?:[-*+]|[0-9]{1,9}[.)]?|`{1,2}|~{1,2}|`{3,}[^`\n]*|~{3,}[^\n]*)?\Z"
)
_CLOSE_RE = re.compile(r"([ \t]*)(`{3,}|~{3,})[ \t\r]*\Z")
# A line with its line break, or the unfinished line at the end.
_LINE_PIECE_RE = re.compile(r"[^\n]*\n|[^\n]+")


class _Fence(NamedTuple):
    """The opening fence of the block being read."""

    char: str
    length: int
    #: The most columns its closing fence may be indented.
    max_close_indent: int


def _width(prefix: str) -> int:
    return len(prefix.expandtabs(4))


class CodeSplitter:
    """Split a streamed answer into prose and fenced code, one piece at a time.

    :meth:`feed` and :meth:`flush` return ``(text, is_code)`` segments; together they are exactly
    the text that went in. Everything is passed on at once, except the start of a prose line that
    may still become an opening fence: that is held back until a character settles it, or, once it
    has three fence characters, until its line break.
    """

    def __init__(self) -> None:
        self._fence: _Fence | None = None
        # The current line so far, until it is settled. In prose it is still held back; in code it
        # was passed on already, and is kept only to recognize the closing fence.
        self._line = ""
        self._settled = False

    def feed(self, piece: str) -> list[tuple[str, bool]]:
        """Add ``piece`` and return the segments that are settled now."""
        segments: list[tuple[str, bool]] = []
        for part in _LINE_PIECE_RE.findall(piece):
            if self._fence is not None:
                segments.append((part, True))
                self._read_code(part, self._fence)
            else:
                segments.extend(self._read_prose(part))
            if part.endswith("\n"):
                self._line = ""
                self._settled = False
        return segments

    def flush(self) -> list[tuple[str, bool]]:
        """Return the line that was held back, at the end of the answer."""
        if self._fence is not None or not self._line:
            return []
        held, self._line = self._line, ""
        return [(held, _OPEN_RE.match(held) is not None)]

    def _read_prose(self, part: str) -> Iterator[tuple[str, bool]]:
        """The segment ``part`` completes, if any; opens the block when its line is a fence."""
        if self._settled:
            yield part, False
            return
        self._line += part
        line = self._line
        if len(line) <= MAX_FENCE_LINE_LENGTH:
            if not line.endswith("\n"):
                if _MAY_OPEN_RE.match(line):
                    return
            elif opener := _OPEN_RE.match(line[:-1]):
                indent = _width(opener[1])
                self._fence = _Fence(
                    char=opener[2][0],
                    length=len(opener[2]),
                    max_close_indent=_MAX_CLOSE_INDENT
                    if indent <= _MAX_CLOSE_INDENT
                    else indent + _MAX_CLOSE_INDENT,
                )
                yield line, True
                return
        self._settled = True
        self._line = ""
        yield line, False

    def _read_code(self, part: str, fence: _Fence) -> None:
        """Close the block when ``part`` completes the closing line of ``fence``."""
        if self._settled:
            return
        self._line += part
        if len(self._line) > MAX_FENCE_LINE_LENGTH:
            self._settled = True
            return
        if not part.endswith("\n"):
            return
        closer = _CLOSE_RE.match(self._line[:-1])
        if (
            closer is not None
            and closer[2][0] == fence.char
            and len(closer[2]) >= fence.length
            and _width(closer[1]) <= fence.max_close_indent
        ):
            self._fence = None


def split_code(text: str) -> list[tuple[str, bool]]:
    """Split ``text`` into alternating ``(segment, is_code)`` pairs, in order."""
    splitter = CodeSplitter()
    segments = [*splitter.feed(text), *splitter.flush()]
    return [
        ("".join(part for part, _ in group), is_code)
        for is_code, group in groupby(segments, key=lambda segment: segment[1])
    ]
