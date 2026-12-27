"""Project documents never reach the shared index, and project shards never mix with domain shards.

- The pipeline scan always skips ``projects.dir``, also when a source root contains the data
  directory (a user may pick their home folder as a root).
- The domain search never opens a project shard, and the shard cache is keyed by file path, so
  a project shard and a domain shard of the same name are two different entries.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from polder_agent_filesystem.config import EmbeddingsConfig, SourceRootConfig, SourcesConfig
from polder_agent_filesystem.fetcher.filesystem_fetcher import scan_all_roots, scan_root
from polder_agent_filesystem.pipeline import orchestrator as orch_mod
from polder_agent_filesystem.projects.ingest import doc_key, ingest_project
from polder_agent_filesystem.projects.search import search_project
from polder_agent_filesystem.projects.store import (
    SHARD_DOMAIN,
    SHARD_PREFIX,
    ProjectStore,
    embeddings_config,
    open_project_db,
)
from polder_agent_filesystem.rag import search as search_mod
from polder_agent_filesystem.rag.index_manager import IndexManager, _shard_paths

PID = "0b6f3f5e-1c2d-4e5f-8a9b-0c1d2e3f4a5b"
DID = "2d8b5c70-3e4f-4061-8cbd-2e3f4a5b6c7d"
PRIVATE = "Private project memo about the kiwi orchard budget."


@pytest.fixture(autouse=True)
def _clean_shard_cache():
    search_mod.invalidate_shard_cache()
    yield
    search_mod.invalidate_shard_cache()


# --- the scan --------------------------------------------------------------------------------


def _tree(home: Path) -> Path:
    """A home folder that holds both ordinary documents and Polder's data directory."""
    (home / "Documents").mkdir(parents=True)
    (home / "Documents" / "plan.txt").write_text("x" * 200, encoding="utf-8")
    projects = home / "polder" / "data" / "projects"
    files = projects / PID / "files"
    files.mkdir(parents=True)
    (files / f"{DID}.txt").write_text("y" * 200, encoding="utf-8")
    (home / "polder" / "data" / "notes.txt").write_text("z" * 200, encoding="utf-8")
    return projects


def _sources(root: Path) -> SourcesConfig:
    return SourcesConfig(roots=[SourceRootConfig(key="home", path=str(root))])


def _names(files) -> list[str]:
    return sorted(Path(f.relpath).as_posix() for f in files)


def test_a_root_that_contains_the_projects_dir_never_yields_project_files(tmp_path):
    projects = _tree(tmp_path)
    scans = scan_all_roots(_sources(tmp_path), {"txt"}, skip_dirs=[str(projects)])
    assert _names(scans["home"]) == ["Documents/plan.txt", "polder/data/notes.txt"]


def test_without_skip_dirs_the_same_root_would_index_them(tmp_path):
    """The control: the files are there, only the skip keeps them out."""
    _tree(tmp_path)
    scans = scan_all_roots(_sources(tmp_path), {"txt"})
    assert f"polder/data/projects/{PID}/files/{DID}.txt" in _names(scans["home"])


def test_the_skip_matches_by_identity_not_by_spelling(tmp_path):
    projects = _tree(tmp_path)
    detour = projects.parent / ".." / "data" / "projects"
    files = scan_root(
        _sources(tmp_path).roots[0], _sources(tmp_path), {"txt"}, skip_dirs=[str(detour)]
    )
    assert all("projects" not in f.relpath for f in files)


@pytest.mark.parametrize("inner", ["", PID, f"{PID}/files"])
def test_a_root_inside_the_projects_dir_yields_nothing(tmp_path, inner):
    projects = _tree(tmp_path)
    root = projects / inner if inner else projects
    assert (
        scan_root(_sources(root).roots[0], _sources(root), {"txt"}, skip_dirs=[str(projects)]) == []
    )


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need extra rights on Windows")
def test_a_followed_symlink_into_the_projects_dir_is_skipped(tmp_path):
    projects = _tree(tmp_path)
    os.symlink(projects / PID, tmp_path / "Documents" / "shortcut")
    sources = _sources(tmp_path)
    sources.follow_symlinks = True
    files = scan_root(sources.roots[0], sources, {"txt"}, skip_dirs=[str(projects)])
    assert _names(files) == ["Documents/plan.txt", "polder/data/notes.txt"]


def test_the_pipeline_always_passes_the_projects_dir_to_the_scan(projects_settings, monkeypatch):
    seen: dict[str, object] = {}

    def fake_scan(*args, **kwargs):
        seen.update(kwargs)
        return {}

    monkeypatch.setattr(orch_mod, "scan_all_roots", fake_scan)
    db = SimpleNamespace(get_files_index=dict, get_state=lambda key: None)
    orch_mod.PipelineOrchestrator(projects_settings, db).partition(dry_run=True)  # type: ignore[arg-type]
    assert seen["skip_dirs"] == [
        projects_settings.projects.dir,
        projects_settings.projects.ephemeral_dir,
    ]


# --- the shards --------------------------------------------------------------------------------


def _ingest_one(settings, embedder) -> None:
    paths = ProjectStore(settings.projects).paths(PID)
    paths.files_dir.mkdir(parents=True)
    paths.file_path(DID, "txt").write_text(PRIVATE, encoding="utf-8")
    with open_project_db(paths.db_path, create=True) as db:
        db.add_document(DID, "txt", len(PRIVATE), "0" * 64)
    ingest_project(settings, PID, embedder=embedder)


def _domain_shard(settings, embedder, domain: str, text: str) -> None:
    mgr = IndexManager(settings.embeddings, domain=domain)
    mgr.embedder = embedder
    mgr.rebuild_from(
        [{"title": "shared.txt", "text": text, "metadata": {"abspath": f"/srv/{domain}.txt"}}]
    )
    mgr.save()


def test_the_domain_search_never_returns_project_documents(
    projects_settings, bow_embedder, monkeypatch
):
    _ingest_one(projects_settings, bow_embedder)
    _domain_shard(projects_settings, bow_embedder, "GENERAL", "Shared handbook about parking.")
    monkeypatch.setattr(search_mod, "get_query_embedder", lambda config: bow_embedder)

    hits = search_mod.search("kiwi orchard budget", projects_settings, k=10)

    assert search_mod.discover_shards(projects_settings.embeddings) == ["GENERAL"]
    assert [h.get("title") for h in hits] == ["shared.txt"]
    assert all(PRIVATE not in str(h) for h in hits)


def test_project_search_never_returns_domain_documents(projects_settings, bow_embedder):
    _ingest_one(projects_settings, bow_embedder)
    _domain_shard(projects_settings, bow_embedder, "GENERAL", "Kiwi orchard budget, shared copy.")

    hits = search_project(projects_settings, PID, "kiwi orchard budget", 10)

    assert [h["documentId"] for h in hits] == [DID]


def test_the_shard_cache_keeps_a_project_shard_and_a_same_named_domain_shard_apart(
    projects_settings, bow_embedder
):
    _ingest_one(projects_settings, bow_embedder)
    # A domain shard with the project shard's own domain and prefix, in the domain index dir.
    domain_cfg = EmbeddingsConfig(
        index_dir=projects_settings.embeddings.index_dir, index_prefix=SHARD_PREFIX
    )
    mgr = IndexManager(domain_cfg, domain=SHARD_DOMAIN)
    mgr.embedder = bow_embedder
    mgr.rebuild_from([{"title": "t", "text": "domain text", "metadata": {"abspath": "/srv/d.txt"}}])
    mgr.save()
    project_cfg = embeddings_config(
        projects_settings, ProjectStore(projects_settings.projects).paths(PID)
    )
    # Same mtime on both files: a cache keyed by domain alone would now hand out one shard
    # for the other, because its only freshness check is the mtime.
    for cfg in (domain_cfg, project_cfg):
        os.utime(_shard_paths(cfg, SHARD_DOMAIN)[0], (1_700_000_000, 1_700_000_000))

    from_domain = search_mod._get_shard(domain_cfg, SHARD_DOMAIN)
    from_project = search_mod._get_shard(project_cfg, SHARD_DOMAIN)

    assert from_domain is not None
    assert from_project is not None
    assert from_domain is not from_project
    assert from_project._metadata[0]["document_id"] == DID
    assert "document_id" not in from_domain._metadata[0]
    # And both stay cached side by side.
    assert search_mod._get_shard(project_cfg, SHARD_DOMAIN) is from_project
    assert search_mod._get_shard(domain_cfg, SHARD_DOMAIN) is from_domain


def test_evicting_a_project_directory_drops_only_its_shards(projects_settings, bow_embedder):
    _ingest_one(projects_settings, bow_embedder)
    _domain_shard(projects_settings, bow_embedder, "GENERAL", "Shared text.")
    paths = ProjectStore(projects_settings.projects).paths(PID)
    assert search_mod._get_shard(embeddings_config(projects_settings, paths), SHARD_DOMAIN)
    assert search_mod._get_shard(projects_settings.embeddings, "GENERAL")

    assert search_mod.evict_shards_under(paths.root) == 1
    assert len(search_mod._shard_cache) == 1


def test_project_chunks_carry_no_path_and_key_on_the_document_id(projects_settings, bow_embedder):
    _ingest_one(projects_settings, bow_embedder)
    paths = ProjectStore(projects_settings.projects).paths(PID)
    shard = search_mod._get_shard(embeddings_config(projects_settings, paths), SHARD_DOMAIN)
    assert shard is not None
    record = shard._metadata[0]
    assert record["doc_key"] == doc_key(record) == f"doc:{DID}"
    assert "abspath" not in record
    assert record["chunk"] == PRIVATE  # no title heading: the agent knows no display name


def test_an_upload_after_a_model_change_embeds_the_whole_project_again(
    projects_settings, bow_embedder, monkeypatch
):
    """Vectors of two models never share a project shard (#506)."""
    _ingest_one(projects_settings, bow_embedder)
    second = "3e9c6d81-4f50-4172-8dce-3f4a5b6c7d8e"
    paths = ProjectStore(projects_settings.projects).paths(PID)
    paths.file_path(second, "txt").write_text("Notes about mango transport.", encoding="utf-8")
    with open_project_db(paths.db_path, create=False) as db:
        db.add_document(second, "txt", 28, "1" * 64)
    embedded: list[str] = []
    real = bow_embedder.embed

    def _embed(texts, **kwargs):
        embedded.extend(texts)
        return real(texts, **kwargs)

    monkeypatch.setattr(bow_embedder, "embed", _embed)
    projects_settings.embeddings.model = "another-model"

    result = ingest_project(projects_settings, PID, embedder=bow_embedder)

    assert result.rebuilt is True
    assert sorted(embedded) == ["Notes about mango transport.", PRIVATE]
    shard = search_mod._get_shard(embeddings_config(projects_settings, paths), SHARD_DOMAIN)
    assert shard is not None
    assert {record["document_id"] for record in shard._metadata} == {DID, second}


def _ingest_into(settings, embedder, project_id: str) -> None:
    paths = ProjectStore(settings.projects).paths(project_id)
    paths.files_dir.mkdir(parents=True)
    paths.file_path(DID, "txt").write_text(PRIVATE, encoding="utf-8")
    with open_project_db(paths.db_path, create=True) as db:
        db.add_document(DID, "txt", len(PRIVATE), "0" * 64)
    ingest_project(settings, project_id, embedder=embedder)


def test_project_shards_stay_loaded_up_to_the_cache_size_least_recent_out(
    projects_settings, bow_embedder
):
    projects_settings.projects.shard_cache_size = 2
    pids = [
        "0b6f3f5e-1c2d-4e5f-8a9b-0c1d2e3f4a5b",
        "1c7a4b6f-2d3e-4f60-9bac-1d2e3f4a5b6c",
        "4fad7e92-5061-4283-8edf-4a5b6c7d8e9f",
    ]
    for pid in pids:
        _ingest_into(projects_settings, bow_embedder, pid)
    _domain_shard(projects_settings, bow_embedder, "GENERAL", "Shared text.")
    domain = search_mod._get_shard(projects_settings.embeddings, "GENERAL")
    store = ProjectStore(projects_settings.projects)

    def cached_projects() -> list[str]:
        return [
            pid
            for key in search_mod._bounded_cache
            for pid in pids
            if key.startswith(search_mod._cache_key(store.paths(pid).root))
        ]

    for pid in (pids[0], pids[1], pids[0], pids[2]):
        assert search_project(projects_settings, pid, "kiwi orchard", 1)[0]["documentId"] == DID

    # pids[1] was the least recently searched when pids[2] came in.
    assert cached_projects() == [pids[0], pids[2]]
    # The domain shards keep their own, unbounded cache.
    assert search_mod._get_shard(projects_settings.embeddings, "GENERAL") is domain
    assert len(search_mod._shard_cache) == 1
