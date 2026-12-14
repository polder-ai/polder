"""A Mermaid diagram in a Markdown source stays in one chunk (#362)."""

from __future__ import annotations

import numpy as np
import pytest

from polder_agent_filesystem.config import EmbeddingsConfig
from polder_agent_filesystem.rag import embedder as embedder_module
from polder_agent_filesystem.rag.diagram_chunks import chunk_text, split_mermaid_blocks
from polder_agent_filesystem.rag.index_manager import IndexManager
from polder_sdk.chunking import chunk_paragraphs

# A synthetic schema: blank lines between the entities, as people write them.
ER_DIAGRAM = """```mermaid
erDiagram
    CUSTOMER ||--o{ ORDER : places
    ORDER ||--|{ ORDER_LINE : contains
    PRODUCT ||--o{ ORDER_LINE : "ordered in"

    CUSTOMER {
        int id PK
        string name
        string email
    }

    ORDER {
        int id PK
        int customer_id FK
        date placed_on
    }

    ORDER_LINE {
        int order_id FK
        int product_id FK
        int quantity
    }

    PRODUCT {
        int id PK
        string title
        decimal price
    }
```"""

DOC = f"""# Database

The shop keeps four tables.

## Schema

{ER_DIAGRAM}

## Notes

Orders are never deleted."""


def test_a_markdown_er_diagram_is_one_chunk_with_the_whole_block() -> None:
    chunks = chunk_text(DOC, max_chars=200, overlap=0, diagram_max_chars=6000)

    diagram_chunks = [c for c in chunks if "erDiagram" in c]
    assert diagram_chunks == [ER_DIAGRAM]
    assert "# Database" in chunks[0]
    assert chunks[-1] == "Orders are never deleted."
    # The paragraph chunker alone cuts the diagram at its blank lines.
    assert ER_DIAGRAM not in chunk_paragraphs(DOC, 200, 0)


def test_packing_may_add_the_heading_but_never_splits_the_diagram() -> None:
    chunks = chunk_text(DOC, max_chars=200, pack_chars=1200, diagram_max_chars=6000)

    holding = [c for c in chunks if "erDiagram" in c]
    assert len(holding) == 1
    assert ER_DIAGRAM in holding[0]


def test_a_diagram_over_the_cap_is_chunked_as_text() -> None:
    chunks = chunk_text(DOC, max_chars=200, diagram_max_chars=len(ER_DIAGRAM) - 1)

    assert ER_DIAGRAM not in chunks
    assert sum("erDiagram" in c for c in chunks) == 1
    assert any("PRODUCT {" in c and "erDiagram" not in c for c in chunks)


def test_a_cap_of_zero_keeps_the_paragraph_chunker() -> None:
    assert chunk_text(DOC, 200, 0, 0, 0) == chunk_paragraphs(DOC, 200, 0, 0)


@pytest.mark.parametrize(
    "text",
    [
        "First paragraph.\n\nSecond paragraph about mermaid tails.",
        "```python\nprint('mermaid')\n```\n\nAfter the code.",
        "Intro\n\n```mermaid\ngraph TD\n\nA --> B\n",  # not closed: ordinary text
    ],
)
def test_a_text_without_a_closed_diagram_chunks_as_before(text: str) -> None:
    for pack in (0, 1200):
        assert chunk_text(text, 200, 20, pack, 6000) == chunk_paragraphs(text, 200, 20, pack)


def test_a_mermaid_example_inside_another_fence_is_not_a_diagram() -> None:
    text = "````markdown\n```mermaid\ngraph TD\n\nA --> B\n```\n````\n\nAfter."

    assert [is_diagram for _, is_diagram in split_mermaid_blocks(text)] == [False]


def test_tilde_fences_longer_closers_and_the_info_string_are_recognised() -> None:
    text = "Before\n~~~ Mermaid title\ngraph TD\n\nA --> B\n~~~~\nAfter"

    segments = split_mermaid_blocks(text)

    assert segments == [
        ("Before", False),
        ("~~~ Mermaid title\ngraph TD\n\nA --> B\n~~~~", True),
        ("After", False),
    ]
    assert "\n".join(s for s, _ in segments) == text


@pytest.mark.parametrize("indent", ["\t", " \t", "    "])
def test_a_fence_indented_past_three_columns_does_not_close_the_block(indent: str) -> None:
    # CommonMark: a tab is not "up to three spaces", so it is content, as it is for the opener.
    text = f"```mermaid\ngraph TD\n{indent}```\nA --> B\n```\nAfter"

    segments = split_mermaid_blocks(text)

    assert segments == [
        (f"```mermaid\ngraph TD\n{indent}```\nA --> B\n```", True),
        ("After", False),
    ]


def test_a_closing_fence_may_carry_trailing_whitespace_and_a_carriage_return() -> None:
    text = "```mermaid\r\ngraph TD\r\n   ``` \t\r\nAfter"

    assert [is_diagram for _, is_diagram in split_mermaid_blocks(text)] == [True, False]


# --- through the index manager -------------------------------------------------------------


class _FakeModel:
    def get_sentence_embedding_dimension(self) -> int:
        return 8

    def encode(self, texts, **kwargs):
        out = np.ones((len(texts), 8), dtype="float32")
        return out / np.linalg.norm(out, axis=1, keepdims=True)


@pytest.fixture
def fake_model(monkeypatch):
    monkeypatch.setattr(embedder_module, "_shared_models", {})
    monkeypatch.setattr(embedder_module, "_get_shared_model", lambda config: (_FakeModel(), "cpu"))


def test_the_index_stores_the_diagram_as_one_chunk(tmp_path, fake_model) -> None:
    config = EmbeddingsConfig(
        model="fake",
        device="cpu",
        batch_size=4,
        chunk_max_chars=300,
        chunk_overlap_chars=0,
        index_dir=str(tmp_path),
        index_prefix="fsdocs",
    )
    mgr = IndexManager(config, domain="general")

    mgr.add_documents(
        [{"title": "schema.md", "text": DOC, "metadata": {"domain": "general", "relpath": "a"}}]
    )

    stored = [m["chunk"] for m in mgr._metadata]
    assert f"### schema.md\n\n{ER_DIAGRAM}" in stored
