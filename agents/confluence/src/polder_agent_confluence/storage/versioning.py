"""Pipeline versioning for the Confluence agent.

Two independent version numbers allow granular reprocessing:

- EXTRACTION_VERSION: bump when xml_parser.py or content_extractor.py changes
  in a way that alters full_text. Effect: every page is extracted again and
  embedded_text_hash is set to NULL.

- EMBEDDING_VERSION: bump when the chunking strategy (polder_sdk.structure_chunks),
  the embedding model, or embeddings.chunk_max_chars changes. Effect: the next
  ordinary rebuild builds every FAISS shard again, reusing the vectors of
  chunks whose text did not change.

Do not bump for UI, server, logging, or retry changes, or for refactors that
leave full_text unchanged.

Every bump MUST add a dated entry to the matching history below.
"""

EXTRACTION_VERSION: int = 6
EMBEDDING_VERSION: int = 4

EXTRACTION_VERSION_HISTORY: dict[int, str] = {
    1: (
        "Initial versioning. xml_parser.py + content_extractor.py baseline, "
        "replacing a monolithic ingestion and embedding script. "
        "Per-space FAISS shards introduced. (2026-04-10)"
    ),
    2: (
        "Images in RAG, phase 1. Page bodies now carry inline C1 image markers "
        "(then in a Dutch spelling, see version 4) at the original image "
        "position, so attachment "
        "OCR text is embedded in context instead of only as a standalone "
        "attachment row. Image bytes are harvested into the content-addressed "
        "MediaStore (media/media_refs tables). PDF/DOCX attachment text becomes "
        "indexable as its own document (O5). (2026-08-11)"
    ),
    3: (
        "Historical page and attachment revisions are no longer ingested. A "
        "Confluence backup stores every revision as its own Page object, body "
        "included; only the live one lacks an 'originalVersion' property. In "
        "one measured space export, most Page objects turned out to be "
        "revisions rather than real pages, and those near-identical copies "
        "outranked the live page at query time. Drafts and deleted pages are "
        "skipped too. ZipFetcher now prunes pages the export no longer holds, "
        "so the revision rows actually leave the database. (2026-08-14)"
    ),
    4: (
        "Language-neutral index text. Image markers read "
        "'[image: file.png — OCR excerpt]' (the label was Dutch), and "
        "IMAGE_MARKER_RE only reads that spelling, so the re-extraction this "
        "bump stands for is what keeps images[] in the rebuilt shards. In the "
        "same bump, Tesseract runs with ocr.languages (default ['eng'], was a "
        "fixed English plus Dutch set): the language set is part of the OCR "
        "cache fingerprint, so every image is OCR'd again once. The chunk "
        "header of an attachment without file name or id reads '(attachment)'; "
        "it is not part of full_text and lands whenever its space shard is "
        "rebuilt. (2026-11-29)"
    ),
    5: (
        "DOCX attachments in reading order with all the text Word shows "
        "(issues #354, #463), through polder_sdk.docx_text: header parts, "
        "then the body with paragraphs and tables in document order (they "
        "were all paragraphs before all tables), then footer parts, "
        "footnotes, endnotes and comments. Text inside content controls, "
        "custom XML, tracked insertions, nested tables and text boxes is "
        "read; tracked deletions are not. A table row keeps its empty cells "
        "(' | ' between every cell), the same format the filesystem agent "
        "writes. (2026-12-21)"
    ),
    6: (
        "A Mermaid diagram in a macro (issue #462) becomes a fenced ```mermaid "
        "block, byte for byte, when the macro or its language is named mermaid "
        "or the code starts as one. The conversion to Markdown joined its lines "
        "and escaped it. The title of such a macro stays, as a paragraph above "
        "the diagram. A CDATA section that a space export ends with ']] >' no "
        "longer swallows the rest of the page on newer Python versions. "
        "(2026-12-27)"
    ),
}

EMBEDDING_VERSION_HISTORY: dict[int, str] = {
    1: (
        "Initial versioning. BAAI/bge-m3, chunk_max_chars=2000, "
        "paragraph split + title prefix pattern. Per-space sharding. (2026-04-10)"
    ),
    2: (
        "Document context in the shards. Every chunk of a labeled page now "
        "carries a 'Labels: …' line in its header, and the chunk record holds "
        "a 'context' block with the labels and the ancestor chain. On a test "
        "question whose answer page names the product only in a label, the "
        "header line alone lifted that page by several ranks, and the ranking "
        "bonus in polder_sdk.retrieval_boost does the rest. Only pages that "
        "actually carry labels change text, so the rebuild reuses every other "
        "vector. Ancestors stay out of the text on purpose: in testing they "
        "diluted the label signal and lowered the target page's score. "
        "(2026-08-14)"
    ),
    3: (
        "Chunking splits oversized paragraphs instead of truncating them "
        "(polder_sdk.chunking). 'para[:chunk_max_chars]' dropped the tail of "
        "every long paragraph rather than making it a second chunk, which "
        "removed a substantial amount of text from the index. Only documents "
        "that actually hold an oversized paragraph change text, so the rebuild "
        "reuses every other vector. A coverage fix, not a ranking fix. "
        "(2026-08-14)"
    ),
    4: (
        "Chunks of a page say where they stand (issue #462): a 'Section: …' "
        "line in the header with the headings above the chunk "
        "(embeddings.chunk_context). A chunk ends at a heading, a long table "
        "is cut between its rows with the header row repeated "
        "(polder_sdk.structure_chunks), and a Mermaid diagram of at most "
        "embeddings.chunk_diagram_max_chars stays in one chunk. The header "
        "counts in embeddings.chunk_pack_chars. Attachments "
        "and PDF pages have no headings and keep their chunks, as do pages "
        "without headings, long tables, or diagrams: the rebuild reuses those "
        "vectors. Rebuilding every shard also drops the chunks of removed "
        "pages that 0.1.1 and older left behind (issue #532). (2026-12-27)"
    ),
}
