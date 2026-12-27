"""Mermaid diagrams and long paragraphs in the chunks of a Jira issue (#462).

A diagram reaches the chunk byte for byte, and no text of a long paragraph is lost. A real backup
parser, database, and FAISS index; a fake embedder.
"""

from __future__ import annotations

import html
import sqlite3
import time
from pathlib import Path

import numpy as np
import pytest
import yaml

from polder_agent_jira.cli import rebuild_index
from polder_agent_jira.config import EmbeddingsConfig, Settings, agent_dir
from polder_agent_jira.processor.chunker import chunk_text
from polder_agent_jira.processor.content_extractor import compose_issue_document, jira_wiki_to_text
from polder_agent_jira.processor.xml_parser import iter_issues, parse_entities_xml
from polder_agent_jira.rag import index_manager
from polder_agent_jira.rag.index_manager import IndexManager
from polder_agent_jira.storage.database import Database
from polder_sdk.shard_index import shard_paths

# Everything the wiki rewrites would change: brackets, underscores, stars, tags, an image token,
# blank lines, and spaces at the end of a line.
DIAGRAM = (
    "flowchart TD\n    A[Order_line_new *x*] --> B{{In stock}}\n\n\n"
    "    B -->|yes| C[<b>Pick</b> !a.png!]  \n    B -->|no| D[Back order|later]"
)
BLOCK = f"```mermaid\n{DIAGRAM}\n```"


@pytest.mark.parametrize(
    "markup",
    [
        f"{{code:mermaid}}\n{DIAGRAM}\n{{code}}",
        f"{{code:title=Orders|language=Mermaid}}{DIAGRAM}{{code}}",
        f"{{mermaid}}\n{DIAGRAM}\n{{mermaid}}",
        f"{{code}}\n{DIAGRAM}\n{{code}}",
        f"{{noformat}}\n{DIAGRAM}\n{{noformat}}",
        BLOCK,
        f"{{code:mermaid}}\n{DIAGRAM}\n{{code}}".replace("\n", "\r\n"),
    ],
)
def test_a_diagram_is_copied_as_it_is(markup: str) -> None:
    text = jira_wiki_to_text(f"*Before*\n{markup}\n_After_")
    assert text == f"Before\n\n{BLOCK}\n\nAfter"


def test_other_code_is_converted_as_before() -> None:
    markup = "{code:sql}\nselect [a]\n{code}\n{noformat}_x_{noformat}"
    assert jira_wiki_to_text(markup) == "select a\n\nx"


def test_a_block_without_an_end_hides_no_diagram_after_it() -> None:
    markup = f"{{noformat}} left open\n{{code:mermaid}}{DIAGRAM}{{code}}"
    assert jira_wiki_to_text(markup) == f"{{noformat}} left open\n\n{BLOCK}"


def test_a_diagram_between_angle_brackets_is_not_removed_as_a_tag() -> None:
    markup = f"when a < b\n{{code:mermaid}}{DIAGRAM}{{code}}\nand c > d"
    assert jira_wiki_to_text(markup) == f"when a < b\n\n{BLOCK}\n\nand c > d"


def _backup(tmp_path: Path, description: str, comment: str) -> dict:
    path = tmp_path / "entities.xml"
    path.write_text(
        '<entity-engine-xml><Project id="1" key="SHOP" name="Shop"/>'
        '<Issue id="2" key="SHOP-1" project="1" summary="Order flow">'
        f"<description>{html.escape(description)}</description></Issue>"
        '<Action id="3" issue="2" type="comment" author="dev" created="2026-05-01 10:00:00.0">'
        f"<body>{html.escape(comment)}</body></Action></entity-engine-xml>",
        encoding="utf-8",
    )
    (issue,) = iter_issues(parse_entities_xml(path))
    return issue


def test_a_diagram_reaches_its_chunk_from_the_description_and_from_a_comment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    markup = f"{{code:mermaid}}\n{DIAGRAM}\n{{code}}"
    # The comment starts with the diagram: a fence counts at the start of a line only.
    issue = _backup(tmp_path, f"How it goes:\n{markup}", f"{markup}\nBetter?")
    monkeypatch.setattr(index_manager, "get_corpus_embedder", lambda _config: _Embedder())
    mgr = IndexManager(
        EmbeddingsConfig(index_dir=str(tmp_path / "index"), chunk_max_chars=200), "SHOP"
    )
    doc = {
        "issue_key": "SHOP-1",
        "summary": "Order flow",
        "text": compose_issue_document(issue),
        "metadata": {"project_key": "SHOP"},
    }
    mgr.rebuild_from([doc])

    chunks = [record["chunk"] for record in mgr._metadata]
    assert chunks.count(f"### [SHOP-1] Order flow\n\n{BLOCK}") == 2
    assert sum("mermaid" in chunk for chunk in chunks) == 2


def test_a_diagram_over_the_limit_is_split() -> None:
    chunks = chunk_text("SHOP-1", "Flow", BLOCK, 2000, 0, len(BLOCK) - 1)
    assert len(chunks) > 1


def test_a_long_paragraph_keeps_its_tail_and_short_ones_do_not_change() -> None:
    words = " ".join(f"word{i}" for i in range(200))
    chunks = chunk_text("SHOP-1", "Flow", f"Short.\n\n{words}\n\nEnd.", 300, 50)

    prefix = "### [SHOP-1] Flow\n\n"
    assert chunks[0] == f"{prefix}Short."
    assert chunks[-1] == f"{prefix}End."
    assert all(chunk.startswith(prefix) for chunk in chunks)
    assert max(len(chunk) - len(prefix) for chunk in chunks) <= 300
    assert set(words.split()) <= set(" ".join(chunks).split())


class _Embedder:
    dimension = 4

    def __init__(self) -> None:
        self.embedded = 0

    def embed(self, texts: list[str], **_kwargs: object) -> np.ndarray:
        self.embedded += len(texts)
        return np.zeros((len(texts), self.dimension), dtype="float32")


def test_a_shard_of_an_older_release_gets_the_missing_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """0.1.1 (embedding version 1) cut a paragraph off; an ordinary run adds the rest."""
    embedder = _Embedder()
    monkeypatch.setattr(index_manager, "get_corpus_embedder", lambda _config: embedder)
    settings = Settings()
    settings.embeddings = EmbeddingsConfig(index_dir=str(tmp_path / "index"), chunk_max_chars=300)
    db = Database(tmp_path / "agent.db")
    db.initialize()
    words = " ".join(f"word{i}" for i in range(200))
    db.upsert_project("SHOP")
    db.upsert_issue("SHOP", "SHOP-1", "Flow", f"Short.\n\n{words}", extraction_version=4)

    def _old(issue_key: str, summary: str, text: str, max_chars: int, **_kwargs: int) -> list[str]:
        return [f"### [{issue_key}] {summary}\n\n{p[:max_chars]}" for p in text.split("\n\n")]

    with monkeypatch.context() as patch:
        patch.setattr(index_manager, "chunk_text", _old)
        rebuild_index._process_project(db, "SHOP", settings, False)
    conn = sqlite3.connect(tmp_path / "agent.db")
    conn.execute("UPDATE issues SET embedding_version = 1")
    conn.commit()
    conn.close()

    label, vectors, reused, _ = rebuild_index._process_project(db, "SHOP", settings, False)
    db.close()

    assert label == "rebuild"
    assert reused >= 1
    assert vectors > 2
    _, meta_path = shard_paths(settings.embeddings, "SHOP")
    assert "word199" in meta_path.read_text(encoding="utf-8")


def test_the_example_configuration_has_the_setting() -> None:
    path = agent_dir() / "config.example.yaml"
    embeddings = yaml.safe_load(path.read_text(encoding="utf-8"))["embeddings"]
    assert embeddings["chunk_diagram_max_chars"] == EmbeddingsConfig().chunk_diagram_max_chars


@pytest.mark.parametrize("macro", ["code", "panel"])
def test_a_macro_is_replaced_by_its_body(macro: str) -> None:
    text = f"a {{{macro}:title=x|y}}one{{{macro}}} b {{{macro}}}two\nlines{{{macro}}} c"
    assert jira_wiki_to_text(text) == "a one b two\nlines c"
    for unclosed in (f"{{{macro}:title=x}} a", f"{{{macro}: a", f"{{{macro}s}} a {{{macro}}}"):
        assert jira_wiki_to_text(unclosed) == unclosed


@pytest.mark.parametrize("start", ["{code:java}", "{code:", "{panel:title=x}"])
def test_many_macros_without_an_end_do_not_make_the_conversion_slow(start: str) -> None:
    """A quadratic pattern needs minutes for this."""
    text = start * 50_000
    started = time.perf_counter()

    assert jira_wiki_to_text(text) == text
    assert time.perf_counter() - started < 5


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "see [the [wiki|https://example.com/a|b] now",
            "see the [wiki (https://example.com/a|b) now",
        ),
        ("[] [|x] [a|] [note]", "[] |x a| note"),
        ("run {{ls {-l}} or {{a}b}} {{}}", "run ls {-l or {{a}b}} {{}}"),
        ("a <b>bold</b> <> 1 < 2 [x", "a bold <> 1 < 2 [x"),
        ("one \t \ntwo ", "one\ntwo"),
    ],
)
def test_links_tags_and_monospaced_text_become_plain_text(text: str, expected: str) -> None:
    assert jira_wiki_to_text(text) == expected


@pytest.mark.parametrize("part", ["[", "[a|", "[|", "<", "{{", " ", "!a.png! "])
def test_many_unclosed_links_or_tags_do_not_make_the_conversion_slow(part: str) -> None:
    """A quadratic pattern needs minutes for this."""
    started = time.perf_counter()
    jira_wiki_to_text(f"a{part * 100_000}b")
    assert time.perf_counter() - started < 5
