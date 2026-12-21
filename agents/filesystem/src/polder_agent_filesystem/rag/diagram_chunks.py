"""Chunking that keeps a Mermaid diagram in one chunk (#362).

A Markdown source can hold a diagram as text: a fenced ```` ```mermaid ```` block. The paragraph
chunker (:func:`polder_sdk.chunking.chunk_paragraphs`) splits on blank lines, so an
``erDiagram`` with a blank line between its entities, or one longer than ``chunk_max_chars``,
ends up in several chunks. A question about the diagram then retrieves one piece of it, and the
answer misses the entities and relations in the others.

:func:`chunk_text` keeps every closed Mermaid block whole, fences included, so the chunk tells
the model what it is and the chat can draw it again. The text around a block is chunked as
before. A block longer than ``diagram_max_chars`` is chunked like any other text: one chunk that
size would be cut by the embedding model's input window and by the answer's per-source budget
anyway. A text without a Mermaid block gives exactly what ``chunk_paragraphs`` gives, so the
vectors of every other document are reused on a rebuild.

Only a block whose opening fence names ``mermaid`` counts. A Mermaid example inside another
fenced block (a ```` ````markdown ```` block that shows one) stays part of that block, and a
block without a closing fence is ordinary text.
"""

from __future__ import annotations

import re

from polder_sdk.chunking import chunk_paragraphs, pack_chunks

# An opening fence: up to three spaces, three or more backticks or tildes, then the info string.
_FENCE_OPEN = re.compile(r"^ {0,3}(?P<fence>`{3,}|~{3,})(?P<info>[^\n]*)$")


def _is_mermaid(info: str) -> bool:
    """True when a fence's info string names Mermaid as its language (``mermaid``, ``Mermaid``)."""
    words = info.strip().split(maxsplit=1)
    return bool(words) and words[0].lower() == "mermaid"


# A closing fence: indented like an opener (up to three spaces, no tab), then only the fence
# characters and trailing whitespace.
_FENCE_CLOSE = re.compile(r"^ {0,3}(?P<fence>`{3,}|~{3,})[ \t\r]*$")


def _closes(line: str, fence: str) -> bool:
    """True when ``line`` closes a block opened with ``fence`` (CommonMark rules).

    The indent is measured as for the opener: a tab is not up to three spaces, so a
    tab-indented fence is content of the block, not its end.
    """
    match = _FENCE_CLOSE.match(line)
    return match is not None and match["fence"][0] == fence[0] and len(match["fence"]) >= len(fence)


def split_mermaid_blocks(text: str) -> list[tuple[str, bool]]:
    """Cut ``text`` into ``(segment, is_mermaid_block)`` pairs, in order.

    A Mermaid segment is the whole block from its opening to its closing fence line. The other
    segments are the text between blocks, as written. Joining the segments with newlines gives
    ``text`` back.
    """
    lines = text.split("\n")
    segments: list[tuple[str, bool]] = []
    plain: list[str] = []
    i = 0
    while i < len(lines):
        match = _FENCE_OPEN.match(lines[i])
        # A backtick fence cannot have a backtick in its info string (CommonMark).
        if match is None or (match["fence"][0] == "`" and "`" in match["info"]):
            plain.append(lines[i])
            i += 1
            continue
        fence = match["fence"]
        end = next(
            (j for j in range(i + 1, len(lines)) if _closes(lines[j], fence)),
            None,
        )
        if end is None:
            # Not closed: the rest of the text is that block's content; nothing in it is a fence.
            plain.extend(lines[i:])
            break
        block = lines[i : end + 1]
        if _is_mermaid(match["info"]):
            if plain:
                segments.append(("\n".join(plain), False))
                plain = []
            segments.append(("\n".join(block), True))
        else:
            plain.extend(block)
        i = end + 1
    if plain:
        segments.append(("\n".join(plain), False))
    return segments


def chunk_text(
    text: str,
    max_chars: int,
    overlap: int = 0,
    pack_chars: int = 0,
    diagram_max_chars: int = 0,
) -> list[str]:
    """Chunk a document like :func:`polder_sdk.chunking.chunk_paragraphs`, keeping diagrams whole.

    Every closed Mermaid block of at most ``diagram_max_chars`` characters becomes one piece,
    whatever ``max_chars`` says; a longer block, and every block when ``diagram_max_chars`` is
    ``<= 0``, is chunked as ordinary text. ``pack_chars`` then merges consecutive short pieces
    as before: a diagram may share its chunk with the heading above it, but is never split.
    """
    if diagram_max_chars <= 0 or "mermaid" not in (text or "").lower():
        return chunk_paragraphs(text, max_chars, overlap, pack_chars)
    pieces: list[str] = []
    for segment, is_diagram in split_mermaid_blocks(text):
        block = segment.strip()
        if is_diagram and len(block) <= diagram_max_chars:
            pieces.append(block)
        else:
            pieces.extend(chunk_paragraphs(segment, max_chars, overlap))
    return pack_chunks(pieces, pack_chars)
