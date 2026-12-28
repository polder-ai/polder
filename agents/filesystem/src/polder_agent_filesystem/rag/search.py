"""Multi-shard semantic search with keyword-based DOMAIN routing.

Per-domain FAISS shards are loaded on demand, and again when one of their files
changes, so a rebuild by the subprocess is picked up without a server restart. The
query vector is computed once and fanned out to the selected shards.

Domain selection reuses the SAME keywords as classification (config
domains.known[*].keywords) — one taxonomy drives both learning and querying.

Hybrid search (``search.hybrid``, #296) is shared with the other agents: see
:mod:`polder_sdk.hybrid_search`. Both sides search exactly the selected shards.

Question filters (``search.question_filters``, #437): a period or file type named in the
question (:mod:`polder_agent_filesystem.rag.question_filter`) filters both sides through the same
``accept`` hook, before candidates are counted. When the filter leaves no hit at all, the search
runs again without it and says so (``applied: false``): a misread question never comes back
empty. :func:`search_detailed` reports the filter; :func:`search` returns the hits only.

Neighboring chunks (``search.neighbors``, #435): after the final ranking,
:func:`attach_neighbors` merges the previous and next chunks of each hit's document into the
hit's ``chunk``, best hits first, within ``max_extra_chars`` per hit. The hit keeps its rank,
score, and ``chunk_index``; its header names the section the longer text starts in (#297), and
``context_chunks`` lists the chunk indexes its text now spans. The
contract's ``text`` is simply longer, so fusion budgets it as any snippet (#318, #381).
"""

import logging
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import numpy as np

from polder_agent_filesystem.config import (
    EmbeddingsConfig,
    NeighborsConfig,
    RecencyBoostConfig,
    Settings,
)
from polder_agent_filesystem.links import build_file_url, display_path
from polder_agent_filesystem.rag.embedder import get_query_embedder
from polder_agent_filesystem.rag.index_manager import (
    IndexManager,
    _shard_paths,
    doc_key_for_record,
)
from polder_agent_filesystem.rag.question_filter import QuestionFilter, recognize
from polder_sdk.hybrid_search import HitKey, accepted_dense_rows
from polder_sdk.hybrid_search import hybrid_hits as hybrid_hits  # for projects/search.py
from polder_sdk.shard_files import ShardStamp, shard_stamp
from polder_sdk.structure_chunks import CHUNK_CONTEXT_FIELD, CHUNK_REPEATED_FIELD, split_header

logger = logging.getLogger("filesystem.rag.search")


def apply_recency_boost(
    hits: list[dict], cfg: RecencyBoostConfig, now_ts: float | None = None
) -> None:
    """Boost scores of recent documents in place (raw score kept alongside).

    multiplier = 1 + weight * 0.5 ** (age_days / half_life_days) — a brand-new
    document gets at most `weight` extra; the bonus halves every half-life.
    Semantic similarity stays dominant; this only breaks near-ties in favor
    of documents more likely to be current.
    """
    if not cfg.enabled or cfg.weight <= 0:
        return
    now = now_ts if now_ts is not None else time.time()
    for h in hits:
        h["raw_score"] = h.get("score", 0.0)
        mtime = h.get("mtime")
        if not mtime:
            continue
        age_days = max(0.0, (now - float(mtime)) / 86400.0)
        multiplier = 1.0 + cfg.weight * (0.5 ** (age_days / cfg.half_life_days))
        h["score"] = h["raw_score"] * multiplier


# shard file path -> (IndexManager, stamp of the two shard files when loaded). None: the
# files do not belong together, and there is no earlier version. Keyed by the
# path of the .faiss file, not by the domain: a project shard must never be served
# for a domain shard that happens to share its name, or the other way round.
# _shard_cache holds the domain shards: a fixed handful, kept until invalidated.
# _bounded_cache holds the shards loaded with a ``max_cached`` bound (the project
# shards, projects/search.py): there may be any number of them, so the least
# recently used one leaves once the bound is reached. A bounded shard is read from
# disk outside _cache_lock, so one slow load never holds up the searches of other
# projects; _cache_generation, bumped by every invalidation and eviction, tells such
# a load that its shard was dropped meanwhile and must not be cached.
_shard_cache: dict[str, tuple[IndexManager | None, ShardStamp]] = {}
_bounded_cache: OrderedDict[str, tuple[IndexManager | None, ShardStamp]] = OrderedDict()
_cache_lock = threading.Lock()
_cache_generation = 0


def _cache_key(index_path: Path) -> str:
    return os.path.normcase(os.path.abspath(index_path))


def discover_shards(config: EmbeddingsConfig) -> list[str]:
    """Find all domain keys with a shard on disk ({prefix}_*.faiss)."""
    index_dir = Path(config.index_dir)
    prefix = config.index_prefix
    expected = f"{prefix}_"
    domains = []
    for path in sorted(index_dir.glob(f"{prefix}_*.faiss")):
        stem = path.stem
        if stem.startswith(expected):
            domain = stem[len(expected) :]
            if domain:
                domains.append(domain)
    return domains


def route_query_to_domains(query: str, settings: Settings) -> list[str] | None:
    """Match query keywords against the domain taxonomy.

    Returns a sorted list of domain keys, or None for "search all shards".
    """
    q_lower = query.lower()
    matched: set[str] = set()
    for d in settings.domains.known:
        if any(kw.lower() in q_lower for kw in d.keywords):
            matched.add(d.key)

    if not matched:
        return None if settings.routing.fallback_all_domains else []

    available = set(discover_shards(settings.embeddings))
    overlap = matched & available
    if not overlap and settings.routing.fallback_all_domains:
        return None
    return sorted(overlap)


def _get_shard(
    config: EmbeddingsConfig, domain: str, *, max_cached: int | None = None
) -> IndexManager | None:
    """Fetch a cached IndexManager; a change of either shard file invalidates the entry.

    With ``max_cached`` the shard lives in the bounded LRU cache, which keeps at most that
    many shards; without it, in the unbounded cache of the domain shards. Files that cannot
    be opened leave the version loaded before in use, and raise without one.
    """
    index_path, meta_path = _shard_paths(config, domain)
    stamp = shard_stamp(index_path, meta_path)
    if stamp is None:
        return None
    key = _cache_key(index_path)
    if max_cached is not None:
        return _get_bounded_shard(config, domain, key, stamp, max(1, max_cached))

    cached = _shard_cache.get(key)
    if cached is not None and cached[1] == stamp:
        return cached[0]

    with _cache_lock:
        cached = _shard_cache.get(key)
        if cached is not None and cached[1] == stamp:
            return cached[0]
        previous = cached[0] if cached is not None else None
        try:
            mgr = _load_shard(
                config,
                domain,
                previous,
                f"polder-filesystem-rebuild-index --domain {domain} --force",
            )
        except OSError as exc:
            return _previous_or_raise(domain, previous, exc)
        _shard_cache[key] = (mgr, stamp)
        return mgr


def _load_shard(
    config: EmbeddingsConfig,
    domain: str,
    previous: IndexManager | None,
    repair_command: str | None,
) -> IndexManager | None:
    """Read one shard from disk; ``previous`` when its files do not belong together.

    That is the case while a rebuild swaps them, or after one crashed in between. The caller
    caches the outcome under the files' stamp either way, so a refused shard is not read again
    for every question. Without ``repair_command`` (a project shard) the next upload repairs it.
    An ``OSError`` (a file that cannot be opened) passes through: it must not be cached.
    """
    mgr = IndexManager(config, domain=domain)
    try:
        _ = mgr.total_vectors  # force load so the stamp matches memory
    except (ValueError, RuntimeError) as exc:
        logger.warning(
            "[%s] Shard not loaded (%s): %s.%s",
            domain,
            exc,
            "the previous version stays in use" if previous else "it is skipped",
            f" If this stays, rebuild it with {repair_command}" if repair_command else "",
        )
        return previous
    return mgr


def _previous_or_raise(domain: str, previous: IndexManager | None, exc: OSError) -> IndexManager:
    """``previous`` for a shard that cannot be read now; raises ``exc`` without one.

    Skipping a shard that was never loaded would hide its documents from the answer. The caller
    does not cache this outcome, so the next question reads the files again.
    """
    if previous is None:
        raise exc
    logger.warning(
        "[%s] Shard files cannot be read now (%s): the previous version stays in use", domain, exc
    )
    return previous


def _get_bounded_shard(
    config: EmbeddingsConfig, domain: str, key: str, stamp: ShardStamp, max_cached: int
) -> IndexManager | None:
    """The LRU side of :func:`_get_shard`.

    Every cache access reorders, so it is locked; the load from disk is not. Two searches
    that load the same shard at once both read it, and the first one in the cache is kept for
    both (the other copy is garbage). A shard loaded while any invalidation or eviction ran
    serves its own search but is not cached; the next search loads it again.
    """
    with _cache_lock:
        seen = _bounded_cache.get(key)
        if seen is not None and seen[1] == stamp:
            _bounded_cache.move_to_end(key)
            return seen[0]
        generation = _cache_generation
    previous = seen[0] if seen is not None else None
    try:
        mgr = _load_shard(config, domain, previous, None)
    except OSError as exc:
        with _cache_lock:
            cached = _bounded_cache.get(key)
            dropped = cached is None and generation != _cache_generation
        if cached is not None and cached[0] is not None:
            previous = cached[0]  # what another search cached meanwhile
        elif dropped:
            previous = None  # its project may be gone: do not answer from memory
        return _previous_or_raise(domain, previous, exc)
    with _cache_lock:
        cached = _bounded_cache.get(key)
        # Another search replaced the entry meanwhile. Keep its copy of the same version, or when
        # this load was refused; its refusal or its older version must not hide what loaded here.
        if (
            cached is not None
            and cached is not seen
            and (mgr is previous or (cached[0] is not None and cached[1] == stamp))
        ):
            _bounded_cache.move_to_end(key)
            return cached[0]
        if generation != _cache_generation:
            return mgr
        _bounded_cache[key] = (mgr, stamp)
        _bounded_cache.move_to_end(key)
        while len(_bounded_cache) > max_cached:
            _bounded_cache.popitem(last=False)
        return mgr


def invalidate_shard_cache(
    domain: str | None = None, config: EmbeddingsConfig | None = None
) -> None:
    """Drop cached shards: all of them, or one ``domain``'s shard of ``config``.

    ``config`` defaults to nothing in particular, so a bare ``domain`` drops that domain's
    shard in every index directory that is cached.
    """
    global _cache_generation
    with _cache_lock:
        _cache_generation += 1
        for cache in (_shard_cache, _bounded_cache):
            if domain is None:
                cache.clear()
            elif config is not None:
                cache.pop(_cache_key(_shard_paths(config, domain)[0]), None)
            else:
                for key in [
                    k for k, (mgr, _) in cache.items() if mgr is None or mgr.domain == domain
                ]:
                    del cache[key]


def evict_shards_under(directory: str | Path) -> int:
    """Drop every cached shard whose file lies in ``directory`` or below it.

    Used before a project directory is removed: the cache must neither keep serving the
    deleted shard nor hold it in memory.
    """
    global _cache_generation
    prefix = _cache_key(Path(directory))
    evicted = 0
    with _cache_lock:
        _cache_generation += 1
        for cache in (_shard_cache, _bounded_cache):
            keys = [k for k in cache if k == prefix or k.startswith(prefix + os.sep)]
            for key in keys:
                del cache[key]
            evicted += len(keys)
    return evicted


#: Shorter common text at the seam of two neighbors is not taken for the chunk overlap: two
#: paragraphs may end and begin alike by chance; the overlap of a split is far longer.
_MIN_OVERLAP = 16


def _chunk_body(record: dict) -> tuple[str, str, int]:
    """``(header, body, repeated)`` of a chunk record.

    The header is the ``### title``, ``Section:`` and ``Date:`` lines above the text
    (index_manager._build_chunks); the first ``repeated`` characters of the body repeat an
    earlier chunk of the document (a page marker, the header row of a table).
    """
    header, body = split_header(record)
    repeated = record.get(CHUNK_REPEATED_FIELD)
    return header, body, repeated if isinstance(repeated, int) else 0


def _join_chunks(left: str, right: str, max_overlap: int, repeated: int = 0) -> str:
    """``left`` then ``right``, with the overlap of a split paragraph kept once.

    A paragraph split into chunks repeats the end of one chunk at the start of the next
    (``chunk_overlap_chars``); the two join without a separator, as the paragraph read. Chunks
    from different paragraphs share no such seam and are joined by a blank line. What ``right``
    repeats at its start (``repeated`` characters) is left out: it goes on where ``left`` ends.
    """
    if repeated:
        return f"{left}\n{right[repeated:]}"
    for n in range(min(len(left), len(right), max_overlap), _MIN_OVERLAP - 1, -1):
        if left.endswith(right[:n]):
            return left + right[n:]
    return f"{left}\n\n{right}"


def _locate(hit: dict, shards: list[IndexManager]) -> HitKey | None:
    """The shard and row a hit came from, found by its document and chunk index."""
    doc_key = hit.get("doc_key") or doc_key_for_record(hit)
    index = hit.get("chunk_index")
    if not doc_key or isinstance(index, bool) or not isinstance(index, int):
        return None
    for s, mgr in enumerate(shards):
        row = mgr.row_of(str(doc_key), index)
        if row is not None and mgr.record_value(row, "chunk") == hit.get("chunk"):
            return s, row
    return None


def attach_neighbors(
    hits: list[dict],
    shards: list[IndexManager],
    cfg: NeighborsConfig,
    accept: Callable[[IndexManager, int], bool] | None = None,
) -> None:
    """Merge the neighboring chunks of each hit into its ``chunk``, in place (#435).

    Up to ``cfg.window`` chunks on each side, nearest first and the next chunk before the
    previous one at each distance, while the hit's added text stays within
    ``cfg.max_extra_chars``. Hits are handled in their order (best first), and a chunk is
    shown once: a neighbor that is itself a hit, or already merged into a better hit, ends the
    growth on that side, as does a missing chunk, one ``accept`` rejects, and one that does not
    fit. So the text stays one continuous passage of one document. The hit keeps its rank,
    scores, and ``chunk_index``; ``context_chunks`` lists the chunk indexes of its text.
    """
    if cfg.window <= 0 or cfg.max_extra_chars <= 0 or not hits:
        return
    located = [_locate(hit, shards) for hit in hits]
    used: set[HitKey] = {key for key in located if key is not None}
    added = 0
    for hit, key in zip(hits, located, strict=True):
        if key is None:
            continue
        s, row = key
        mgr = shards[s]
        heading, text, repeated = _chunk_body(hit)
        max_chars = int(getattr(mgr.config, "chunk_max_chars", 0) or 0)
        max_overlap = max(int(getattr(mgr.config, "chunk_overlap_chars", 0) or 0), max_chars // 3)
        budget = cfg.max_extra_chars
        indexes = [hit["chunk_index"]]
        open_sides = {1: True, -1: True}
        for distance in range(1, cfg.window + 1):
            for side in (1, -1):
                if not open_sides[side]:
                    continue
                neighbor = mgr.neighbor_row(row, side * distance)
                if (
                    neighbor is None
                    or (s, neighbor) in used
                    or (accept is not None and not accept(mgr, neighbor))
                ):
                    open_sides[side] = False
                    continue
                above, body, again = _chunk_body(mgr.record(neighbor))
                if side > 0:
                    merged = _join_chunks(text, body, max_overlap, again)
                else:
                    merged = _join_chunks(body, text, max_overlap, repeated)
                cost = len(merged) - len(text)
                if cost > budget:
                    open_sides[side] = False
                    continue
                budget -= cost
                text = merged
                used.add((s, neighbor))
                neighbor_index = mgr.record_value(neighbor, "chunk_index")
                if side > 0:
                    indexes.append(neighbor_index)
                else:
                    indexes.insert(0, neighbor_index)
                    # The passage now starts in this chunk: its section is the one to name. The
                    # headings of later sections are in the text.
                    heading, repeated = above, again
        if len(indexes) > 1:
            hit["chunk"] = heading + text
            hit["context_chunks"] = indexes
            added += len(indexes) - 1
    logger.debug("neighbors: %d chunk(s) merged into %d hit(s)", added, len(hits))


@dataclass
class SearchOutcome:
    """The hits of one search and the question filter it recognized, if any.

    ``question_filter`` is the wire form of :meth:`QuestionFilter.describe`: ``None`` when the
    question names no period or file type, or the filters are off.
    """

    hits: list[dict]
    question_filter: dict[str, Any] | None = None


def search(
    query: str, settings: Settings, k: int = 5, domains: list[str] | None = None
) -> list[dict]:
    """Multi-shard search with optional explicit domain restriction; the hits of
    :func:`search_detailed`.
    """
    return search_detailed(query, settings, k, domains).hits


def _record_accept(qfilter: QuestionFilter) -> Callable[[IndexManager, int], bool]:
    """``accept(shard, row)`` for :func:`hybrid_hits`: reads fields without copying the record."""
    matches = qfilter.matcher()
    return lambda mgr, row: matches(lambda key: mgr.record_value(row, key))


def _dense_hits(
    shards: list[IndexManager],
    q_emb: np.ndarray,
    k: int,
    settings: Settings,
    accept: Callable[[IndexManager, int], bool] | None,
) -> list[dict]:
    """The dense-only search: the best ``k`` per shard, recency-boosted, best ``k`` overall."""
    all_hits: list[dict] = []
    for mgr in shards:
        if accept is None:
            all_hits.extend(mgr.search_with_embedded_query(q_emb, k=k))
        else:
            all_hits.extend(
                {**mgr.record(row), "score": score}
                for row, score in accepted_dense_rows(mgr, q_emb, k, accept)
            )
    apply_recency_boost(all_hits, settings.search.recency_boost)
    all_hits.sort(key=lambda h: h.get("score", 0.0), reverse=True)
    return all_hits[:k]


def search_detailed(
    query: str,
    settings: Settings,
    k: int = 5,
    domains: list[str] | None = None,
    *,
    today: date | None = None,
) -> SearchOutcome:
    """Multi-shard search with optional explicit domain restriction.

    Hits carry url/path fields built from the links config so the UI can
    render clickable sources. ``today`` anchors relative periods in the question (default:
    this computer's date).
    """
    config = settings.embeddings
    routed = route_query_to_domains(query, settings) if domains is None else (domains or None)
    available = discover_shards(config)

    if routed is None:
        targets = available
    else:
        targets = [d for d in routed if d in available]
        if not targets and routed:
            logger.info(
                "search: requested domains %s have no shards (available %s)", routed, available
            )
            return SearchOutcome([])

    if not targets:
        logger.info("search: no shards available")
        return SearchOutcome([])

    logger.info("search: routed to domains %s (of %d available)", targets, len(available))

    qfilter = (
        recognize(query, today) if settings.search.question_filters.enabled else QuestionFilter()
    )

    # get_query_embedder routes via the shared embedding-server when
    # embeddings.service_url is set and healthy (local model otherwise).
    embedder = get_query_embedder(config)
    q_emb = embedder.embed([query])

    shards = [
        mgr
        for mgr in (_get_shard(config, domain) for domain in targets)
        if mgr is not None and mgr.total_vectors > 0
    ]

    def run(accept: Callable[[IndexManager, int], bool] | None) -> list[dict]:
        if settings.search.hybrid.enabled:
            return hybrid_hits(
                shards,
                query,
                q_emb,
                k,
                settings.search.hybrid,
                boost=lambda batch: apply_recency_boost(batch, settings.search.recency_boost),
                accept=accept,
            )
        return _dense_hits(shards, q_emb, k, settings, accept)

    question_filter: dict[str, Any] | None = None
    accept: Callable[[IndexManager, int], bool] | None = None
    if qfilter:
        accept = _record_accept(qfilter)
        hits = run(accept)
        applied = bool(hits)
        if not applied:
            # A misread question must never empty the answer: search as if it named nothing.
            logger.info("search: the question filter matched no document; searching unfiltered")
            accept = None
            hits = run(None)
        question_filter = qfilter.describe(applied=applied)
        logger.debug("search: question filter %s", question_filter)
    else:
        hits = run(None)

    # The same filter as the hits: a neighbor the filter would reject is never added.
    attach_neighbors(hits, shards, settings.search.neighbors, accept)

    for h in hits:
        # How the chunk was built, not part of the answer: the header lines are in its text.
        h.pop(CHUNK_CONTEXT_FIELD, None)
        h.pop(CHUNK_REPEATED_FIELD, None)
        abspath = h.get("abspath", "")
        if abspath:
            h["url"] = build_file_url(abspath, settings.links)
            h["path"] = display_path(abspath, settings.links)
        # Back-compat: shards built before the date columns lack the ISO field
        if not h.get("modified_at") and h.get("mtime"):
            h["modified_at"] = datetime.fromtimestamp(float(h["mtime"]), tz=UTC).date().isoformat()
        # Always present, so a client never has to branch on whether the
        # shard predates image harvesting.
        h["images"] = h.get("images") or []
    return SearchOutcome(hits, question_filter)
