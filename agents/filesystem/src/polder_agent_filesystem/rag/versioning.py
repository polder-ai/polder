"""Embedding versioning for the filesystem agent (mirror of pipeline versioning).

Bump ``EMBEDDING_VERSION`` when the chunking strategy, embedding model, or
``chunk_max_chars`` changes — anything that alters the vectors on disk.
The next ordinary rebuild then builds every domain shard again, reusing the
vectors of chunks whose text did not change.

Every bump MUST add a dated entry to EMBEDDING_VERSION_HISTORY.
"""

EMBEDDING_VERSION: int = 4

EMBEDDING_VERSION_HISTORY: dict[int, str] = {
    1: "2026-07-08 — initial BAAI/bge-m3 (1024-dim, IndexFlatIP per domain shard, "
    "paragraph chunking with '### {filename}' prefix)",
    2: "2026-08-14 — chunking splits oversized paragraphs instead of truncating "
    "them (polder_sdk.chunking). 'para[:chunk_max_chars]' dropped the tail of "
    "every long paragraph rather than making it a second chunk. Only documents "
    "that actually hold an oversized paragraph change text, so the rebuild "
    "reuses every other vector.",
    3: "2026-12-14 — a closed ```mermaid block of at most "
    "embeddings.chunk_diagram_max_chars stays in one chunk (rag.diagram_chunks, #362). "
    "Only documents that hold a Mermaid block change text, so the rebuild reuses "
    "every other vector.",
    4: "2026-12-27 — every chunk says where it stands: a 'Section:' line with the headings above "
    "it and a 'Date:' line with the file's modification date (embeddings.chunk_context, #297). A "
    "chunk ends at a heading, and a long table is cut between its rows with the header row "
    "repeated (polder_sdk.structure_chunks). These lines count in embeddings.chunk_pack_chars. The "
    "date changes the text of nearly every chunk, so the rebuild embeds the whole index again.",
}


def needs_re_embedding(stored_version: int | None) -> bool:
    """True when the stored embedding version is missing or older than current."""
    if stored_version is None:
        return True
    return stored_version < EMBEDDING_VERSION
