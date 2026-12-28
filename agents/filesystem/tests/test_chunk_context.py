"""Where a chunk stands: heading path, date, and table header in the index and the search (#297)."""

from __future__ import annotations

import json

import pytest
import yaml

from polder_agent_filesystem.config import (
    EmbeddingsConfig,
    ParserExtensionConfig,
    ParsersConfig,
    Settings,
    agent_dir,
    load_config,
)
from polder_agent_filesystem.processor.parser_registry import extract_text
from polder_agent_filesystem.projects.ingest import ingest_project
from polder_agent_filesystem.projects.search import search_project
from polder_agent_filesystem.projects.store import ProjectStore, open_project_db
from polder_agent_filesystem.rag import search as search_mod
from polder_agent_filesystem.rag.index_manager import IndexManager
from polder_agent_filesystem.rag.synthesize import build_prompt, build_sources_payload
from polder_agent_filesystem.server.v1 import to_v1_hits

DATE = "2026-03-01"
TITLE = "prices.docx"
TEXT = (
    "# Zeewolde\n\nThe market opens early.\n\n## Grains\n\nWheat costs fourteen.\n\n"
    "Barley costs nine.\n\n## Oils\n\nOlive costs thirty."
)
GRAINS = f"### {TITLE}\nSection: Zeewolde \u203a Grains\nDate: {DATE}\n\n"


def _doc(text: str = TEXT, name: str = TITLE, **metadata) -> dict:
    return {
        "title": name,
        "text": text,
        "metadata": {
            "domain": "sales",
            "relpath": name,
            "abspath": f"/srv/share/{name}",
            "extension": name.rpartition(".")[2],
            "mtime": 0,
            "modified_at": DATE,
            **metadata,
        },
    }


@pytest.fixture
def settings(tmp_path) -> Settings:
    settings = Settings()
    settings.embeddings = EmbeddingsConfig(
        index_dir=str(tmp_path / "data"), chunk_max_chars=400, chunk_overlap_chars=0, batch_size=8
    )
    settings.search.recency_boost.enabled = False
    settings.search.question_filters.enabled = False
    return settings


@pytest.fixture
def embedder(bow_embedder, monkeypatch):
    monkeypatch.setattr(search_mod, "get_query_embedder", lambda config: bow_embedder)
    search_mod.invalidate_shard_cache()
    yield bow_embedder
    search_mod.invalidate_shard_cache()


def _build(settings, embedder, *docs: dict) -> IndexManager:
    mgr = IndexManager(settings.embeddings, domain="sales")
    mgr.embedder = embedder
    mgr.rebuild_from(list(docs))
    mgr.save()
    search_mod.invalidate_shard_cache()
    return mgr


def _search(settings, query: str, k: int = 1) -> list[dict]:
    return search_mod.search(query, settings, k=k, domains=["sales"])


def _stored(mgr: IndexManager) -> list[str]:
    return [r["chunk"] for r in sorted(mgr._metadata, key=lambda r: r["chunk_index"])]


# --- in the index ---------------------------------------------------------------------------------


def test_a_chunk_names_its_file_section_and_date(settings, embedder):
    mgr = _build(settings, embedder, _doc())

    assert _stored(mgr) == [
        f"### {TITLE}\nSection: Zeewolde\nDate: {DATE}\n\n# Zeewolde\n\nThe market opens early.",
        f"{GRAINS}## Grains\n\nWheat costs fourteen.",
        f"{GRAINS}Barley costs nine.",
        f"### {TITLE}\nSection: Zeewolde \u203a Oils\nDate: {DATE}\n\n"
        "## Oils\n\nOlive costs thirty.",
    ]
    assert sorted(r["chunk_index"] for r in mgr._metadata) == [0, 1, 2, 3]


@pytest.mark.parametrize("name", ["notes.docx", "notes.txt"])
def test_the_header_counts_in_the_size_of_a_packed_chunk(settings, embedder, name):
    settings.embeddings.chunk_pack_chars = 300
    text = "\n\n".join(f"Line {n} of the list." for n in range(60))

    stored = _stored(_build(settings, embedder, _doc(text, name=name)))

    assert len(stored) > 3
    assert 250 < max(len(chunk) for chunk in stored) <= 300


def test_switched_off_the_header_is_the_file_name_alone(settings, embedder):
    settings.embeddings.chunk_context = False
    mgr = _build(settings, embedder, _doc())

    assert _stored(mgr)[2] == f"### {TITLE}\n\nBarley costs nine."
    assert not any("chunk_context" in record for record in mgr._metadata)


@pytest.mark.parametrize(
    ("value", "context"), [("", f"Section: Zeewolde \u203a Grains\nDate: {DATE}\n"), ("false", "")]
)
def test_the_configuration_file_switches_the_header(tmp_path, embedder, value, context):
    config = tmp_path / "config.yaml"
    setting = f"chunk_context: {value}" if value else "chunk_max_chars: 400"
    config.write_text(f"embeddings:\n  {setting}\n", encoding="utf-8")

    stored = _stored(_build(load_config(config), embedder, _doc()))

    assert f"### {TITLE}\n{context}\nBarley costs nine." in stored


def test_the_example_configuration_explains_the_switch():
    path = agent_dir() / "config.example.yaml"

    assert yaml.safe_load(path.read_text(encoding="utf-8"))["embeddings"]["chunk_context"] is True


def test_a_switch_that_is_not_true_or_false_is_refused(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text('embeddings:\n  chunk_context: "false"\n', encoding="utf-8")

    with pytest.raises(ValueError, match=r"embeddings\.chunk_context"):
        load_config(config)


def test_an_unchanged_document_reuses_every_vector(settings, embedder):
    _build(settings, embedder, _doc())
    stats = _build(settings, embedder, _doc()).last_rebuild_stats

    assert (stats.reused, stats.embedded) == (4, 0)


def test_a_word_file_goes_from_heading_to_section(settings, embedder, tmp_path):
    import docx

    document = docx.Document()
    document.add_heading("Prices", 1)
    document.add_heading("Grains", 2)
    document.add_paragraph("Wheat costs fourteen.")
    table = document.add_table(rows=61, cols=2)
    for n, row in enumerate(table.rows):
        name, price = ("Item", "Price") if n == 0 else (f"Grain {n:03d}", f"{n}.50")
        row.cells[0].text, row.cells[1].text = name, price
    path = tmp_path / TITLE
    document.save(str(path))
    parsers = ParsersConfig(extensions={"docx": ParserExtensionConfig(enabled=True)})

    stored = _stored(_build(settings, embedder, _doc(extract_text(str(path), "docx", parsers))))

    header = f"### {TITLE}\nSection: Prices \u203a Grains\nDate: {DATE}\n\n"
    assert stored[0] == f"{header}# Prices\n\n## Grains\n\nWheat costs fourteen."
    assert len(stored) > 3
    for chunk in stored[1:]:
        assert chunk.startswith(f"{header}Item | Price\nGrain ")
    assert "Item | Price\nGrain 001 | 1.50\nGrain 002 | 2.50\n" in stored[1]


# --- in the search --------------------------------------------------------------------------------


def test_keyword_search_finds_a_chunk_by_a_word_only_its_heading_has(settings, embedder):
    mgr = _build(settings, embedder, _doc(), _doc("Barley costs nine.", "other.txt"))
    (barley,) = [
        row
        for row, record in enumerate(mgr._metadata)
        if record["title"] == TITLE and record["chunk_index"] == 2
    ]

    rows = {row for row, _score in mgr.keyword_rows("grains", 10)}
    assert barley in rows
    assert len(rows) == 2  # the two chunks about grains


def test_keyword_search_does_not_match_the_date_of_the_file(settings, embedder):
    mgr = _build(settings, embedder, _doc())

    assert "2026" in mgr._metadata[0]["chunk"]
    assert mgr.keyword_rows("2026", 10) == []


def test_the_build_fields_stay_inside_the_agent(settings, embedder):
    _build(settings, embedder, _doc())
    hits = _search(settings, "barley", k=4)

    assert len(hits) == 4
    for payload in (hits, to_v1_hits(hits), build_sources_payload(hits)):
        assert "chunk_context" not in json.dumps(payload)
        assert "chunk_repeated" not in json.dumps(payload)


def test_neighbors_repeat_no_header(settings, embedder):
    settings.search.neighbors.window = 1
    _build(settings, embedder, _doc())
    (hit,) = _search(settings, "barley")

    # The text starts under Grains; the heading of the next section is in it.
    assert hit["context_chunks"] == [1, 2, 3]
    assert hit["chunk"] == (
        f"{GRAINS}## Grains\n\nWheat costs fourteen.\n\nBarley costs nine.\n\n"
        "## Oils\n\nOlive costs thirty."
    )


def test_a_previous_neighbor_of_another_section_gives_the_section_its_text_starts_in(
    settings, embedder
):
    settings.search.neighbors.window = 1
    settings.search.neighbors.max_extra_chars = 60
    _build(settings, embedder, _doc("# One\n\nFirst.\n\n# Two\n\nSecond zebra."))
    (hit,) = _search(settings, "zebra")

    assert hit["chunk"] == (
        f"### {TITLE}\nSection: One\nDate: {DATE}\n\n# One\n\nFirst.\n\n# Two\n\nSecond zebra."
    )


@pytest.mark.parametrize("word", ["Grain030", "Grain001", "Grain059"])
def test_the_parts_of_a_table_join_to_the_table_as_it_was(settings, embedder, word):
    rows = [f"Grain{n:03d} |  | {n}.50" for n in range(60)]
    text = "\n".join(["[sheet: Grains]", "Item | Code | Price", *rows])
    settings.search.neighbors.window = 10
    settings.search.neighbors.max_extra_chars = 5000
    mgr = _build(settings, embedder, _doc(text, "prices.xlsx"))
    assert mgr.total_vectors > 3
    (hit,) = _search(settings, word)

    assert hit["chunk"] == f"### prices.xlsx\nSection: Grains\nDate: {DATE}\n\n{text}"


def test_the_answer_prompt_shows_the_section_as_text(settings, embedder):
    _build(settings, embedder, _doc())
    prompt = build_prompt("What does barley cost?", _search(settings, "barley"), 700)

    assert f"{GRAINS}Barley costs nine." in prompt
    assert "&gt;" not in prompt


def test_the_header_takes_no_room_from_the_text_of_a_source(settings, embedder):
    body = "# Zeewolde\n\n## Grains\n\n" + "barley " * 150
    settings.embeddings.chunk_max_chars = 2000
    _build(settings, embedder, _doc(body))
    hits = _search(settings, "barley")

    prompt = build_prompt("What does barley cost?", hits, 700)
    (source,) = build_sources_payload(hits)

    assert f"{GRAINS}{body[:700]}\n\n" in prompt
    assert body[:701] not in prompt
    assert source["snippet"] == f"{GRAINS}{body[:300]}"


def test_a_very_long_header_is_cut(settings):
    hit = {"chunk": f"### {'x' * 5000}\nDate: {DATE}\n\n{'y' * 1000}"}
    (source,) = build_sources_payload([hit])

    assert source["snippet"] == f"### {'x' * 496}\n\n{'y' * 300}"


@pytest.mark.parametrize("chunk", ["z" * 1000, f"### {'x' * 1000}", f"Section: a\n\n{'z' * 1000}"])
def test_a_chunk_without_a_header_is_cut_as_a_whole(chunk):
    (source,) = build_sources_payload([{"chunk": chunk}])

    assert source["snippet"] == chunk[:300]


PID = "0b6f3f5e-1c2d-4e5f-8a9b-0c1d2e3f4a5b"


def test_a_project_chunk_has_its_section_and_no_name_or_date(projects_settings, bow_embedder):
    search_mod.invalidate_shard_cache()
    paths = ProjectStore(projects_settings.projects).paths(PID)
    paths.files_dir.mkdir(parents=True)
    did = "2d8b5c70-3e4f-4061-8cbd-2e3f4a5b6c01"
    with open_project_db(paths.db_path, create=True) as db:
        paths.file_path(did, "md").write_text(TEXT, encoding="utf-8")
        db.add_document(did, "md", len(TEXT), "0" * 64)
    ingest_project(projects_settings, PID, embedder=bow_embedder)

    (hit,) = search_project(projects_settings, PID, "barley", 1)
    search_mod.invalidate_shard_cache()
    assert hit["text"] == "Section: Zeewolde \u203a Grains\n\nBarley costs nine."
    assert "chunk_context" not in json.dumps(hit)
