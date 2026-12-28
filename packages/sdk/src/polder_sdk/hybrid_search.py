"""Dense and keyword (BM25) search over an agent's shards, fused into one ranking.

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

An agent calls :func:`hybrid_hits` with its open shards, each a
:class:`polder_sdk.shard_index.ShardIndex`. Routing, the shard cache, and question filters stay
with the agent. Log lines go to the shard's ``logger``, so they end up in the agent's log file.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from polder_sdk.keyword_index import exact_codes, rrf_fuse

if TYPE_CHECKING:
    # For the annotations only: an agent's configuration module imports this one.
    import numpy as np

    from polder_sdk.shard_index import ShardIndex

logger = logging.getLogger(__name__)


@dataclass
class HybridSearchConfig:
    """Keyword (BM25) search next to the dense search, merged by reciprocal rank fusion (#296).

    Dense retrieval misses exact tokens such as invoice numbers, years and surnames; the
    keyword index of each shard matches them. Both sides return their best candidates, and
    reciprocal rank fusion orders the union. Off: the search is dense-only, as before.
    No re-embedding is needed to switch it either way.
    """

    enabled: bool = True
    # Candidates the dense side contributes to the fusion (at least the requested top_k).
    dense_top_k: int = 20
    # Candidates the keyword side contributes to the fusion (at least the requested top_k).
    bm25_top_k: int = 20
    # The constant k of reciprocal rank fusion: score = sum of 1 / (rrf_k + rank). A larger
    # value flattens the difference between the first places of each list.
    rrf_k: int = 60
    # At most this many terms of a question go into the keyword query.
    max_query_terms: int = 32
    # Chunks with an exact code from the question (an invoice number) come first: at most this
    # many places, one per document and code (#513). 0 = off.
    exact_code_places: int = 3
    # A word with letters is a code when it has this many digits in a row, a year not counted.
    exact_code_min_digits: int = 3
    # The same for a word of digits only, so an ordinary number is not taken for a code.
    exact_number_min_digits: int = 6
    # The best dense hit always keeps a place, also when the fusion ranks it past top_k (#513).
    keep_first_dense: bool = True


def validate_hybrid_config(hybrid: HybridSearchConfig) -> HybridSearchConfig:
    """Validate ``search.hybrid``: counts at least 1, rrf_k and exact_code_places 0+.

    Returns ``hybrid`` itself; raises ``ValueError`` with the setting's name.
    """
    for name in ("enabled", "keep_first_dense"):
        if not isinstance(getattr(hybrid, name), bool):
            raise ValueError(f"search.hybrid.{name} must be true or false")
    for name in (
        "dense_top_k",
        "bm25_top_k",
        "max_query_terms",
        "exact_code_min_digits",
        "exact_number_min_digits",
    ):
        value = getattr(hybrid, name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"search.hybrid.{name} must be a whole number of at least 1")
    for name in ("rrf_k", "exact_code_places"):
        value = getattr(hybrid, name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"search.hybrid.{name} must be a whole number of 0 or more")
    return hybrid


#: One chunk across the searched shards: (position of the shard in the list, row in it).
HitKey = tuple[int, int]


def accepted_dense_rows[S: ShardIndex](
    mgr: S,
    q_emb: np.ndarray,
    n: int,
    accept: Callable[[S, int], bool] | None,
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


def _exact_code_keys[S: ShardIndex](
    shards: Sequence[S],
    query: str,
    places: int,
    limit: int,
    cfg: HybridSearchConfig,
    accept: Callable[[S, int], bool] | None,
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
                mgr.logger.warning(
                    "[%s] exact code search failed (%s): skipped for this shard",
                    mgr.shard_key,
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


def hybrid_hits[S: ShardIndex](
    shards: Sequence[S],
    query: str,
    q_emb: np.ndarray,
    k: int,
    cfg: HybridSearchConfig,
    *,
    boost: Callable[[list[dict[str, Any]]], None] = lambda hits: None,
    accept: Callable[[S, int], bool] | None = None,
) -> list[dict[str, Any]]:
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

    dense: dict[HitKey, dict[str, Any]] = {}
    for s, mgr in enumerate(shards):
        for row, score in accepted_dense_rows(mgr, q_emb, n_dense, accept):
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
            mgr.logger.warning(
                "[%s] keyword search failed (%s): dense results only for this shard",
                mgr.shard_key,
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

    hits: list[dict[str, Any]] = []
    keyword_only: list[dict[str, Any]] = []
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
    log = shards[0].logger if shards else logger
    log.debug(
        "hybrid search: %d dense + %d keyword candidates, %d with an exact code -> %d hits "
        "(%d not from the dense side)",
        len(dense_ranking),
        len(keyword_ranking),
        len(exact),
        len(hits),
        len(keyword_only),
    )
    return hits
