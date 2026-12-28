"""Multi-shard semantic search with keyword-based space routing for Confluence.

Per-space FAISS shards are loaded on demand, and again when one of their files changes. A query
vector is computed once and then fanned out to the selected shards.

Space selection:
- Keyword routing (``keyword_routing`` in the configuration) decides which spaces are relevant.
- No keyword match → all spaces (fallback_all_spaces: true) or an empty result.
- Only shards that exist on disk are loaded: missing spaces raise no errors.

Hybrid search (``search.hybrid``, #478) is shared with the other agents: see
:mod:`polder_sdk.hybrid_search`. Both sides search exactly the selected shards. The context bonus
is added to the dense score of every candidate, a keyword-only one too, so ``score`` keeps its
meaning (``media.min_score_ratio_for_images`` compares it); the fusion decides the order.

Known retrieval limitations (left for a later phase, behavior is unchanged here):
- Keyword routing matches substrings (``kw in query``): a short keyword such as ``erp`` or
  ``nx`` also fires inside unrelated words, and a matched route restricts the search to its
  spaces, so a false match can hide the space that holds the answer.
- Routing is all-or-nothing: there is no score-based fallback to the other spaces when the
  routed shards only return weak hits.
"""

import logging
import threading
from collections.abc import Callable
from dataclasses import asdict, replace
from pathlib import Path

from polder_agent_confluence.config import EmbeddingsConfig, Settings
from polder_agent_confluence.rag.embedder import get_query_embedder
from polder_agent_confluence.rag.index_manager import IndexManager, _shard_paths
from polder_sdk.hybrid_search import hybrid_hits
from polder_sdk.retrieval_boost import (
    BoostWeights,
    apply_context_boost,
    summarize,
)
from polder_sdk.shard_files import ShardStamp, shard_stamp

logger = logging.getLogger("confluence.rag.search")


# --- Module-level shard cache ---
# Key: space_key → (IndexManager, stamp of the two shard files when loaded). None: refused,
# with no earlier version to fall back to. The stamp invalidates the cache automatically when
# the index rebuild writes a shard again. Cheap: two stat() calls per search call.
_shard_cache: dict[str, tuple[IndexManager | None, ShardStamp]] = {}
_cache_lock = threading.Lock()


def discover_shards(config: EmbeddingsConfig) -> list[str]:
    """Find every space key that has a shard on disk.

    Glob pattern: `{index_dir}/{index_prefix}_*.faiss`
    Example: `data/confluence_*.faiss` → ["HR", "IT", "FIN"]
    """
    index_dir = Path(config.index_dir)
    prefix = config.index_prefix
    pattern = f"{prefix}_*.faiss"
    space_keys = []
    for path in sorted(index_dir.glob(pattern)):
        stem = path.stem  # for example "confluence_HR"
        expected_prefix = f"{prefix}_"
        if not stem.startswith(expected_prefix):
            continue
        space_key = stem[len(expected_prefix) :]
        if space_key:
            space_keys.append(space_key)
    return space_keys


def route_query_to_spaces(query: str, settings: Settings) -> list[str] | None:
    """Decide which spaces are relevant for the query, based on keyword routing.

    Returns:
        A sorted list of space keys to search, or None when all spaces must be searched.
    """
    q_lower = query.lower()
    matched: set[str] = set()

    for route in settings.keyword_routing.routes:
        if any(kw.lower() in q_lower for kw in route.keywords):
            matched.update(route.spaces)

    if not matched:
        if settings.keyword_routing.fallback_all_spaces:
            return None  # the caller searches every available shard
        return []

    available = set(discover_shards(settings.embeddings))
    overlap = matched & available
    if not overlap and settings.keyword_routing.fallback_all_spaces:
        return None  # none of the routed spaces exists → search everything
    return sorted(overlap)


def _get_shard(config: EmbeddingsConfig, space_key: str) -> IndexManager | None:
    """Return the cached shard, loaded again when one of its two files changed.

    A shard whose files do not belong together (a rebuild is swapping them, or crashed in
    between) is not loaded: the version loaded before stays in use, or None without one.
    Files that cannot be opened leave that version in use too, but raise without one.
    """
    stamp = shard_stamp(*_shard_paths(config, space_key))
    if stamp is None:
        return None

    cached = _shard_cache.get(space_key)
    if cached is not None:
        if cached[1] == stamp:
            return cached[0]
        logger.info("[%s] Shard files changed, reloading", space_key)

    with _cache_lock:
        cached = _shard_cache.get(space_key)
        if cached is not None and cached[1] == stamp:
            return cached[0]
        previous = cached[0] if cached is not None else None
        loaded = IndexManager(config, space_key=space_key)
        mgr: IndexManager | None = loaded
        try:
            # Force the load now, so the stamp matches what is in memory.
            _ = loaded.total_vectors
        except (ValueError, RuntimeError) as exc:
            logger.warning(
                "[%s] Shard not loaded (%s): %s. If this stays, rebuild it with "
                "polder-confluence-rebuild-index --space %s --force",
                space_key,
                exc,
                "the previous version stays in use" if previous else "it is skipped",
                space_key,
            )
            mgr = previous
        except OSError as exc:
            # Skipping a shard that was never loaded would hide its documents from the answer.
            if previous is None:
                raise
            logger.warning(
                "[%s] Shard files cannot be read now (%s): the previous version stays in use",
                space_key,
                exc,
            )
            # Not cached: the next question tries again.
            return previous
        # Also after a refusal: the next question must not read the same files again.
        _shard_cache[space_key] = (mgr, stamp)
        return mgr


def invalidate_shard_cache(space_key: str | None = None) -> None:
    """Drop cached shard(s). Used by tests and admin endpoints."""
    with _cache_lock:
        if space_key is None:
            _shard_cache.clear()
        else:
            _shard_cache.pop(space_key, None)


def _context_booster(query: str, weights: BoostWeights) -> Callable[[list[dict]], None]:
    """:func:`apply_context_boost` in the form ``hybrid_hits`` takes: it changes the hits in place.

    The original returns a boosted hit as a copy, and sorts. One hit at a time, so each copy
    goes back into the hit it came from.
    """

    def boost(hits: list[dict]) -> None:
        for hit in hits:
            hit.update(apply_context_boost([hit], query, weights)[0])

    return boost


def search(
    query: str,
    settings: Settings,
    k: int = 5,
    space_keys: list[str] | None = None,
) -> list[dict]:
    """Multi-shard search with an optional space restriction.

    Args:
        query: natural-language question.
        settings: application settings.
        k: number of results after the merge (global maximum).
        space_keys: optional list of space keys to search.
            None applies keyword routing to the query.
            An empty list searches every available shard.

    Returns:
        Result dicts with score, title, chunk text, and metadata, best first, at
        most k results. With hybrid search the fused rank decides the order, not
        the score.
    """
    config = settings.embeddings

    # Decide which spaces to search
    if space_keys is None:
        routed = route_query_to_spaces(query, settings)
    else:
        routed = space_keys if space_keys else None  # empty [] → None → all shards

    available = discover_shards(config)

    if routed is None:
        target_spaces = available
    else:
        # Intersect with the available shards; unknown keys are ignored
        target_spaces = [s for s in routed if s in available]
        if not target_spaces and routed:
            logger.info(
                "search: %d requested space(s) not among the %d available shard(s)",
                len(routed),
                len(available),
            )
            return []

    if not target_spaces:
        logger.info("search: no shards available, nothing to search")
        return []

    logger.info(
        "search: query routed to spaces %s (of %d available)",
        target_spaces,
        len(available),
    )

    # Embed the query once and reuse it across all shards.
    # get_query_embedder routes through the shared embedding server when
    # embeddings.service_url is set and healthy (the local model otherwise).
    embedder = get_query_embedder(config)
    q_emb = embedder.embed([query])

    # Fetch a wider field than we return: the context bonus below can only
    # rescue a page that is still in the candidate list. Cut off at k first,
    # and the winner is gone before the bonus counts.
    retrieval = getattr(settings, "retrieval", None)
    boost_cfg = getattr(retrieval, "boost", None)
    weights = BoostWeights.from_config(asdict(boost_cfg)) if boost_cfg else BoostWeights()
    factor = max(1, int(getattr(retrieval, "candidate_factor", 1) or 1))
    per_shard = k if weights.is_off() else k * factor

    shards: list[IndexManager] = []
    for space_key in target_spaces:
        mgr = _get_shard(config, space_key)
        if mgr is not None and mgr.total_vectors > 0:
            shards.append(mgr)

    hybrid = settings.search.hybrid
    if hybrid.enabled:
        # The same wider field for the dense side, for the same reason.
        cfg = replace(hybrid, dense_top_k=max(hybrid.dense_top_k, per_shard))
        fused = hybrid_hits(shards, query, q_emb, k, cfg, boost=_context_booster(query, weights))
        if not weights.is_off():
            logger.info("search: %s", summarize(fused))
        return fused

    all_hits: list[dict] = []
    for mgr in shards:
        hits = mgr.search_with_embedded_query(q_emb, k=per_shard)
        all_hits.extend(hits)
        logger.debug(
            "[%s] %d hits (top score=%.3f)",
            mgr.space_key,
            len(hits),
            hits[0]["score"] if hits else 0.0,
        )

    if weights.is_off():
        all_hits.sort(key=lambda h: h.get("score", 0.0), reverse=True)
        return all_hits[:k]

    boosted = apply_context_boost(all_hits, query, weights)
    logger.info("search: %s", summarize(boosted))
    return boosted[:k]


def rebuild_shard(settings: Settings, space_key: str, documents: list[dict]) -> int:
    """Rebuild one space shard from scratch.

    Wrapper around IndexManager.rebuild_from() for use from endpoints.
    Invalidates the cache so the server does a fresh load after the rewrite.
    """
    config = settings.embeddings
    mgr = IndexManager(config, space_key=space_key, hybrid=settings.search.hybrid.enabled)
    mgr.rebuild_from(documents)
    mgr.save()
    invalidate_shard_cache(space_key)
    logger.info("[%s] Rebuilt shard with %d vectors", space_key, mgr.total_vectors)
    return mgr.total_vectors
