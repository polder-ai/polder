"""Multi-shard semantic search with keyword-based project routing for Jira.

Per-project FAISS shards are loaded on demand, and again when one of their files changes.
A query vector is computed once and fanned out to selected shards.

Project selection:
- Keyword routing (`keyword_routing` in the configuration) decides which projects are relevant.
- No keyword match → all projects (fallback_all_projects: true) or empty.
- Only physically existing shards are loaded — missing projects don't error.

Hybrid search (``search.hybrid``, #478) is shared with the other agents: see
:mod:`polder_sdk.hybrid_search`. Both sides search exactly the selected shards; ``score`` stays the
dense score, and the fusion decides the order.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path

from polder_agent_jira.config import EmbeddingsConfig, Settings
from polder_agent_jira.rag.embedder import get_query_embedder
from polder_agent_jira.rag.index_manager import IndexManager, _shard_paths
from polder_sdk.hybrid_search import hybrid_hits
from polder_sdk.shard_files import ShardStamp, shard_stamp

logger = logging.getLogger("jira.rag.search")


# project_key -> (IndexManager, stamp of the two shard files when loaded). None: refused, with no
# earlier version to fall back to.
_shard_cache: dict[str, tuple[IndexManager | None, ShardStamp]] = {}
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
    """Return the cached shard, loaded again when one of its two files changed.

    A shard whose files do not belong together (a rebuild is swapping them, or crashed in
    between) is not loaded: the version loaded before stays in use, or None without one.
    Files that cannot be opened leave that version in use too, but raise without one.
    """
    stamp = shard_stamp(*_shard_paths(config, project_key))
    if stamp is None:
        return None

    cached = _shard_cache.get(project_key)
    if cached is not None:
        if cached[1] == stamp:
            return cached[0]
        logger.info("[%s] Shard files changed, reloading", project_key)

    with _cache_lock:
        cached = _shard_cache.get(project_key)
        if cached is not None and cached[1] == stamp:
            return cached[0]
        previous = cached[0] if cached is not None else None
        loaded = IndexManager(config, project_key=project_key)
        mgr: IndexManager | None = loaded
        try:
            # Force the load now, so the stamp matches what is in memory.
            _ = loaded.total_vectors
        except (ValueError, RuntimeError) as exc:
            logger.warning(
                "[%s] Shard not loaded (%s): %s. If this stays, rebuild it with "
                "polder-jira-rebuild-index --project %s --force",
                project_key,
                exc,
                "the previous version stays in use" if previous else "it is skipped",
                project_key,
            )
            mgr = previous
        except OSError as exc:
            # Skipping a shard that was never loaded would hide its documents from the answer.
            if previous is None:
                raise
            logger.warning(
                "[%s] Shard files cannot be read now (%s): the previous version stays in use",
                project_key,
                exc,
            )
            # Not cached: the next question tries again.
            return previous
        # Also after a refusal: the next question must not read the same files again.
        _shard_cache[project_key] = (mgr, stamp)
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

    shards: list[IndexManager] = []
    for project_key in target:
        mgr = _get_shard(config, project_key)
        if mgr is not None and mgr.total_vectors > 0:
            shards.append(mgr)

    if settings.search.hybrid.enabled:
        return hybrid_hits(shards, query, q_emb, k, settings.search.hybrid)

    all_hits: list[dict] = []
    for mgr in shards:
        all_hits.extend(mgr.search_with_embedded_query(q_emb, k=k))

    all_hits.sort(key=lambda h: h.get("score", 0.0), reverse=True)
    return all_hits[:k]


def rebuild_shard(settings: Settings, project_key: str, documents: list[dict]) -> int:
    config = settings.embeddings
    mgr = IndexManager(config, project_key=project_key, hybrid=settings.search.hybrid.enabled)
    mgr.rebuild_from(documents)
    mgr.save()
    invalidate_shard_cache(project_key)
    logger.info("[%s] Rebuilt shard with %d vectors", project_key, mgr.total_vectors)
    return mgr.total_vectors
