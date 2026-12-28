"""Multi-shard semantic search with keyword-based DOMAIN routing.

Per-domain FAISS shards are loaded on demand, and again when one of their files
changes, so a rebuild by the subprocess is picked up without a server restart. The
query vector is computed once and fanned out to the selected shards.

Domain selection reuses the SAME keywords as classification (config
domains.known[*].keywords) — one taxonomy drives both learning and querying.

Hybrid search (``search.hybrid``, #296): next to the dense candidates, the keyword
index of each selected shard returns its BM25 candidates, and reciprocal rank
fusion orders the union. Both sides search exactly the same shards, so a keyword
hit can never come from a shard the dense side would not have searched. Each
side is one ranking over all selected shards: dense by (recency-boosted) score,
as before; keyword by BM25 score, whose term statistics are per shard (as with
shard-local IDF in other sharded engines). Every hit keeps a dense ``score``
(computed from its stored vector for a keyword-only hit), so a score floor
downstream means what it did; the fused ``rrf_score`` decides the order. A shard
whose keyword index is still being built, or whose keyword search fails, contributes
its dense candidates only.

Two kinds of hits keep a place whatever the fusion says (#513), because it ranks a chunk
halfway down both lists above the first of one list: the chunks with an exact code from the
question (:func:`polder_sdk.keyword_index.exact_codes`), which come first, and the best dense
hit. They carry ``pinned``. A code is looked up on its own, in the same shards and through the
same filters.

Question filters (``search.question_filters``, #437): a period or file type named in the
question (:mod:`polder_agent_filesystem.rag.question_filter`) filters both sides through the same
``accept`` hook, before candidates are counted. When the filter leaves no hit at all, the search
runs again without it and says so (``applied: false``): a misread question never comes back
empty. :func:`search_detailed` reports the filter; :func:`search` returns the hits only.

Neighboring chunks (``search.neighbors``, #435): after the final ranking,
:func:`attach_neighbors` merges the previous and next chunks of each hit's document into the
hit's ``chunk``, best hits first, within ``max_extra_chars`` per hit. The hit keeps its rank,
score, and ``chunk_index``; ``context_chunks`` lists the chunk indexes its text now spans. The
contract's ``text`` is simply longer, so fusion budgets it as any snippet (#318, #381).
"""

import logging
import os
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import numpy as np

from polder_agent_filesystem.config import (
    EmbeddingsConfig,
    HybridSearchConfig,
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
from polder_sdk.keyword_index import exact_codes, rrf_fuse
from polder_sdk.shard_files import ShardStamp, shard_stamp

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


#: One chunk across the searched shards: (position of the shard in the list, row in it).
HitKey = tuple[int, int]


def _accepted_dense_rows(
    mgr: IndexManager,
    q_emb: np.ndarray,
    n: int,
    accept: Callable[[IndexManager, int], bool] | None,
) -> list[tuple[int, float]]:
    """The ``n`` best dense rows that ``accept`` keeps; the net widens past filtered rows."""
    if accept is None:
        return mgr.dense_rows(q_emb, n)
    total = mgr.total_vectors
    ask = min(total, n)
    while True:
        rows = [(row, score) for row, score in mgr.dense_rows(q_emb, ask) if accept(mgr, row)]
        if len(rows) >= n or ask >= total:
            return rows[:n]
        ask = min(total, ask * 2)


def _exact_code_keys(
    shards: list[IndexManager],
    query: str,
    places: int,
    limit: int,
    cfg: HybridSearchConfig,
    accept: Callable[[IndexManager, int], bool] | None,
    order: Callable[[HitKey], tuple[float, float]],
) -> list[HitKey]:
    """Up to ``places`` chunks that hold an exact code of ``query``, one per document and code.

    Each code is searched on its own, so the other words of the question cannot push it out.
    ``order`` ranks its finds, highest first; the codes take turns.
    """
    codes = exact_codes(
        query,
        min_digits=cfg.exact_code_min_digits,
        min_number_digits=cfg.exact_number_min_digits,
        max_codes=places,
    )
    finds: list[list[HitKey]] = []
    for code in codes:
        found: list[HitKey] = []
        for s, mgr in enumerate(shards):
            shard_accept = None if accept is None else (lambda row, m=mgr: accept(m, row))
            try:
                found += [(s, row) for row, _ in mgr.phrase_rows(code, limit, shard_accept)]
            except (sqlite3.Error, MemoryError) as exc:
                # No question text in the log, and a code is question text.
                logger.warning(
                    "[%s] exact code search failed (%s): skipped for this shard",
                    mgr.domain,
                    type(exc).__name__,
                )
        finds.append(sorted(found, key=order, reverse=True))

    chosen: list[HitKey] = []
    # Documents are counted per code: a register can hold each code in another chunk.
    queues: list[tuple[Iterator[HitKey], set[str | HitKey]]] = [(iter(f), set()) for f in finds]
    while queues and len(chosen) < places:
        queue, documents = queues.pop(0)
        for key in queue:
            # A record without a document key counts as a document of its own.
            document = shards[key[0]].doc_key_of(key[1]) or key
            if document in documents:
                continue
            documents.add(document)
            if key not in chosen:  # else it has its place for another code already
                chosen.append(key)
                queues.append((queue, documents))
                break
    return chosen


def _select(
    fused: list[HitKey], exact: list[HitKey], dense_first: HitKey | None, k: int
) -> list[HitKey]:
    """``k`` of the hits: the exact chunks, then the fused order, with ``dense_first`` in it.

    With one place there is no room for both: the exact chunk has it, else the best fused hit.
    """
    exact = exact[:k]
    keep_dense = dense_first is not None and k > 1 and dense_first not in exact
    if keep_dense:
        exact = exact[: k - 1]
    taken = set(exact)
    chosen = exact + [key for key in fused if key not in taken][: k - len(exact)]
    if keep_dense and dense_first is not None and dense_first not in chosen:
        chosen[-1] = dense_first  # never an exact chunk: those have at most k - 1 places
    return chosen


def hybrid_hits(
    shards: list[IndexManager],
    query: str,
    q_emb: np.ndarray,
    k: int,
    cfg: HybridSearchConfig,
    *,
    boost: Callable[[list[dict]], None] = lambda hits: None,
    accept: Callable[[IndexManager, int], bool] | None = None,
) -> list[dict]:
    """Up to ``k`` hits from ``shards``: dense and keyword candidates fused with RRF.

    ``accept(shard, row)`` filters both sides alike, before their candidates are counted;
    the caller filters nothing afterwards. ``boost`` adjusts dense scores in place (the
    recency boost) before the dense ranking is made, and is applied to keyword-only hits
    too, so every ``score`` means the same. Hits come out best first: the chunks with an exact
    code from the question, then the fused order, in which the best dense hit always keeps a
    place (the last one when the fusion ranked it lower). They carry ``rrf_score`` (0.0 for a
    chunk only the code found), ``bm25_score`` when the keyword side found them, and
    ``pinned`` (``"exact_code"`` or ``"first_dense"``) when their place is guaranteed.
    """
    n_dense = max(k, cfg.dense_top_k)
    n_keyword = max(k, cfg.bm25_top_k)

    dense: dict[HitKey, dict] = {}
    for s, mgr in enumerate(shards):
        for row, score in _accepted_dense_rows(mgr, q_emb, n_dense, accept):
            dense[(s, row)] = {**mgr.record(row), "score": score}
    dense_hits = list(dense.values())
    boost(dense_hits)
    dense_ranking = sorted(dense, key=lambda key: dense[key].get("score", 0.0), reverse=True)
    dense_ranking = dense_ranking[:n_dense]

    keyword: dict[HitKey, float] = {}
    for s, mgr in enumerate(shards):
        shard_accept = None if accept is None else (lambda row, m=mgr: accept(m, row))
        try:
            rows = mgr.keyword_rows(query, n_keyword, shard_accept, max_terms=cfg.max_query_terms)
        except (sqlite3.Error, MemoryError) as exc:
            # The dense side of this shard still answers. No question text in the log.
            logger.warning(
                "[%s] keyword search failed (%s): dense results only for this shard",
                mgr.domain,
                type(exc).__name__,
            )
            continue
        for row, bm25 in rows:
            keyword[(s, row)] = bm25
    keyword_ranking = sorted(keyword, key=lambda key: keyword[key], reverse=True)[:n_keyword]

    fused = rrf_fuse([dense_ranking, keyword_ranking], k=cfg.rrf_k)
    rrf_scores = dict(fused)

    def order(key: HitKey) -> tuple[float, float]:
        # The dense score breaks ties: unlike BM25 it compares across shards.
        hit = dense.get(key)
        similarity = shards[key[0]].similarity(q_emb, key[1]) if hit is None else hit["score"]
        return rrf_scores.get(key, 0.0), similarity

    places = min(cfg.exact_code_places, k)
    exact = _exact_code_keys(shards, query, places, n_keyword, cfg, accept, order) if places else []
    dense_first = dense_ranking[0] if cfg.keep_first_dense and dense_ranking else None
    pinned = {} if dense_first is None else {dense_first: "first_dense"}
    pinned |= dict.fromkeys(exact, "exact_code")

    hits: list[dict] = []
    keyword_only: list[dict] = []
    for key in _select([key for key, _ in fused], exact, dense_first, k):
        hit = dense.get(key)
        if hit is None:
            mgr = shards[key[0]]
            hit = {**mgr.record(key[1]), "score": mgr.similarity(q_emb, key[1])}
            keyword_only.append(hit)
        hit["rrf_score"] = rrf_scores.get(key, 0.0)
        if key in keyword:
            hit["bm25_score"] = keyword[key]
        if key in pinned:
            hit["pinned"] = pinned[key]
        hits.append(hit)
    boost(keyword_only)
    logger.debug(
        "hybrid search: %d dense + %d keyword candidates, %d with an exact code -> %d hits "
        "(%d not from the dense side)",
        len(dense_ranking),
        len(keyword_ranking),
        len(exact),
        len(hits),
        len(keyword_only),
    )
    return hits


#: Shorter common text at the seam of two neighbors is not taken for the chunk overlap: two
#: paragraphs may end and begin alike by chance; the overlap of a split is far longer.
_MIN_OVERLAP = 16


def _chunk_body(chunk: str, title: str) -> tuple[str, str]:
    """``(heading, body)`` of a chunk: the ``### title`` line every chunk of a titled document
    starts with (index_manager._build_chunks), and the rest."""
    heading = f"### {title}\n\n" if title else ""
    if heading and chunk.startswith(heading):
        return heading, chunk[len(heading) :]
    return "", chunk


def _join_chunks(left: str, right: str, max_overlap: int) -> str:
    """``left`` then ``right``, with the overlap of a split paragraph kept once.

    A paragraph split into chunks repeats the end of one chunk at the start of the next
    (``chunk_overlap_chars``); the two join without a separator, as the paragraph read. Chunks
    from different paragraphs share no such seam and are joined by a blank line.
    """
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
        title = str(hit.get("title") or "")
        heading, text = _chunk_body(str(hit.get("chunk") or ""), title)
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
                _, body = _chunk_body(str(mgr.record_value(neighbor, "chunk") or ""), title)
                if side > 0:
                    merged = _join_chunks(text, body, max_overlap)
                else:
                    merged = _join_chunks(body, text, max_overlap)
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
                for row, score in _accepted_dense_rows(mgr, q_emb, k, accept)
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
