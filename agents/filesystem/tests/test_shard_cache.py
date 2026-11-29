"""The bounded (project) shard cache loads a shard outside the cache lock.

A slow load of one project's shard must not hold up the searches of other projects, two loads
of the same shard must end with one cached copy, and a shard evicted while it was being loaded
must not come back into the cache. ``IndexManager`` is replaced by a fake whose load waits on
the test, so the timing is the test's own; the shard files are empty placeholders.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from polder_agent_filesystem.config import EmbeddingsConfig
from polder_agent_filesystem.rag import search as search_mod
from polder_agent_filesystem.rag.index_manager import _shard_paths

DOMAIN = "project"
WAIT_S = 5.0


class _BlockingManager:
    """Stands in for IndexManager: loading (``total_vectors``) waits at ``gate``."""

    gate: threading.Barrier | threading.Event
    loads = 0
    loads_lock = threading.Lock()

    def __init__(self, config: EmbeddingsConfig, domain: str) -> None:
        self.config = config
        self.domain = domain

    @property
    def total_vectors(self) -> int:
        with _BlockingManager.loads_lock:
            _BlockingManager.loads += 1
        gate = _BlockingManager.gate
        if isinstance(gate, threading.Barrier):
            gate.wait(timeout=WAIT_S)
        else:
            assert gate.wait(timeout=WAIT_S)
        return 1


@pytest.fixture(autouse=True)
def _fake_loader(monkeypatch):
    search_mod.invalidate_shard_cache()
    _BlockingManager.loads = 0
    monkeypatch.setattr(search_mod, "IndexManager", _BlockingManager)
    yield
    search_mod.invalidate_shard_cache()


def _shard(root: Path) -> EmbeddingsConfig:
    """A project-like index directory holding an (empty) shard file."""
    cfg = EmbeddingsConfig(index_dir=str(root / "index"), index_prefix="project")
    index_path, _ = _shard_paths(cfg, DOMAIN)
    index_path.parent.mkdir(parents=True)
    index_path.write_bytes(b"")
    return cfg


def _load_in_threads(configs: list[EmbeddingsConfig]) -> list[object]:
    results: list[object] = [None] * len(configs)
    errors: list[BaseException] = []

    def load(i: int) -> None:
        try:
            results[i] = search_mod._get_shard(configs[i], DOMAIN, max_cached=4)
        except BaseException as exc:  # surfaced below, in the test's thread
            errors.append(exc)

    threads = [threading.Thread(target=load, args=(i,)) for i in range(len(configs))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=WAIT_S * 2)
    assert not errors, errors
    return results


def test_two_project_shards_load_at_the_same_time(tmp_path):
    # Both loads must be inside IndexManager at once to pass the barrier; with the load under
    # the cache lock the second waits for the first, and the barrier breaks.
    _BlockingManager.gate = threading.Barrier(2)
    one, two = _shard(tmp_path / "p1"), _shard(tmp_path / "p2")

    first, second = _load_in_threads([one, two])

    assert first is not None
    assert second is not None
    assert first is not second
    assert len(search_mod._bounded_cache) == 2
    assert search_mod._get_shard(one, DOMAIN, max_cached=4) is first
    assert search_mod._get_shard(two, DOMAIN, max_cached=4) is second


def test_two_loads_of_the_same_shard_keep_one_copy(tmp_path):
    _BlockingManager.gate = threading.Barrier(2)
    cfg = _shard(tmp_path / "p1")

    first, second = _load_in_threads([cfg, cfg])

    assert _BlockingManager.loads == 2
    assert first is second
    assert len(search_mod._bounded_cache) == 1
    assert search_mod._get_shard(cfg, DOMAIN, max_cached=4) is first
    assert _BlockingManager.loads == 2  # served from the cache now


def test_a_shard_evicted_while_it_loads_is_not_cached(tmp_path):
    gate = threading.Event()
    _BlockingManager.gate = gate
    cfg = _shard(tmp_path / "p1")
    result: list[object] = []
    loader = threading.Thread(
        target=lambda: result.append(search_mod._get_shard(cfg, DOMAIN, max_cached=4))
    )
    loader.start()
    for _ in range(int(WAIT_S * 100)):
        if _BlockingManager.loads:
            break
        threading.Event().wait(0.01)
    assert _BlockingManager.loads == 1

    # The project is being removed: its shards leave the cache while the load is under way.
    search_mod.evict_shards_under(tmp_path / "p1")
    gate.set()
    loader.join(timeout=WAIT_S)

    assert result  # the search in flight still gets its shard
    assert result[0] is not None
    assert len(search_mod._bounded_cache) == 0


def test_domain_shards_still_load_under_the_lock(tmp_path):
    """The domain side is unchanged: one cached manager per shard, in the unbounded cache."""
    _BlockingManager.gate = threading.Event()
    _BlockingManager.gate.set()
    cfg = _shard(tmp_path / "domains")

    mgr = search_mod._get_shard(cfg, DOMAIN)

    assert mgr is not None
    assert search_mod._get_shard(cfg, DOMAIN) is mgr
    assert len(search_mod._shard_cache) == 1
    assert len(search_mod._bounded_cache) == 0
