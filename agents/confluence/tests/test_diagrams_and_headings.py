"""Mermaid diagrams and heading paths in the chunks of a Confluence page (#462).

A diagram in a code macro reaches the chunk byte for byte, and a chunk names the headings above
it. A real space export, database, and FAISS index; a fake embedder.
"""

from __future__ import annotations

import html
import zipfile
from pathlib import Path

import numpy as np
import pytest
import yaml

from polder_agent_confluence.cli.rebuild_index import _page_docs
from polder_agent_confluence.config import EmbeddingsConfig, Settings, agent_dir, load_config
from polder_agent_confluence.fetcher.zip_fetcher import ZipFetcher
from polder_agent_confluence.processor.content_extractor import extract_page_text
from polder_agent_confluence.rag import index_manager
from polder_agent_confluence.rag.index_manager import IndexManager
from polder_agent_confluence.storage.database import Database
from polder_sdk.structure_chunks import split_header

# Everything the conversion to Markdown would change: brackets, underscores, stars, "<", blank
# lines, indents, and an arrow that ends a CDATA section in newer Python versions.
DIAGRAM = (
    "flowchart TD\n    A[Order_line *new*] --> B{In stock?}\n\n"
    "    B -->|yes| C[Pick & pack]\n\tB -->|no| D[<b>Back order</b>]  \n    %% end"
)
BLOCK = f"```mermaid\n{DIAGRAM}\n```"


def _macro(
    body: str, language: str = "", name: str = "code", title: str = "", end: str = "]]>"
) -> str:
    parameters = "".join(
        f'<ac:parameter ac:name="{key}">{html.escape(value)}</ac:parameter>'
        for key, value in (("title", title), ("language", language))
        if value
    )
    return (
        f'<ac:structured-macro ac:name="{name}" ac:schema-version="1">{parameters}'
        f"<ac:plain-text-body><![CDATA[{body}{end}</ac:plain-text-body></ac:structured-macro>"
    )


@pytest.mark.parametrize(
    "macro",
    [
        _macro(DIAGRAM, language="mermaid"),
        _macro(DIAGRAM, language="Mermaid", end="]] >"),
        _macro(DIAGRAM, name="mermaid"),
        _macro(DIAGRAM, name="mermaid-macro"),
        _macro(DIAGRAM),
        _macro(DIAGRAM, name="noformat"),
        _macro(DIAGRAM.replace("\n", "\r\n")),
        _macro(DIAGRAM).replace("structured-macro", "macro"),
        f'<ac:structured-macro ac:name="code"><ac:plain-text-body>{html.escape(DIAGRAM)}'
        "</ac:plain-text-body></ac:structured-macro>",
    ],
)
def test_a_diagram_in_a_macro_becomes_a_fenced_block(macro: str) -> None:
    text = extract_page_text(f"<h2>Orders</h2><p>Before</p>{macro}<p>After</p>")

    assert text.split(BLOCK)[0].split() == ["##", "Orders", "Before"]
    assert text.split(BLOCK)[1].split() == ["After"]


def test_a_cdata_end_inside_the_diagram_is_kept() -> None:
    body = "flowchart TD\n  A[[Sub]]> B".replace("]]>", "]]]]><![CDATA[>")
    assert "```mermaid\nflowchart TD\n  A[[Sub]]> B\n```" in extract_page_text(_macro(body))


def test_the_title_of_the_macro_stays() -> None:
    text = extract_page_text(_macro(DIAGRAM, language="mermaid", title="Orders & returns"))
    assert text.startswith("Orders & returns\n")
    assert text.endswith(BLOCK)


@pytest.mark.parametrize(
    ("macro", "block"),
    [
        (_macro("select a_b\n\nfrom t", language="sql"), "```sql\nselect a_b\n\nfrom t\n```"),
        (_macro("# a comment\nls", name="noformat"), "```\n# a comment\nls\n```"),
        (_macro("x\r\n```\ny", end="]] >"), "````\nx\n```\ny\n````"),
        (_macro("x", language="a `b`\nc"), "```\nx\n```"),
        (_macro("x < 1").replace("<![CDATA[x < 1]]>", "x &lt; 1"), "```\nx < 1\n```"),
    ],
)
def test_other_code_becomes_a_fenced_block_with_its_language(macro: str, block: str) -> None:
    page = f"<p>Before</p>{macro}<p>After</p>"
    assert extract_page_text(page) == f"Before\n\n\n{block}\n\n\nAfter"


def test_code_in_a_table_stays_in_its_cell_on_one_line() -> None:
    page = (
        "<table><tr><th>Task</th><th>Command</th></tr><tr><td>restart</td>"
        f"<td>{_macro('# as root' + chr(10) + 'stop | start', language='bash')}</td></tr></table>"
    )
    assert extract_page_text(page).split("\n")[-1] == "| restart | # as root stop \\| start |"


def test_code_in_an_export_does_not_swallow_the_rest_of_the_page() -> None:
    page = f"{_macro('x = 1', end=']] >')}<h2>Next_step</h2><p>After</p>"
    text = extract_page_text(page)
    assert "<" not in text
    assert "\n## Next\\_step\n" in text


def test_a_diagram_in_a_table_or_a_list_starts_at_a_line_start() -> None:
    macro = _macro(DIAGRAM)
    page = (
        f"<table><tr><th>Step</th><th>Flow</th></tr><tr><td>1</td><td>{macro}</td></tr>"
        f"<tr><td>2</td><td>none</td></tr></table><ul><li><p>one</p>{macro}</li></ul>"
        f"<blockquote>{macro}</blockquote>"
    )
    text = extract_page_text(page)
    assert text.count(f"\n{BLOCK}") == 3
    table = text.split(BLOCK)[0].strip().split("\n")
    assert len(table) == 4
    assert all(row.startswith("|") for row in table)
    assert "PolderBlock" not in text


def test_a_page_that_uses_the_placeholder_word_keeps_it() -> None:
    text = extract_page_text(f"<p>PolderBlockN0N</p>{_macro(DIAGRAM)}")
    assert text.startswith("PolderBlockN0N\n")
    assert text.count(BLOCK) == 1


def test_an_image_next_to_a_diagram_gets_its_marker() -> None:
    page = (
        '<ac:image><ri:attachment ri:filename="a_b.png" /></ac:image>'
        f"{_macro(DIAGRAM.replace('Pick', '<img src=a_b.png> Pick'))}"
    )
    text = extract_page_text(page, {"a_b.png": {"media_id": "a" * 64, "file_name": "a_b.png"}})
    assert text.count("[image:") == 1
    assert "C[<img src=a_b.png> Pick & pack]" in text


# --- chunks ----------------------------------------------------------------------------------


class _Embedder:
    dimension = 4

    def embed(self, texts: list[str], **_kwargs: object) -> np.ndarray:
        return np.zeros((len(texts), self.dimension), dtype="float32")


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> EmbeddingsConfig:
    monkeypatch.setattr(index_manager, "get_corpus_embedder", lambda _config: _Embedder())
    return EmbeddingsConfig(index_dir=str(tmp_path / "index"), chunk_max_chars=200)


def _records(config: EmbeddingsConfig, *docs: dict) -> list[dict]:
    mgr = IndexManager(config, "SHOP")
    mgr.rebuild_from(list(docs))
    return mgr._metadata


def _doc(text: str, source: str = "zip", labels: tuple[str, ...] = ()) -> dict:
    return {
        "title": "Prices",
        "text": text,
        "metadata": {"space_key": "SHOP", "page_id": "1", "source": source},
        "_context": {"labels": list(labels), "ancestors": []},
    }


PAGE = extract_page_text(
    "<h1>Zeewolde</h1><p>Opens early.</p><h2>Oil_seeds</h2><p>Olive costs thirty.</p>"
    "<h3>Bulk</h3><p>Ask us.</p>"
)


def test_a_diagram_reaches_its_chunk_byte_for_byte_from_the_export(
    tmp_path: Path, config: EmbeddingsConfig
) -> None:
    page = html.escape(f"<h2>Orders</h2><p>How it goes.</p>{_macro(DIAGRAM, end=']] >')}")
    entities = (
        '<hibernate-generic><object class="Space"><id name="id">1</id>'
        '<property name="key">SHOP</property><property name="name">Shop</property></object>'
        '<object class="BodyContent"><id name="id">9</id>'
        f'<property name="body">{page}</property></object>'
        '<object class="Page"><id name="id">1</id><property name="title">Flow</property>'
        '<property name="contentStatus">current</property><collection name="bodyContents">'
        '<element class="BodyContent"><id name="id">9</id></element></collection></object>'
        "</hibernate-generic>"
    )
    exports = tmp_path / "exports"
    exports.mkdir()
    with zipfile.ZipFile(exports / "Confluence-space-export-SHOP.zip", "w") as zf:
        zf.writestr("entities.xml", entities)
    db = Database(":memory:")
    db.initialize()
    assert ZipFetcher(Settings(), db, exports, media_dir=tmp_path / "media").fetch() == {"SHOP": 1}

    records = _records(config, *_page_docs(db, db.get_pages_with_text_for_space("SHOP")))
    db.close()

    (chunk,) = [record["chunk"] for record in records if "mermaid" in record["chunk"]]
    assert chunk == f"### Flow\nSection: Orders\n\n{BLOCK}"


def test_a_diagram_over_the_limit_is_split(config: EmbeddingsConfig) -> None:
    config.chunk_diagram_max_chars = len(BLOCK) - 1
    assert not any(BLOCK in record["chunk"] for record in _records(config, _doc(BLOCK)))


def test_every_chunk_names_the_headings_above_it(config: EmbeddingsConfig) -> None:
    records = _records(config, _doc(PAGE, labels=("grain",)))

    assert [record["chunk_context"] for record in records] == [
        "Labels: grain\nSection: Zeewolde",
        "Labels: grain\nSection: Zeewolde \u203a Oil_seeds",
        "Labels: grain\nSection: Zeewolde \u203a Oil_seeds \u203a Bulk",
    ]
    for record in records:
        header, body = split_header(record)
        assert header == f"### Prices\n{record['chunk_context']}\n\n"
        assert body
        assert record["context"]["labels"] == ["grain"]


def test_switched_off_the_header_has_title_and_labels_only(config: EmbeddingsConfig) -> None:
    config.chunk_context = False
    records = _records(config, _doc(PAGE, labels=("grain",)))

    assert len(records) == 3
    assert all(r["chunk"].startswith("### Prices\nLabels: grain\n\n") for r in records)


def test_the_header_counts_in_the_size_of_a_packed_chunk(config: EmbeddingsConfig) -> None:
    """Both are embedded, and packing exists to fit the window of the embedding model."""
    config.chunk_pack_chars = 300
    text = "## Oils\n\n" + "\n\n".join("x" * 40 for _ in range(12))
    records = _records(config, _doc(text, labels=("a" * 60,)))

    assert len(records) > 1
    assert all(len(r["chunk"]) <= 300 for r in records)


@pytest.mark.parametrize("source", ["attachment", "local_file", "pdf_export"])
def test_the_text_of_a_file_has_no_headings(config: EmbeddingsConfig, source: str) -> None:
    doc = _doc("# not a heading\n\nBody.", source=source)
    doc["metadata"]["file_name"] = "a.pdf"
    records = _records(config, doc)

    assert [r["chunk"] for r in records] == ["### Prices\n\n# not a heading", "### Prices\n\nBody."]


def test_a_comment_in_a_code_macro_is_no_heading(config: EmbeddingsConfig) -> None:
    code = _macro("cd /srv\n# Restart the server\n\nsystemctl restart x", language="bash")
    text = extract_page_text(f"<h2>Oils</h2><p>Olive.</p>{code}<p>{'Costs thirty. ' * 20}</p>")
    records = _records(config, _doc(text))

    assert len(records) > 2
    assert {record["chunk_context"] for record in records} == {"Section: Oils"}


@pytest.mark.parametrize("level", [1, 2])
@pytest.mark.parametrize("heading", ["2. Prices", "2) Prices", "- Prices", "A"])
def test_a_heading_that_starts_like_a_list_item_or_has_one_letter_counts(
    config: EmbeddingsConfig, level: int, heading: str
) -> None:
    text = extract_page_text(
        f"<h{level}>Oils</h{level}><p>Olive.</p><h{level}>{heading}</h{level}><p>Thirty.</p>"
    )
    records = _records(config, _doc(text))

    assert [r["chunk_context"] for r in records] == ["Section: Oils", f"Section: {heading}"]


def test_a_horizontal_rule_at_the_top_hides_no_headings(config: EmbeddingsConfig) -> None:
    text = extract_page_text("<hr/><h2>Oils</h2><p>Olive.</p><hr/><p>End.</p>")
    assert text.startswith("---\n")
    assert _records(config, _doc(text))[1]["chunk_context"] == "Section: Oils"


def test_the_example_configuration_has_the_settings() -> None:
    path = agent_dir() / "config.example.yaml"
    embeddings = yaml.safe_load(path.read_text(encoding="utf-8"))["embeddings"]
    assert embeddings["chunk_context"] is True
    assert embeddings["chunk_diagram_max_chars"] == EmbeddingsConfig().chunk_diagram_max_chars


def test_a_switch_that_is_not_true_or_false_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text('embeddings:\n  chunk_context: "false"\n', encoding="utf-8")
    with pytest.raises(ValueError, match=r"embeddings\.chunk_context"):
        load_config(path)
