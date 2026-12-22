"""What the shards are about, for ``GET /v1/topics`` (ADR 0025).

The start screen of the web app builds example questions from these labels and shows them unasked
to everyone who may search this source, also about a space they did not know of. So a space is
listed only when the operator named it in ``topics.spaces`` (none by default), and only when a
question about it has something to find: at least :data:`MIN_DOCUMENTS` pages in the index. Left
out are a space without a name of its own and a personal space, whose name is a person's. A page
title is never returned.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Any

from polder_agent_confluence.config import Settings
from polder_agent_confluence.rag.search import discover_shards
from polder_agent_confluence.storage.database import Database
from polder_sdk.agent_contract import is_topic_name

logger = logging.getLogger("confluence.server")

#: Fewest pages that make a topic: a question about one or two would point at a single document.
MIN_DOCUMENTS = 3
#: How the key of a personal space starts (``~username``).
PERSONAL_SPACE_PREFIX = "~"


def topics(settings: Settings, db_path: Path) -> list[dict[str, Any]]:
    """The topics in the wire form of ``Topic``, the largest shard first.

    ``latest`` is always null: the search of this agent reads no period from a question. Opens the
    database read-only, so a missing one is not created; without a readable one there are no
    topics.
    """
    shards = set(discover_shards(settings.embeddings)) & set(settings.topics.spaces)
    if not shards or not db_path.is_file():
        return []
    db = Database(db_path)
    try:
        db.initialize(read_only=True)
        rows = db.count_searchable_pages()
    except (sqlite3.Error, OSError) as exc:
        logger.warning("Topics: the database could not be read (%s)", type(exc).__name__)
        return []
    finally:
        db.close()

    found: list[dict[str, Any]] = []
    unusable = 0
    for row in rows:
        key, name = row["space_key"], (row["name"] or "").strip()
        if key not in shards or row["documents"] < MIN_DOCUMENTS:
            continue
        if not name or name == key or key.startswith(PERSONAL_SPACE_PREFIX):
            continue
        if not is_topic_name(name):
            unusable += 1
            continue
        found.append({"shard": key, "name": name, "documents": row["documents"], "latest": None})
    if unusable:
        logger.warning("Topics: left out %d label(s) that are not one short line", unusable)
    return sorted(found, key=lambda topic: (-topic["documents"], topic["shard"]))
