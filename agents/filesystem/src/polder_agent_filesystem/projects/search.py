"""Search one project's shard.

Opens only ``<project>/index/``, never a domain shard, and the domain search never sees a
project shard: ``rag.search.discover_shards`` lists only the top of ``embeddings.index_dir``, and
the shard cache is keyed by file path, so a project shard can never stand in for a domain shard
of the same name. Project shards live in the cache's bounded part: at most
``projects.shard_cache_size`` of them stay loaded, the least recently searched leaves first.

Only documents that are ``ready`` right now count. A deleted document leaves the database in the
same transaction that deletes it, so its vectors, which stay in the shard until the next job
compacts it, are dropped here from that moment on. Because those dropped hits would otherwise
eat into ``top_k``, the shard is asked for more hits than needed and asked again with a wider
net until ``top_k`` survive or the shard is exhausted.

Every document gets a turn (#318): a question about all documents of a project ("the average
over the year") matches each of them about equally, so plain top-k by score would keep the
chunks of a few documents and leave others out at random. The best chunk of each document is
taken first, best document first, then the remaining places go by score. The net widens until
it holds ``min(top_k, ready documents)`` distinct documents or the shard is exhausted.

With ``search.hybrid.enabled`` (#296) the candidates are the dense and keyword (BM25) hits
fused by reciprocal rank fusion (``rag.search.hybrid_hits``). The ``ready`` filter applies to
both sides before their candidates are counted, so a keyword hit can never bring back a deleted
document, and the order of the fused hits decides which chunk of a document comes first. The
chunks with an exact code from the question and the best dense hit (``pinned``, #513) keep their
place here too.

With ``search.neighbors.window`` above 0 (#435) the chosen hits' texts take in the neighboring
chunks of the same document (``rag.search.attach_neighbors``), again only from ready documents.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Any

from polder_agent_filesystem.config import Settings
from polder_agent_filesystem.projects.store import (
    SHARD_DOMAIN,
    ProjectStore,
    embeddings_config,
    open_project_db,
)
from polder_agent_filesystem.rag import search as search_mod
from polder_agent_filesystem.rag.embedder import get_query_embedder

logger = logging.getLogger("filesystem.projects.search")

#: First request to the shard asks for this many times ``top_k`` hits.
_OVERSAMPLE = 4


def search_project(
    settings: Settings, project_id: str, query: str, top_k: int
) -> list[dict[str, Any]]:
    """Up to ``top_k`` hits from one project, best first, in the agent contract's shape.

    Each hit: ``{"documentId", "chunkId", "text", "score", "metadata"}``. ``metadata`` holds the
    file type only; no path ever leaves the agent. An unknown project or an empty shard
    yields no hits.
    """
    paths = ProjectStore(settings.projects).paths(project_id)
    try:
        with open_project_db(paths.db_path, create=False) as db:
            ready = db.ready_ids()
    except sqlite3.OperationalError:
        return []  # no such project (or it is being removed)
    if not ready:
        return []

    mgr = search_mod._get_shard(
        embeddings_config(settings, paths),
        SHARD_DOMAIN,
        max_cached=settings.projects.shard_cache_size,
    )
    if mgr is None or mgr.total_vectors == 0:
        return []

    q_emb = get_query_embedder(settings.embeddings).embed([query])
    total = mgr.total_vectors
    wanted_documents = min(top_k, len(ready))
    k = min(total, max(top_k * _OVERSAMPLE, top_k))
    hybrid = settings.search.hybrid
    # Hybrid hits come best first; sorting them again would undo the places of the pinned ones.
    rank_key = None if hybrid.enabled else "score"

    def is_ready(shard: Any, row: int) -> bool:
        return shard.record_value(row, "document_id") in ready

    while True:
        if hybrid.enabled:
            hits = search_mod.hybrid_hits([mgr], query, q_emb, k, hybrid, accept=is_ready)
        else:
            raw = mgr.search_with_embedded_query(q_emb, k=k)
            hits = [h for h in raw if h.get("document_id") in ready]
        documents = {h["document_id"] for h in hits}
        if (len(hits) >= top_k and len(documents) >= wanted_documents) or k >= total:
            break
        k = min(total, k * 2)

    chosen = cover_documents(hits, top_k, key=rank_key)
    # Only ready documents' chunks, as for the hits: a deleted document lends no neighbor.
    search_mod.attach_neighbors(chosen, [mgr], settings.search.neighbors, accept=is_ready)
    out = [
        {
            "documentId": h["document_id"],
            "chunkId": h.get("chunk_index", 0),
            "text": h.get("chunk", ""),
            "score": float(h.get("score", 0.0)),
            "metadata": {"extension": h.get("extension", "")},
        }
        for h in chosen
    ]
    logger.info("Project %s: search returned %d hit(s)", project_id, len(out))
    return out


def cover_documents(
    hits: list[dict[str, Any]], top_k: int, *, key: str | None = "score"
) -> list[dict[str, Any]]:
    """Up to ``top_k`` of ``hits``: the best hit of each document first, then the rest by ``key``.

    The result is ordered by ``key``, best first; with ``None`` the hits already are, and keep
    their order. With fewer documents than ``top_k`` every document is in it; with more, the
    ``top_k`` documents with the best hits are, one hit each.

    The ``pinned`` hits of a hybrid search choose first, still one per document: those with an
    exact code, then the best dense hit, which keeps one place when there are two or more.
    """
    ranked = hits if key is None else sorted(hits, key=lambda h: h.get(key, 0.0), reverse=True)
    chosen: list[int] = []
    seen: set[Any] = set()

    def pin(kind: str, places: int) -> None:
        for i, h in enumerate(ranked):
            if len(chosen) >= places:
                return
            if h.get("pinned") == kind and h.get("document_id") not in seen:
                seen.add(h.get("document_id"))
                chosen.append(i)

    keep_dense = top_k > 1 and any(h.get("pinned") == "first_dense" for h in ranked)
    pin("exact_code", top_k - 1 if keep_dense else top_k)
    if keep_dense:
        pin("first_dense", top_k)
    for i, h in enumerate(ranked):
        if len(chosen) >= top_k:
            break
        if h.get("document_id") not in seen:
            seen.add(h.get("document_id"))
            chosen.append(i)
    taken = set(chosen)
    for i in range(len(ranked)):
        if len(chosen) >= top_k:
            break
        if i not in taken:
            chosen.append(i)
    return [ranked[i] for i in sorted(chosen)]
