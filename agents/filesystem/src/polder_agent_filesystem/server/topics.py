"""What the shards of the documents folders are about, for ``GET /v1/topics`` (ADR 0025).

The start screen of the web app builds example questions from these labels, so a topic is listed
only when a question about it has something to find: a domain of the configured taxonomy with at
least :data:`MIN_DOCUMENTS` files that search can find now. Left out are the fallback domain
(what is in it is not known) and a domain that is no longer in the taxonomy. The labels come from
the taxonomy file: never a file name, and never a domain the classifier model suggested.
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any

from polder_agent_filesystem.config import Settings
from polder_agent_filesystem.rag.question_filter import MIN_YEAR
from polder_agent_filesystem.rag.search import discover_shards
from polder_agent_filesystem.storage.database import Database
from polder_sdk.agent_contract import is_topic_name

logger = logging.getLogger("filesystem.server")

#: Fewest files that make a topic: one or two can be strays the classifier put there, and a
#: question about them would point at a single document.
MIN_DOCUMENTS = 3


def latest_day(mtime: float | None, today: date) -> str | None:
    """The day of ``mtime`` on this computer's clock, as ``YYYY-MM-DD``.

    The clock :mod:`polder_agent_filesystem.rag.question_filter` reads a period with, so a
    question about this day matches the file. ``None`` for a day that module does not read as a
    period, and for one in the future (a wrong clock or a file date set by hand).
    """
    if mtime is None or mtime <= 0:
        return None
    try:
        day = datetime.fromtimestamp(mtime).date()
    except (OverflowError, OSError, ValueError):
        return None
    return day.isoformat() if day.year >= MIN_YEAR and day <= today else None


def topics(settings: Settings, db: Database, today: date | None = None) -> list[dict[str, Any]]:
    """The topics in the wire form of ``Topic``, the largest shard first. Reads the database."""
    shards = set(discover_shards(settings.embeddings))
    if not shards:
        return []
    today = today or date.today()
    counts = {row["domain"]: row for row in db.count_searchable_files()}
    found: list[dict[str, Any]] = []
    unusable = 0
    for domain in settings.domains.known:
        row = counts.get(domain.key)
        if (
            row is None
            or domain.key == settings.domains.fallback_domain
            or domain.key not in shards
            or row["documents"] < MIN_DOCUMENTS
        ):
            continue
        names = {language: name for language, name in domain.names.items() if is_topic_name(name)}
        unusable += len(domain.names) - len(names)
        if not is_topic_name(domain.name):
            unusable += 1
            continue
        topic: dict[str, Any] = {"shard": domain.key, "name": domain.name}
        if names:
            topic["names"] = names
        topic["documents"] = row["documents"]
        topic["latest"] = latest_day(row["newest"], today)
        found.append(topic)
    if unusable:
        logger.warning("Topics: left out %d label(s) that are not one short line", unusable)
    return sorted(found, key=lambda topic: (-topic["documents"], topic["shard"]))
