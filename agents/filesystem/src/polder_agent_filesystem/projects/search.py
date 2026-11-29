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
    k = min(total, max(top_k * _OVERSAMPLE, top_k))
    while True:
        raw = mgr.search_with_embedded_query(q_emb, k=k)
        hits = [h for h in raw if h.get("document_id") in ready]
        if len(hits) >= top_k or k >= total:
            break
        k = min(total, k * 2)

    hits.sort(key=lambda h: h.get("score", 0.0), reverse=True)
    out = [
        {
            "documentId": h["document_id"],
            "chunkId": h.get("chunk_index", 0),
            "text": h.get("chunk", ""),
            "score": float(h.get("score", 0.0)),
            "metadata": {"extension": h.get("extension", "")},
        }
        for h in hits[:top_k]
    ]
    logger.info("Project %s: search returned %d hit(s)", project_id, len(out))
    return out
