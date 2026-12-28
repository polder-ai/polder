"""Tests for polder_sdk.mermaid_text: the diagram in a code macro of a wiki (#462)."""

from __future__ import annotations

import pytest

from polder_sdk.diagram_chunks import split_mermaid_blocks
from polder_sdk.mermaid_text import mermaid_block

ER = "erDiagram\n    A ||--o{ B : has\n\n\tB }|..|{ C : x_y_z  \n    %% *note* [1]"


@pytest.mark.parametrize("named", [True, False])
def test_the_diagram_is_copied_as_it_is(named: bool) -> None:
    windows = f"\n{ER}\n\n".replace("\n", "\r\n")
    assert mermaid_block(windows, named) == f"```mermaid\n{ER}\n```"


@pytest.mark.parametrize(
    "start",
    [
        "flowchart TD",
        "graph LR;",
        "graph",
        "sequenceDiagram",
        "classDiagram-v2",
        "stateDiagram-v2",
        "gitGraph LR:",
        "gantt",
        "pie showData title Bags sold",
        "C4Context",
        "xychart-beta horizontal",
        "%% a comment\n\n%%{init: {\n  'theme': 'dark'\n}}%%\nflowchart TD",
        "---\ntitle: Orders\n---\nerDiagram",
        "  mindmap %% ideas",
    ],
)
def test_a_diagram_is_known_by_its_first_statement(start: str) -> None:
    assert mermaid_block(f"{start}\n  A --> B") is not None


@pytest.mark.parametrize(
    "code",
    [
        "graph {\n  a -- b\n}",
        "graph G {\n  a -- b\n}",
        "pie = 3",
        "timeline: 2026",
        "Timeline\n10:00 start",
        "block\n  a",
        "select * from flowchart",
        "# about\nflowchart TD",
        "---\nkey: value",
        "%%{init",
        "",
        " \n\n",
    ],
)
def test_other_code_is_no_diagram(code: str) -> None:
    assert mermaid_block(code) is None


def test_a_macro_that_says_mermaid_needs_no_known_start_but_needs_content() -> None:
    assert mermaid_block("newDiagram\n a", named=True) == "```mermaid\nnewDiagram\n a\n```"
    assert mermaid_block(" \n", named=True) is None


def test_backticks_in_the_diagram_cannot_close_the_block() -> None:
    text = 'flowchart TD\n  A["`**bold**`"]\n```\n  B'
    block = mermaid_block(text)
    assert block == f"````mermaid\n{text}\n````"
    assert split_mermaid_blocks(block) == [(block, True)]


def test_a_block_that_has_a_fence_already_is_kept() -> None:
    text = f"The tables:\n\n```mermaid\n{ER}\n```"
    assert mermaid_block(text) == text
    assert mermaid_block(f"```mermaid\n{ER}\n```", named=True) == f"```mermaid\n{ER}\n```"


def test_directives_without_an_end_do_not_make_it_slow() -> None:
    assert mermaid_block("%%{\n" * 200_000) is None
