"""Pipeline versioning for the Jira agent.

Two independent version numbers for granular reprocessing:

- EXTRACTION_VERSION: bump when xml_parser.py, content_extractor.py or the
  attachment harvest in zip_fetcher.py changes in a way that affects the
  composed issue document text. Effect: all issues are re-extracted; only the
  ones whose text actually changed lose their embedded_text_hash and are
  re-embedded.

- EMBEDDING_VERSION: bump when chunking strategy (chunker.py), embedding
  model, or embeddings.chunk_max_chars changes. Effect: the next ordinary
  rebuild builds every FAISS shard again, reusing the vectors of chunks whose
  text did not change.

Do NOT bump for: UI, server, logging, retry tweaks, server-only refactors
that leave the composed issue text unchanged.
"""

EXTRACTION_VERSION: int = 5
EMBEDDING_VERSION: int = 2

EXTRACTION_VERSION_HISTORY: dict[int, str] = {
    1: (
        "Initial Jira agent. xml_parser.py + content_extractor.py baseline. "
        "Streaming iterparse on entities.xml. Per-project FAISS shards. "
        "Composed issue document = summary + description + comments + "
        "attachments + links + transitions. (2026-04-28)"
    ),
    2: (
        "Attachment image extraction: image attachments are read from the "
        "backup ZIP into the content-addressed MediaStore and OCR'd with "
        "Tesseract. Inline wiki image tokens (!name.png!) become "
        "image markers (content_extractor.IMAGE_MARKER_LABEL) in full_text, and the ATTACHMENTS "
        "line now carries the mimetype per file. (2026-08-11)"
    ),
    3: (
        "Octet-stream image attachments are harvested as well. "
        "Older Jira versions store a pasted screenshot with a missing, empty "
        "or generic binary mimetype, so selecting on image/* skipped exactly "
        "the inline screenshots that explain an issue. Those attachments now "
        "qualify on their file-name extension (media.allowed_ext) and are "
        "confirmed by a magic-byte check on the leading bytes from the ZIP. "
        "Their image markers and OCR text therefore appear "
        "in full_text where the previous run had a bare wiki token. (2026-08-12)"
    ),
    4: (
        "Language-neutral index text. The image marker label is 'image' "
        "('[image: name.png — OCR excerpt]'; the label was Dutch), the same "
        "spelling the other agents now write. In the same bump, Tesseract runs "
        "with media.ocr_languages (default ['eng'], was a fixed English plus "
        "Dutch set); the language set is part of the OCR cache fingerprint, so "
        "every image is OCR'd again once. (2026-11-29)"
    ),
    5: (
        "A Mermaid diagram in the description or a comment (issue #462) "
        "becomes a fenced ```mermaid block, byte for byte, when it stands in "
        "a {mermaid} block, a {code} block with that language, a {code} or "
        "{noformat} block that starts as one, or a Markdown fence. The wiki "
        "rewrites removed its brackets and underscores. Text between a '<' "
        "above and a '>' below an image marker is no longer removed as if it "
        "were a tag. (2026-12-27)"
    ),
}

EMBEDDING_VERSION_HISTORY: dict[int, str] = {
    1: (
        "Initial Jira agent. BAAI/bge-m3, chunk_max_chars=2000, "
        "paragraph split + issue-key prefix. Per-project sharding. (2026-04-28)"
    ),
    2: (
        "Chunking splits oversized paragraphs instead of truncating them "
        "(polder_sdk.chunking; the pieces share chunk_overlap_chars), and a "
        "Mermaid diagram of at most embeddings.chunk_diagram_max_chars stays "
        "in one chunk (issue #462). Only issues that hold a long paragraph or "
        "a diagram change text, so the rebuild reuses every other vector. "
        "(2026-12-27)"
    ),
}
