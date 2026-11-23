"""Per-space incremental FAISS index builder: ``polder-confluence-rebuild-index``.

Invoked as a SUBPROCESS by the pipeline command, never in-process: FAISS and the embedding
libraries are not fork-safe on macOS, so the environment prelude (``_prepare_environment``, the
first statement of ``main()``) must run before any of them is imported. Importing this module
leaves the environment alone. The pipeline runs it as
``python -m polder_agent_confluence.cli.rebuild_index``. Also works standalone:

    polder-confluence-rebuild-index                           # incremental, all dirty spaces
    polder-confluence-rebuild-index --space HR                # only HR, incremental
    polder-confluence-rebuild-index --space HR --force        # wipe + rebuild the HR shard
    polder-confluence-rebuild-index --space HR --space IT     # several spaces
    polder-confluence-rebuild-index --force-full              # wipe + rebuild ALL shards
    polder-confluence-rebuild-index --migrate-metadata        # sidecars -> format 2, no embedding

A legacy unified ``data/bge-m3-confluence.index`` is renamed to ``.legacy`` automatically, so
the search layer never picks up the old monolithic index.

Shard rebuilds are reconstruct-based: vectors of unchanged documents are read back out of the
existing shard, so only the chunks of changed or new documents are embedded. Every shard line
reports the split as ``N reused / M newly embedded``.
"""

import argparse
import contextlib
import logging
import multiprocessing
import os
import sys
from pathlib import Path
from typing import Any

from polder_sdk.device import macos_fork_safety

# Child of the "confluence" logger, so setup_logging()'s handlers (rotating
# JSON file + console) pick these records up. logging.basicConfig would only
# write to the console and leave an hour of embedding without a trace in the
# log file.
logger = logging.getLogger("confluence.rebuild_index")

# Title of an attachment document that has neither a file name nor an id. It
# lands in the chunk header ("### (bijlage)"), i.e. in the embedded text, so it
# keeps its legacy Dutch spelling ("attachment") for index compatibility until
# the next EMBEDDING_VERSION bump.
_UNNAMED_ATTACHMENT = "(bijlage)"


def _images_by_name(db: Any, page: dict) -> dict[str, dict]:
    """Build the C4 lookup {file_name: {media_id, mime, caption, width, height}}.

    Underscore fields are never stored in the shard; index_manager only uses
    this map to resolve the C1 image markers per chunk.
    """
    rows = db.get_media_for_page(page["space_key"], page["page_id"])
    lookup: dict[str, dict] = {}
    for row in rows:
        file_name = row.get("file_name") or ""
        if not file_name:
            continue
        lookup[file_name] = {
            "media_id": row["media_id"],
            "file_name": file_name,
            "mime": row.get("mime") or "",
            "caption": row.get("caption") or "",
            "width": row.get("width"),
            "height": row.get("height"),
            # Confluence-native attachment id: lets synthesize build the
            # ?preview=/{page_id}/{attachment_id}/{file_name} deeplink.
            "attachment_id": row.get("attachment_id") or "",
        }
    return lookup


def _to_doc(
    page: dict, images_by_name: dict[str, dict] | None = None, context: dict | None = None
) -> dict:
    """Map a page row from the database to the IndexManager document format."""
    doc = {
        "title": page["title"],
        "text": page["full_text"],
        "metadata": {
            "space_key": page["space_key"],
            "page_id": page["page_id"],
            "url": page.get("url") or "",
            "last_modified": page.get("last_modified") or "",
            "source": page.get("source") or "zip",
        },
    }
    if images_by_name:
        doc["_images_by_name"] = images_by_name
    if context:
        doc["_context"] = context
    return doc


def _attachment_to_doc(att: dict) -> dict:
    """Map an attachment row (O5) to the IndexManager document format.

    The attachment becomes a document of its own with `### {file_name}` as the
    chunk prefix and keeps the page_id of its parent page, so the UI can link
    to that same Confluence page.
    """
    file_name = att.get("file_name") or att.get("attachment_id") or _UNNAMED_ATTACHMENT
    return {
        "title": file_name,
        "text": att["full_text"],
        "metadata": {
            "space_key": att["space_key"],
            "page_id": att.get("page_id") or "",
            "url": "",
            "last_modified": "",
            "source": "attachment",
            "file_name": file_name,
        },
    }


def _page_docs(db: Any, pages: list[dict]) -> list[dict]:
    """Build document dicts for pages, including the media lookup and document context."""
    return [
        _to_doc(
            p,
            _images_by_name(db, p),
            db.get_context_for_page(p["space_key"], p["page_id"]).as_metadata(),
        )
        for p in pages
    ]


def _rename_legacy_index(settings: Any) -> None:
    """Rename the legacy unified index to .legacy when it is still present.

    For example: `data/bge-m3-confluence.index` → `data/bge-m3-confluence.index.legacy`
    """
    index_dir = Path(settings.embeddings.index_dir)
    legacy_names = [
        "bge-m3-confluence.index",
        "bge-m3-confluence.faiss",
        "confluence.faiss",
    ]
    for name in legacy_names:
        legacy_path = index_dir / name
        if legacy_path.exists() and not str(legacy_path).endswith(".legacy"):
            new_path = legacy_path.with_suffix(legacy_path.suffix + ".legacy")
            if not new_path.exists():
                legacy_path.rename(new_path)
                logger.info("[migration] Renamed: %s -> %s", name, new_path.name)


def _known_spaces_from_disk(settings: Any) -> list[str]:
    """Discover shard spaces from the metadata sidecars on disk.

    Deliberately database-free: the sidecar migration touches nothing but the
    JSON files, so it must not open (and thus dirty) the SQLite database.
    """
    index_dir = Path(settings.embeddings.index_dir)
    prefix = settings.embeddings.index_prefix
    offset = len(prefix) + len("_meta_")
    return sorted(p.stem[offset:] for p in index_dir.glob(f"{prefix}_meta_*.json"))


def _migrate_metadata(settings: Any, spaces: list[str]) -> None:
    """Stamp every metadata sidecar with doc_keys and the format version.

    Embedding-free and index-free: only the JSON sidecars are rewritten.
    """
    from polder_agent_confluence.rag.index_manager import IndexManager

    changed = 0
    for space_key in spaces:
        mgr = IndexManager(settings.embeddings, space_key=space_key)
        try:
            did_change, message = mgr.migrate_metadata_format()
        except Exception as e:  # one broken sidecar must not stop the rest
            logger.error("[%s] metadata migration FAILED: %s", space_key, e, exc_info=True)
            continue
        changed += int(did_change)
        logger.info("[%s] metadata migration: %s", space_key, message)
    logger.info(
        "[done] metadata migration finished: %d of %d sidecars updated", changed, len(spaces)
    )


def _process_space(
    db: Any,
    space_key: str,
    settings: Any,
    force: bool,
) -> tuple[str, int, int, int]:
    """Process one space shard.

    Returns (status_label, vectors_in_shard, reused, newly_embedded); the last
    two feed the `N reused / M newly embedded` reporting.

    Since EXTRACTION_VERSION 2, document attachments (PDF/DOCX with full_text,
    O5) are embedded as documents of their own next to the pages, with the same
    dirty tracking through embedded_text_hash.

    status_label:
        "skip"        — nothing to do (already up to date)
        "incremental" — only new pages/attachments added
        "rebuild"     — full shard rebuild (force, text change, or version bump)
    """
    from polder_agent_confluence.rag.index_manager import IndexManager
    from polder_agent_confluence.storage.database import compute_text_hash
    from polder_agent_confluence.storage.versioning import EMBEDDING_VERSION

    max_images = settings.media.max_per_source

    def _new_manager() -> "IndexManager":
        return IndexManager(
            settings.embeddings,
            space_key=space_key,
            max_images_per_chunk=max_images,
        )

    def _mark_all(pages: list[dict], atts: list[dict]) -> None:
        for p in pages:
            db.mark_embedded(p["id"], EMBEDDING_VERSION, compute_text_hash(p["full_text"]))
        for a in atts:
            db.mark_attachment_embedded(
                a["id"],
                EMBEDDING_VERSION,
                compute_text_hash(a["full_text"]),
            )

    if force:
        all_pages = db.get_pages_with_text_for_space(space_key)
        all_atts = db.get_attachments_with_text_for_space(space_key)
        if not all_pages and not all_atts:
            logger.info("[%s] no pages with full_text - skip", space_key)
            return "skip", 0, 0, 0
        mgr = _new_manager()
        mgr.rebuild_from(
            _page_docs(db, all_pages) + [_attachment_to_doc(a) for a in all_atts],
        )
        mgr.save()
        _mark_all(all_pages, all_atts)
        stats = mgr.last_rebuild_stats
        logger.info(
            "[%s] rebuild (force): %d pages + %d attachments -> %d vectors (%s)",
            space_key,
            len(all_pages),
            len(all_atts),
            mgr.total_vectors,
            stats.as_log_fragment(),
        )
        return "rebuild", mgr.total_vectors, stats.reused, stats.embedded

    # Incremental: only pages/attachments that need (re-)embedding
    candidates = db.get_pages_to_embed_for_space(space_key, EMBEDDING_VERSION)
    att_candidates = db.get_attachments_to_embed_for_space(space_key, EMBEDDING_VERSION)

    if not candidates and not att_candidates:
        mgr = _new_manager()
        logger.info("[%s] up-to-date (%d vectors), skip", space_key, mgr.total_vectors)
        return "skip", mgr.total_vectors, 0, 0

    # Decide: pure append or full rebuild?
    # A page that was embedded before but has a NULL text hash changed its
    # text, so its old chunks are still in the shard: a full rebuild is needed.
    has_text_change = any(
        r.get("embedding_version") is not None and r.get("embedded_text_hash") is None
        for r in (*candidates, *att_candidates)
    )

    mgr = _new_manager()

    if has_text_change:
        all_pages = db.get_pages_with_text_for_space(space_key)
        all_atts = db.get_attachments_with_text_for_space(space_key)
        mgr.rebuild_from(
            _page_docs(db, all_pages) + [_attachment_to_doc(a) for a in all_atts],
        )
        mgr.save()
        _mark_all(all_pages, all_atts)
        stats = mgr.last_rebuild_stats
        logger.info(
            "[%s] rebuild (text-change): %d dirty -> %d pages + %d attachments -> %d vectors (%s)",
            space_key,
            len(candidates) + len(att_candidates),
            len(all_pages),
            len(all_atts),
            mgr.total_vectors,
            stats.as_log_fragment(),
        )
        return "rebuild", mgr.total_vectors, stats.reused, stats.embedded

    # Pure append: all candidates are new (never embedded)
    mgr.add_documents_incremental(
        _page_docs(db, candidates) + [_attachment_to_doc(a) for a in att_candidates],
    )
    mgr.save()
    _mark_all(candidates, att_candidates)
    stats = mgr.last_rebuild_stats
    logger.info(
        "[%s] incremental: +%d pages +%d attachments -> %d vectors (%s)",
        space_key,
        len(candidates),
        len(att_candidates),
        mgr.total_vectors,
        stats.as_log_fragment(),
    )
    return "incremental", mgr.total_vectors, stats.reused, stats.embedded


def _prepare_environment() -> None:
    """macOS fork-safety prelude: the first statement of main(), before any heavy import.

    Runs in main(), not at import, so importing this module (pytest collection, for one) leaves
    the environment alone.
    """
    # sys.platform, not platform.system(): the latter routes through WMI on
    # Windows (Python 3.12+) and hangs indefinitely when Winmgmt is wedged.
    if sys.platform == "darwin":
        # FAISS + Apple Accelerate/PyTorch crash on fork() without these.
        macos_fork_safety(sys.platform)
        with contextlib.suppress(RuntimeError):  # already set
            multiprocessing.set_start_method("spawn")

    # Keep loky/joblib from forking.
    os.environ["LOKY_MAX_CPU_COUNT"] = "1"
    os.environ["TOKENIZERS_PARALLELISM"] = "false"
    # Single-threaded BLAS is a macOS fork-safety measure, not a universal
    # requirement: pinning it everywhere throttles bge-m3 to one core on a
    # many-core ingest machine. Elsewhere POLDER_CONFLUENCE_EMBED_THREADS wins,
    # otherwise min(cores, 16).
    if sys.platform == "darwin":
        os.environ["OMP_NUM_THREADS"] = "1"
        os.environ["MKL_NUM_THREADS"] = "1"
    else:
        threads = os.environ.get("POLDER_CONFLUENCE_EMBED_THREADS") or str(
            min(os.cpu_count() or 4, 16)
        )
        os.environ["OMP_NUM_THREADS"] = threads
        os.environ["MKL_NUM_THREADS"] = threads
    # setdefault, not assignment: an operator can pass HF_HUB_OFFLINE=0 explicitly
    # for the one-time model-cache warmup; the offline default applies whenever
    # the variable is absent.
    os.environ.setdefault("HF_HUB_OFFLINE", "1")


def main(argv: list[str] | None = None) -> None:
    """Rebuild the dirty (or the named) space shards."""
    _prepare_environment()
    parser = argparse.ArgumentParser(
        description="Per-space incremental FAISS index builder (Confluence agent)",
    )
    parser.add_argument(
        "--config",
        "-c",
        default=None,
        help="Configuration file (default: POLDER_CONFLUENCE_CONFIG, then config.yaml, "
        "then config.example.yaml in the agent directory)",
    )
    parser.add_argument(
        "--space",
        "-s",
        action="append",
        default=None,
        help="Only process this space key (repeatable). Default: all dirty spaces.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="With --space: wipe and rebuild the named shard(s).",
    )
    parser.add_argument(
        "--force-full",
        action="store_true",
        help="Wipe and rebuild ALL known shards (after an EMBEDDING_VERSION bump).",
    )
    parser.add_argument(
        "--migrate-metadata",
        action="store_true",
        help="Only upgrade the metadata sidecars to format 2 (doc_key per "
        "record). Embedding-free: no model is loaded and no .faiss file "
        "is touched.",
    )
    args = parser.parse_args(argv)

    from polder_agent_confluence.config import load_config
    from polder_agent_confluence.logging_config import setup_logging
    from polder_agent_confluence.storage.database import Database
    from polder_agent_confluence.storage.versioning import EMBEDDING_VERSION

    settings = load_config(args.config)
    # The same rotating JSON file + console as the rest of the agent, so an
    # hour-long rebuild can be traced back in the log file.
    setup_logging(settings.logging)

    if args.migrate_metadata:
        # Sidecar-only: no database, no embedding model, no .faiss write.
        _migrate_metadata(settings, args.space or _known_spaces_from_disk(settings))
        return

    # Resolve the embedding engine ONCE, before the first shard: this logs
    # whether the corpus runs on the local sentence-transformers model or on
    # the shared embedding server. Creating it is free (the local model only
    # loads on first use) and the choice is sticky for this process, so every
    # IndexManager below inherits it.
    from polder_agent_confluence.rag.embedder import get_corpus_embedder

    get_corpus_embedder(settings.embeddings)

    # Move the legacy unified index out of the way
    _rename_legacy_index(settings)

    db = Database(Path(settings.storage.database_path))
    db.initialize()

    # Decide which spaces to process
    if args.force_full:
        spaces_to_process = db.get_all_known_spaces()
        force_spaces = set(spaces_to_process)
        logger.info(
            "[plan] --force-full: rebuilding %d shards: %s",
            len(spaces_to_process),
            spaces_to_process,
        )
    elif args.space:
        spaces_to_process = args.space
        force_spaces = set(args.space) if args.force else set()
        logger.info(
            "[plan] --space %s: %s",
            spaces_to_process,
            "force rebuild" if args.force else "incremental",
        )
    else:
        dirty = db.get_spaces_needing_embedding(EMBEDDING_VERSION)
        force_spaces = set()
        spaces_to_process = sorted(dirty)
        if not spaces_to_process:
            logger.info("[done] Nothing to do: all shards are up to date.")
            db.close()
            return
        logger.info(
            "[plan] %d dirty shards: %s",
            len(spaces_to_process),
            spaces_to_process,
        )

    # Process each space
    summary: list[tuple[str, str, int, int, int]] = []
    for i, space_key in enumerate(spaces_to_process, start=1):
        logger.info("[%d/%d] processing shard %s ...", i, len(spaces_to_process), space_key)
        try:
            label, vectors, reused, embedded = _process_space(
                db,
                space_key,
                settings,
                force=(space_key in force_spaces),
            )
            summary.append((space_key, label, vectors, reused, embedded))
        except Exception as e:
            logger.error("[%s] FAILED: %s", space_key, e, exc_info=True)
            # One line: a multi-line exception text breaks the summary table.
            first_line = (str(e).splitlines() or [type(e).__name__])[0]
            summary.append((space_key, f"ERROR: {first_line[:70]}", 0, 0, 0))

    logger.info("=== Summary ===")
    total_vectors = total_reused = total_embedded = 0
    for space_key, label, vectors, reused, embedded in summary:
        logger.info(
            "  %-20s %-15s %8d vectors  %8d reused  %8d newly embedded",
            space_key,
            label,
            vectors,
            reused,
            embedded,
        )
        total_vectors += vectors
        total_reused += reused
        total_embedded += embedded
    logger.info(
        "  %-20s %-15s %8d vectors  %8d reused  %8d newly embedded",
        "TOTAL",
        "",
        total_vectors,
        total_reused,
        total_embedded,
    )

    db.close()


if __name__ == "__main__":
    main()
