"""Tests for polder_sdk.diagram_chunks: a Mermaid diagram stays in one chunk (#362).

The cases per fence style are in the filesystem agent's tests, which use the same functions.
"""

from __future__ import annotations

from polder_sdk.chunking import chunk_paragraphs
from polder_sdk.diagram_chunks import chunk_text, split_mermaid_blocks

DIAGRAM = "```mermaid\nerDiagram\n  A ||--o{ B : has\n\n  B ||--|| C : is\n```"
TEXT = f"Intro\n\n{DIAGRAM}\n\nOutro"


def test_a_diagram_with_a_blank_line_stays_whole() -> None:
    assert chunk_text(TEXT, 40, diagram_max_chars=6000) == ["Intro", DIAGRAM, "Outro"]


def test_a_diagram_over_the_limit_is_chunked_as_text() -> None:
    plain = chunk_paragraphs(TEXT, 40, 0, 0)
    assert chunk_text(TEXT, 40, diagram_max_chars=10) == plain
    assert chunk_text(TEXT, 40) == plain


def test_the_segments_join_to_the_text() -> None:
    segments = split_mermaid_blocks(TEXT)
    assert [is_diagram for _, is_diagram in segments] == [False, True, False]
    assert "\n".join(segment for segment, _ in segments) == TEXT
