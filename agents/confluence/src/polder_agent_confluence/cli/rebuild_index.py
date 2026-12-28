"""Per-space incremental FAISS index builder: ``polder-confluence-rebuild-index``.

Invoked as a SUBPROCESS by the pipeline command, never in-process: FAISS and the embedding
libraries are not fork-safe on macOS, so the environment prelude (``_prepare_environment``, the
first statement of ``main()``) must run before any of them is imported. Importing this module
leaves the environment alone. The pipeline runs it as
``python -m polder_agent_confluence.cli.rebuild_index``. Also works standalone:

    polder-confluence-rebuild-index                           # incremental, all dirty spaces
    polder-confluence-rebuild-index --space HR                # only HR, incremental
    polder-confluence-rebuild-index --space HR --force        # embed all of HR again
    polder-confluence-rebuild-index --space HR --space IT     # several spaces
    polder-confluence-rebuild-index --force-full              # embed ALL shards again
    polder-confluence-rebuild-index --migrate-metadata        # sidecars -> format 2, no embedding

Ordinary rebuilds are reconstruct-based: vectors of unchanged documents are read back out of the
existing shard, so only the chunks of changed or new documents are embedded. The forced ones reuse
nothing. Every shard line reports the split as ``N reused / M newly embedded``.

A shard is dirty when it has new or changed documents, when pages it holds were removed, or when it
was embedded with another model than ``embeddings.model`` (then every chunk is embedded again). A
shard without a keyword index gets one, without embedding. A run that is killed leaves its shard
dirty, so the next ordinary run ends with the same index as an uninterrupted one (#532).

A failed shard does not stop the others; the command then exits 1 and names it.
"""

import argparse
import contextlib
import logging
import multiprocessing
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from polder_sdk.device import macos_fork_safety

# Child of the "confluence" logger, so setup_logging()'s handlers (rotating
# JSON file + console) pick these records up. logging.basicConfig would only
# write to the console and leave an hour of embedding without a trace in the
# log file.
logger = logging.getLogger("confluence.rebuild_index")

# Title of an attachment document that has neither a file name nor an id. It
# lands in the chunk header ("### (attachment)"), i.e. in the embedded text.
_UNNAMED_ATTACHMENT = "(attachment)"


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


def _announce(rows: list[tuple[dict, Callable[..., None]]], embedding_version: int) -> None:
    """Put in the database, before save(), that the shard may hold these documents (#532).

    ``rows`` pairs each document row with the method that marks it. A row with an embedding
    version and no text hash is one whose chunks may be in the shard while its text is not known
    to be: the next run rebuilds such a shard, reusing its vectors. So the order is announce,
    save, mark embedded, and a run that is killed at any point in between is repaired by the next:

    - a new document is never taken for one that is not in the shard yet, nor forgotten when it
      is deleted before the next run;
    - a rebuild of documents that were all up to date (a forced one, or another model) leaves
      one row open. Without it nothing would tell that the save stopped between two files.
    """
    dirty = False
    for row, mark in rows:
        version = row["embedding_version"]
        if version is None:
            mark(row["id"], embedding_version, None)
        dirty = dirty or version is None or version < embedding_version
        dirty = dirty or row["embedded_text_hash"] is None
    if rows and not dirty:
        row, mark = rows[0]
        mark(row["id"], embedding_version, None)


def _backfill_keyword_index(mgr: Any, space_key: str) -> None:
    """Write the keyword index of an unchanged shard when it lacks one (#478).

    A shard from before hybrid search, or one whose keyword index a crash left stale, gets
    its keyword index here without embedding anything. A failure is logged and leaves the
    shard as it is: the search then builds the keyword index in memory.
    """
    try:
        written, message = mgr.ensure_keyword_index()
    except Exception as exc:  # the dense shard is fine; never fail the shard for this
        logger.warning("[%s] keyword index not written: %s", space_key, type(exc).__name__)
        return
    if written:
        logger.info("[%s] %s", space_key, message)


def _shards_to_visit(settings: Any, spaces: list[str]) -> dict[str, str]:
    """Shards on disk that need this run although no document changed: ``{key: reason}``.

    Looks at file names and the first bytes of each sidecar only: no model, no index. A sidecar
    that names no model (from before #506) is no reason to embed everything again.
    """
    from polder_agent_confluence.rag.index_manager import _shard_paths
    from polder_sdk.keyword_index import fts5_available
    from polder_sdk.metadata import peek_embedding_model
    from polder_sdk.shard_index import keyword_path

    config = settings.embeddings
    keyword = settings.search.hybrid.enabled and fts5_available()
    reasons: dict[str, str] = {}
    for key in spaces:
        index_path, meta_path = _shard_paths(config, key)
        if not index_path.exists():
            continue
        model = peek_embedding_model(meta_path)
        if model is not None and model != config.model:
            reasons[key] = f"embedded with {model}, the configured model is {config.model}"
        elif keyword and not keyword_path(config, key).exists():
            reasons[key] = "no keyword index yet"
    return reasons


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
        "rebuild"     — full shard rebuild (force, text change, removed pages,
                        version bump, documents that are in the shard already,
                        or a shard that cannot be appended to)
    """
    from polder_agent_confluence.rag.index_manager import IndexManager, doc_key_for_record
    from polder_agent_confluence.storage.database import compute_text_hash
    from polder_agent_confluence.storage.versioning import EMBEDDING_VERSION

    # Before any page is read: pages removed after this keep the shard stale.
    stale = db.get_shard_stale(space_key)

    def _save_and_mark(mgr: "IndexManager", pages: list[dict], atts: list[dict]) -> None:
        rows = [(p, db.mark_embedded) for p in pages]
        rows += [(a, db.mark_attachment_embedded) for a in atts]
        _announce(rows, EMBEDDING_VERSION)
        mgr.save()
        for row, mark in rows:
            mark(row["id"], EMBEDDING_VERSION, compute_text_hash(row["full_text"]))

    def _rebuild(mgr: "IndexManager", reason: str, reuse: bool = True) -> tuple[str, int, int, int]:
        pages = db.get_pages_with_text_for_space(space_key)
        atts = db.get_attachments_with_text_for_space(space_key)
        if not pages and not atts and (not stale or not mgr.index_path.exists()):
            db.clear_shard_stale(space_key, stale)
            logger.info("[%s] no pages with full_text - skip", space_key)
            return "skip", 0, 0, 0
        mgr.rebuild_from(_page_docs(db, pages) + [_attachment_to_doc(a) for a in atts], reuse=reuse)
        _save_and_mark(mgr, pages, atts)
        db.clear_shard_stale(space_key, stale)
        stats = mgr.last_rebuild_stats
        logger.info(
            "[%s] rebuild (%s): %d pages + %d attachments -> %d vectors (%s)",
            space_key,
            reason,
            len(pages),
            len(atts),
            mgr.total_vectors,
            stats.as_log_fragment(),
        )
        return "rebuild", mgr.total_vectors, stats.reused, stats.embedded

    mgr = IndexManager(
        settings.embeddings,
        space_key=space_key,
        max_images_per_chunk=settings.media.max_per_source,
        hybrid=settings.search.hybrid.enabled,
    )
    if force:
        return _rebuild(mgr, "force", reuse=False)

    # Incremental: only pages/attachments that need (re-)embedding
    candidates = db.get_pages_to_embed_for_space(space_key, EMBEDDING_VERSION)
    att_candidates = db.get_attachments_to_embed_for_space(space_key, EMBEDDING_VERSION)

    # Pure append or full rebuild? A flat index has no point delete, so a shard with chunks that
    # must go is rebuilt: those of removed pages, and the old ones of a candidate that was
    # embedded before (its text changed, or EMBEDDING_VERSION went up).
    if (refusal := mgr.append_refusal()) is not None:
        return _rebuild(mgr, refusal)
    if stale:
        return _rebuild(mgr, "pages were removed")
    if any(r["embedding_version"] is not None for r in (*candidates, *att_candidates)):
        return _rebuild(mgr, "documents changed or an older embedding version")
    if not candidates and not att_candidates:
        _backfill_keyword_index(mgr, space_key)
        logger.info("[%s] up-to-date (%d vectors), skip", space_key, mgr.total_vectors)
        return "skip", mgr.total_vectors, 0, 0

    docs = _page_docs(db, candidates) + [_attachment_to_doc(a) for a in att_candidates]
    doc_keys = [key for d in docs if (key := doc_key_for_record(d["metadata"]))]
    if mgr.holds_documents(doc_keys):
        return _rebuild(mgr, "documents marked as new are in the shard already")

    mgr.add_documents_incremental(docs)
    _save_and_mark(mgr, candidates, att_candidates)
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
        help="With --space: embed every chunk of the named shard(s) again.",
    )
    parser.add_argument(
        "--force-full",
        action="store_true",
        help="Embed every chunk of ALL shards again. Not needed after changing embeddings.model: "
        "an ordinary run does that.",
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

    db = Database(Path(settings.storage.database_path))
    db.initialize()

    # Decide which spaces to process
    if args.force_full:
        # With the dirty ones: a space whose pages are all removed has no page to be known by.
        dirty = set(db.get_spaces_needing_embedding(EMBEDDING_VERSION))
        spaces_to_process = sorted(dirty | set(db.get_all_known_spaces()))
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
        reasons = _shards_to_visit(settings, db.get_all_known_spaces())
        for space_key, reason in reasons.items():
            logger.info("[plan] %s: %s", space_key, reason)
        dirty = set(db.get_spaces_needing_embedding(EMBEDDING_VERSION)) | set(reasons)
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
    failed: list[str] = []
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
            failed.append(space_key)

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

    if failed:
        logger.error(
            "%d of %d shards failed: %s", len(failed), len(spaces_to_process), ", ".join(failed)
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
