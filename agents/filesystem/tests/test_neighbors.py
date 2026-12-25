"""Neighboring chunks of a hit merged into its text (small-to-big, #435).

A hit is one chunk; when the answer runs across two chunks (a list of steps, a table that
continues) the model saw half of it. With ``search.neighbors.window`` the previous and next
chunks of the same document join the hit's text: never from another document, never one the
search's filters reject, never a chunk that is already shown, and never past the per-hit
character budget.
"""

from __future__ import annotations

import pytest

from polder_agent_filesystem.config import EmbeddingsConfig, NeighborsConfig, Settings, load_config
from polder_agent_filesystem.projects.ingest import ingest_project
from polder_agent_filesystem.projects.search import search_project
from polder_agent_filesystem.projects.store import ProjectStore, open_project_db
from polder_agent_filesystem.rag import search as search_mod
from polder_agent_filesystem.rag.index_manager import IndexManager

TITLE = "steps.txt"
HEADING = f"### {TITLE}\n\n"
PARAGRAPHS = [
    "Introduction to the mail client and its menus.",
    "Step one: open zebra settings in the mail client.",
    "Step two: choose the signatures tab and press new.",
    "Appendix with keyboard shortcuts for the menus.",
]
OTHER = [
    "Unrelated memo about parking spaces in the garage.",
    "Second memo paragraph about bicycle racks outside.",
]


def _doc(name: str, paragraphs: list[str]) -> dict:
    return {
        "title": name,
        "text": "\n\n".join(paragraphs),
        "metadata": {
            "domain": "manuals",
            "relpath": name,
            "abspath": f"/srv/share/{name}",
            "mtime": 0,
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


def _build(settings: Settings, embedder, docs: list[dict], domain: str = "manuals") -> None:
    mgr = IndexManager(settings.embeddings, domain=domain)
    mgr.embedder = embedder
    mgr.rebuild_from(docs)
    mgr.save()
    search_mod.invalidate_shard_cache()


def _search(settings: Settings, query: str, k: int = 1) -> list[dict]:
    return search_mod.search(query, settings, k=k, domains=["manuals"])


def test_off_by_default_the_hit_is_its_chunk_alone(settings, embedder):
    assert Settings().search.neighbors == NeighborsConfig(window=0, max_extra_chars=2000)
    _build(settings, embedder, [_doc(TITLE, PARAGRAPHS)])
    (hit,) = _search(settings, "zebra")
    assert hit["chunk"] == HEADING + PARAGRAPHS[1]
    assert "context_chunks" not in hit


def test_the_previous_and_next_chunk_join_the_hit(settings, embedder):
    settings.search.neighbors.window = 1
    _build(settings, embedder, [_doc(TITLE, PARAGRAPHS), _doc("memo.txt", OTHER)])
    (hit,) = _search(settings, "zebra")
    assert hit["chunk"] == HEADING + "\n\n".join(PARAGRAPHS[0:3])
    assert hit["chunk_index"] == 1  # the hit keeps its own place for citations
    assert hit["context_chunks"] == [0, 1, 2]
    assert not any(text in hit["chunk"] for text in OTHER)  # never another document


def test_a_wider_window_reads_further(settings, embedder):
    settings.search.neighbors.window = 2
    _build(settings, embedder, [_doc(TITLE, PARAGRAPHS)])
    (hit,) = _search(settings, "zebra")
    assert hit["chunk"] == HEADING + "\n\n".join(PARAGRAPHS)
    assert hit["context_chunks"] == [0, 1, 2, 3]


def test_a_split_paragraph_is_merged_without_its_overlap_repeated(settings, embedder):
    settings.embeddings.chunk_overlap_chars = 60
    settings.search.neighbors.window = 1
    settings.search.neighbors.max_extra_chars = 1000
    words = [f"word{i:03d}" for i in range(80)]
    words[5] = "zebra"
    paragraph = " ".join(words)  # about 640 characters: two chunks of at most 400
    _build(settings, embedder, [_doc(TITLE, [paragraph])])
    mgr = search_mod._get_shard(settings.embeddings, "manuals")
    assert mgr is not None
    assert mgr.total_vectors == 2
    (hit,) = _search(settings, "zebra")
    assert hit["chunk"] == HEADING + paragraph
    assert hit["context_chunks"] == [0, 1]


def test_the_budget_caps_the_added_characters(settings, embedder):
    settings.search.neighbors.window = 1
    # Room for the next chunk (a blank line and the paragraph), not for the previous one too.
    settings.search.neighbors.max_extra_chars = len(PARAGRAPHS[2]) + 2
    _build(settings, embedder, [_doc(TITLE, PARAGRAPHS)])
    (hit,) = _search(settings, "zebra")
    assert hit["chunk"] == HEADING + "\n\n".join(PARAGRAPHS[1:3])
    assert hit["context_chunks"] == [1, 2]

    settings.search.neighbors.max_extra_chars = 10
    (hit,) = _search(settings, "zebra")
    assert hit["chunk"] == HEADING + PARAGRAPHS[1]
    assert "context_chunks" not in hit


def test_two_hits_that_are_neighbors_never_repeat_a_chunk(settings, embedder):
    settings.search.neighbors.window = 1
    paragraphs = [
        "Introduction to the mail client and its menus.",
        "Step one: open zebra settings in the mail client.",
        "Step two: zebra signatures tab and press new.",
        "Appendix with keyboard shortcuts for the menus.",
    ]
    _build(settings, embedder, [_doc(TITLE, paragraphs)])
    hits = _search(settings, "zebra", k=2)
    assert sorted(h["chunk_index"] for h in hits) == [1, 2]
    shown = [i for h in hits for i in h.get("context_chunks", [h["chunk_index"]])]
    assert sorted(shown) == [0, 1, 2, 3]  # every chunk once
    for hit in hits:
        assert hit["chunk"].count("Step") == 1  # the other hit is not pulled in


def test_a_neighbor_the_filter_rejects_is_left_out(settings, embedder):
    settings.search.neighbors.window = 2
    _build(settings, embedder, [_doc(TITLE, PARAGRAPHS)])
    mgr = search_mod._get_shard(settings.embeddings, "manuals")
    assert mgr is not None
    hit = {**mgr.record(mgr.row_of(f"file:/srv/share/{TITLE}", 1) or 0)}
    assert hit["chunk_index"] == 1

    def accept(shard: IndexManager, row: int) -> bool:
        return shard.record_value(row, "chunk_index") != 2

    search_mod.attach_neighbors([hit], [mgr], settings.search.neighbors, accept)
    # Chunk 2 is rejected, so the next side stops there: chunk 3 would leave a gap.
    assert hit["context_chunks"] == [0, 1]
    assert hit["chunk"] == HEADING + "\n\n".join(PARAGRAPHS[0:2])


def test_a_hit_not_found_in_the_shards_is_left_alone(settings, embedder):
    settings.search.neighbors.window = 1
    _build(settings, embedder, [_doc(TITLE, PARAGRAPHS)])
    mgr = search_mod._get_shard(settings.embeddings, "manuals")
    assert mgr is not None
    hit = {"chunk": "edited text", "chunk_index": 1, "doc_key": f"file:/srv/share/{TITLE}"}
    search_mod.attach_neighbors([hit], [mgr], settings.search.neighbors)
    assert hit == {"chunk": "edited text", "chunk_index": 1, "doc_key": f"file:/srv/share/{TITLE}"}


PID = "0b6f3f5e-1c2d-4e5f-8a9b-0c1d2e3f4a5b"


def test_project_hits_take_in_their_neighbors(projects_settings, bow_embedder):
    search_mod.invalidate_shard_cache()
    projects_settings.search.neighbors.window = 1
    paths = ProjectStore(projects_settings.projects).paths(PID)
    paths.files_dir.mkdir(parents=True)
    did = "2d8b5c70-3e4f-4061-8cbd-2e3f4a5b6c01"
    text = "\n\n".join(PARAGRAPHS)
    with open_project_db(paths.db_path, create=True) as db:
        paths.file_path(did, "txt").write_text(text, encoding="utf-8")
        db.add_document(did, "txt", len(text), "0" * 64)
    ingest_project(projects_settings, PID, embedder=bow_embedder)

    (hit,) = search_project(projects_settings, PID, "zebra", 1)
    assert hit["chunkId"] == 1
    assert hit["text"] == "\n\n".join(PARAGRAPHS[0:3])  # project chunks carry no heading
    search_mod.invalidate_shard_cache()


# --- configuration ---------------------------------------------------------------------------


def test_neighbors_section_is_read(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text(
        "search:\n  neighbors:\n    window: 2\n    max_extra_chars: 500\n", encoding="utf-8"
    )
    assert load_config(config).search.neighbors == NeighborsConfig(window=2, max_extra_chars=500)


@pytest.mark.parametrize(
    "body", ["window: -1", "window: 'one'", "window: true", "max_extra_chars: -5"]
)
def test_neighbors_section_is_validated(tmp_path, body):
    config = tmp_path / "config.yaml"
    config.write_text(f"search:\n  neighbors:\n    {body}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"search\.neighbors"):
        load_config(config)


def test_the_example_configuration_sets_the_defaults():
    from polder_agent_filesystem.config import agent_dir

    neighbors = load_config(agent_dir() / "config.example.yaml").search.neighbors
    assert neighbors == Settings().search.neighbors
