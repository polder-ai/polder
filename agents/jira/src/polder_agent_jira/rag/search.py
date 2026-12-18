"""Multi-shard semantic search with keyword-based project routing for Jira.

Per-project FAISS shards are loaded on-demand with mtime invalidation.
A query vector is computed once and fanned out to selected shards.

Project selection:
- Keyword routing (`keyword_routing` in the configuration) decides which projects are relevant.
- No keyword match → all projects (fallback_all_projects: true) or empty.
- Only physically existing shards are loaded — missing projects don't error.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path

from polder_agent_jira.config import EmbeddingsConfig, Settings
from polder_agent_jira.rag.embedder import get_query_embedder
from polder_agent_jira.rag.index_manager import IndexManager, _shard_paths

logger = logging.getLogger("jira.rag.search")


_shard_cache: dict[str, tuple[IndexManager, float]] = {}
_cache_lock = threading.Lock()


def discover_shards(config: EmbeddingsConfig) -> list[str]:
    """Find all project keys for which a shard exists on disk."""
    index_dir = Path(config.index_dir)
    prefix = config.index_prefix
    pattern = f"{prefix}_*.faiss"
    project_keys = []
    expected_prefix = f"{prefix}_"
    for path in sorted(index_dir.glob(pattern)):
        stem = path.stem
        if not stem.startswith(expected_prefix):
            continue
        project_key = stem[len(expected_prefix) :]
        if project_key:
            project_keys.append(project_key)
    return project_keys


def route_query_to_projects(query: str, settings: Settings) -> list[str] | None:
    """Decide which projects are relevant for the query.

    Returns:
        Sorted list of project keys, or None to fan out to all available shards.
    """
    q_lower = query.lower()
    matched: set[str] = set()

    for route in settings.keyword_routing.routes:
        if any(kw.lower() in q_lower for kw in route.keywords):
            matched.update(route.projects)

    if not matched:
        if settings.keyword_routing.fallback_all_projects:
            return None
        return []

    available = set(discover_shards(settings.embeddings))
    overlap = matched & available
    if not overlap and settings.keyword_routing.fallback_all_projects:
        return None
    return sorted(overlap)


def _get_shard(config: EmbeddingsConfig, project_key: str) -> IndexManager | None:
    index_path, _ = _shard_paths(config, project_key)
    if not index_path.exists():
        return None

    current_mtime = index_path.stat().st_mtime

    cached = _shard_cache.get(project_key)
    if cached is not None:
        mgr, cached_mtime = cached
        if cached_mtime == current_mtime:
            return mgr
        logger.info("[%s] Shard mtime changed, reloading", project_key)

    with _cache_lock:
        cached = _shard_cache.get(project_key)
        if cached is not None and cached[1] == current_mtime:
            return cached[0]
        mgr = IndexManager(config, project_key=project_key)
        _ = mgr.total_vectors
        _shard_cache[project_key] = (mgr, current_mtime)
        return mgr


def invalidate_shard_cache(project_key: str | None = None) -> None:
    with _cache_lock:
        if project_key is None:
            _shard_cache.clear()
        else:
            _shard_cache.pop(project_key, None)


def search(
    query: str,
    settings: Settings,
    k: int = 5,
    project_keys: list[str] | None = None,
) -> list[dict]:
    """Multi-shard search with optional project restriction."""
    config = settings.embeddings

    if project_keys is None:
        routed = route_query_to_projects(query, settings)
    else:
        routed = project_keys if project_keys else None

    available = discover_shards(config)

    if routed is None:
        target = available
    else:
        target = [p for p in routed if p in available]
        if not target and routed:
            logger.info(
                "search: %d requested projects not in the %d available shards",
                len(routed),
                len(available),
            )
            return []

    if not target:
        logger.info("search: no shards available")
        return []

    logger.info("search: query routed to projects %s (of %d available)", target, len(available))

    # get_query_embedder routes via the shared embedding server when
    # embeddings.service_url is set and healthy (local model otherwise).
    embedder = get_query_embedder(config)
    q_emb = embedder.embed([query])

    all_hits: list[dict] = []
    for project_key in target:
        mgr = _get_shard(config, project_key)
        if mgr is None or mgr.total_vectors == 0:
            continue
        hits = mgr.search_with_embedded_query(q_emb, k=k)
        all_hits.extend(hits)

    all_hits.sort(key=lambda h: h.get("score", 0.0), reverse=True)
    return all_hits[:k]


def rebuild_shard(settings: Settings, project_key: str, documents: list[dict]) -> int:
    config = settings.embeddings
    mgr = IndexManager(config, project_key=project_key)
    mgr.rebuild_from(documents)
    mgr.save()
    invalidate_shard_cache(project_key)
    logger.info("[%s] Rebuilt shard with %d vectors", project_key, mgr.total_vectors)
    return mgr.total_vectors
