"""Per-domain incremental FAISS index builder: ``polder-filesystem-rebuild-index``.

Invoked as a SUBPROCESS by the pipeline command, the scheduler, and the
/v1/admin/rebuild-index endpoint, never in-process: embedding libraries are not
fork-safe on macOS, so the environment prelude (``_prepare_environment``, the
first statement of ``main()``) must run before any of them is imported. Importing
this module leaves the environment alone. Also works standalone:

    polder-filesystem-rebuild-index                          # incremental, all dirty domains
    polder-filesystem-rebuild-index --domain FINANCE         # only FINANCE
    polder-filesystem-rebuild-index --domain FINANCE --force # embed all of FINANCE again
    polder-filesystem-rebuild-index --force-full             # embed ALL shards again
    polder-filesystem-rebuild-index --migrate-metadata       # sidecars -> format 2, no embedding

``--run-id N`` (passed by the pipeline command and the scheduler, not meant for manual use)
records the rebuild in pipeline run N's row: phase ``embed`` while it runs, then ``done``, or
``failed`` with the preflight cause or the number of failed shards. Exit codes do not change:
a failed shard still exits 0, as before, but the run row no longer calls the run finished.

Ordinary rebuilds are reconstruct-based: vectors of unchanged documents are read
back out of the previous shard, so only the chunks of changed or new documents
are embedded. The forced ones reuse nothing. Every shard line reports the split as
`N reused / M newly embedded`.

A shard that was embedded with another model than embeddings.model is dirty, also when no file
changed: every chunk is embedded again. A run that is killed leaves its shard dirty, so the next
ordinary run ends with the same index as an uninterrupted one (#532).
"""

import argparse
import contextlib
import logging
import multiprocessing
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from polder_sdk.device import macos_fork_safety

# Windows subprocess pipes default to cp1252: reconfigure so non-ASCII text and
# glyphs in log lines survive the pipe back to the parent process.
if os.name == "nt":
    for _stream in (sys.stdout, sys.stderr):
        _reconfigure = getattr(_stream, "reconfigure", None)
        if _reconfigure is not None:
            with contextlib.suppress(OSError):
                _reconfigure(encoding="utf-8", errors="replace")

logger = logging.getLogger("filesystem.rebuild_index")


def _iso(ts: float | None) -> str:
    """The day of ``ts`` on this computer's clock, as ``YYYY-MM-DD`` ("" without a time).

    Local, not UTC (#437): a file saved on 1 January at 00:30 in Amsterdam belongs to the new
    year, which is how the question filter and the user read it. Windows cannot convert some
    local times near or before 1970; the UTC day is then close enough.
    """
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(ts).date().isoformat()
    except (OverflowError, OSError, ValueError):
        return datetime.fromtimestamp(ts, tz=UTC).date().isoformat()


def _to_doc(row: dict[str, Any], settings: Any, db: Any) -> dict[str, Any]:
    """Map a files row to the IndexManager document format.

    ``_images_by_name`` is a BUILD-TIME field: add_documents uses it to resolve
    the image markers inside each chunk and then drops it; underscore-prefixed
    keys are never persisted into a shard.
    """
    from polder_agent_filesystem.links import build_file_url, display_path

    filename = row["relpath"].replace("/", "\\").rsplit("\\", 1)[-1]
    images_by_name = {
        m["file_name"]: {
            "media_id": m["media_id"],
            "file_name": m["file_name"],
            "mime": m["mime"],
            "caption": m["caption"] or "",
            "width": m["width"],
            "height": m["height"],
        }
        for m in db.get_media_for_file(row["abspath"])
        if m["file_name"]
    }
    return {
        "title": filename,
        "text": row["full_text"],
        "_images_by_name": images_by_name,
        "metadata": {
            "domain": row["domain"],
            "root_key": row["root_key"],
            "relpath": row["relpath"],
            "abspath": row["abspath"],
            "extension": row["extension"],
            "mtime": row["mtime"],
            "modified_at": _iso(row["mtime"]),
            "created_at": _iso(row.get("file_created")),
            "url": build_file_url(row["abspath"], settings.links),
            "path": display_path(row["abspath"], settings.links),
        },
    }


def _announce(db: Any, rows: list[dict], embedding_version: int) -> None:
    """Put in the database, before save(), that the shard may hold these documents (#532).

    A row with an embedding version and no text hash is one whose chunks may be in the shard while
    its text is not known to be: the next run rebuilds such a shard, reusing its vectors. So the
    order is announce, save, mark embedded, and a run that is killed at any point in between is
    repaired by the next:

    - a new document is never taken for one that is not in the shard yet, nor forgotten when it
      is deleted before the next run;
    - a rebuild of documents that were all up to date (a forced one, or another model) leaves
      one row open. Without it nothing would tell that the save stopped between two files.
    """
    dirty = False
    for row in rows:
        version = row["embedding_version"]
        if version is None:
            db.mark_embedded(row["id"], embedding_version, None)
        dirty = dirty or version is None or version < embedding_version
        dirty = dirty or row["embedded_text_hash"] is None
    if rows and not dirty:
        db.mark_embedded(rows[0]["id"], embedding_version, None)


def _shards_of_another_model(settings: Any, domains: list[str]) -> dict[str, str]:
    """The shards on disk that were not embedded with embeddings.model: ``{domain: model}``.

    Reads the first bytes of each sidecar only: no model, no index. A sidecar that names no model
    (from before #506) is no reason to embed everything again.
    """
    from polder_agent_filesystem.rag.index_manager import _shard_paths
    from polder_sdk.metadata import peek_embedding_model

    config = settings.embeddings
    found: dict[str, str] = {}
    for domain in domains:
        index_path, meta_path = _shard_paths(config, domain)
        model = peek_embedding_model(meta_path) if index_path.exists() else None
        if model is not None and model != config.model:
            found[domain] = model
    return found


def _process_domain(db: Any, domain: str, settings: Any, force: bool) -> tuple[str, int, int, int]:
    """Process one domain shard.

    Returns (status_label, vectors_in_shard, reused_vectors, embedded_vectors).
    The last two feed the `N reused / M newly embedded` reporting.
    """
    from polder_agent_filesystem.rag.index_manager import IndexManager, doc_key_for_record
    from polder_agent_filesystem.rag.versioning import EMBEDDING_VERSION
    from polder_agent_filesystem.storage.database import compute_text_hash

    max_images = settings.media.max_per_source
    hybrid = settings.search.hybrid.enabled

    def _rebuild(reuse: bool = True) -> tuple[str, int, int, int]:
        all_files = db.get_files_with_text_for_domain(domain)
        mgr = IndexManager(
            settings.embeddings, domain=domain, max_images_per_chunk=max_images, hybrid=hybrid
        )
        if not all_files:
            # Domain emptied out (all moved/deleted): remove the shard files.
            mgr.rebuild_from([])
            mgr.save()
            db.finalize_domain_rebuild(domain)
            logger.info("[%s] rebuild: domain empty -> shard cleared", domain)
            return "rebuild", 0, 0, 0
        mgr.rebuild_from([_to_doc(f, settings, db) for f in all_files], reuse=reuse)
        _announce(db, all_files, EMBEDDING_VERSION)
        mgr.save()
        for f in all_files:
            db.mark_embedded(f["id"], EMBEDDING_VERSION, compute_text_hash(f["full_text"]))
        db.finalize_domain_rebuild(domain)
        stats = mgr.last_rebuild_stats
        logger.info(
            "[%s] rebuild: %d files -> %d vectors (%s)",
            domain,
            len(all_files),
            mgr.total_vectors,
            stats.as_log_fragment(),
        )
        return "rebuild", mgr.total_vectors, stats.reused, stats.embedded

    if force:
        return _rebuild(reuse=False)
    if db.domain_needs_full_rebuild(domain, EMBEDDING_VERSION):
        return _rebuild()

    candidates = db.get_files_to_embed_for_domain(domain, EMBEDDING_VERSION)
    mgr = IndexManager(
        settings.embeddings, domain=domain, max_images_per_chunk=max_images, hybrid=hybrid
    )
    if (refusal := mgr.append_refusal()) is not None:
        logger.info("[%s] rebuild instead of append: %s", domain, refusal)
        return _rebuild()
    if not candidates:
        _backfill_keyword_index(mgr, domain)
        logger.info("[%s] up-to-date (%d vectors), skip", domain, mgr.total_vectors)
        return "skip", mgr.total_vectors, 0, 0

    if mgr.holds_documents(key for f in candidates if (key := doc_key_for_record(f))):
        logger.info("[%s] rebuild instead of append: new files are in the shard already", domain)
        return _rebuild()

    # Pure append: all candidates are new (never embedded).
    mgr.add_documents_incremental([_to_doc(f, settings, db) for f in candidates])
    _announce(db, candidates, EMBEDDING_VERSION)
    mgr.save()
    for f in candidates:
        db.mark_embedded(f["id"], EMBEDDING_VERSION, compute_text_hash(f["full_text"]))
    stats = mgr.last_rebuild_stats
    logger.info(
        "[%s] incremental: +%d files -> %d vectors (%s)",
        domain,
        len(candidates),
        mgr.total_vectors,
        stats.as_log_fragment(),
    )
    return "incremental", mgr.total_vectors, stats.reused, stats.embedded


def _backfill_keyword_index(mgr: Any, domain: str) -> None:
    """Write the keyword index of an unchanged shard when it lacks one (#296).

    A shard from before hybrid search, or one whose keyword index a crash left stale, gets
    its keyword index here without embedding anything. A failure is logged and leaves the
    shard as it is: the search then builds the keyword index in memory.
    """
    try:
        written, message = mgr.ensure_keyword_index()
    except Exception as exc:  # the dense shard is fine; never fail the domain for this
        logger.warning("[%s] keyword index not written: %s", domain, type(exc).__name__)
        return
    if written:
        logger.info("[%s] %s", domain, message)


def _known_domains_from_disk(settings: Any) -> list[str]:
    """Discover shard domains from the metadata sidecars on disk.

    Deliberately database-free: the sidecar migration touches nothing but the
    JSON files, so it must not open (and thus dirty) the SQLite database.
    """
    index_dir = Path(settings.embeddings.index_dir)
    prefix = settings.embeddings.index_prefix
    offset = len(prefix) + len("_meta_")
    return sorted(p.stem[offset:] for p in index_dir.glob(f"{prefix}_meta_*.json"))


def _migrate_metadata(settings: Any, domains: list[str]) -> None:
    """Stamp every metadata sidecar with doc_keys and the format version.

    Embedding-free and index-free: only the JSON sidecars are rewritten.
    """
    from polder_agent_filesystem.rag.index_manager import IndexManager

    changed = 0
    for domain in domains:
        mgr = IndexManager(settings.embeddings, domain=domain)
        try:
            did_change, message = mgr.migrate_metadata_format()
        except Exception as e:  # one bad sidecar must not stop the rest
            logger.error("[%s] metadata migration FAILED: %s", domain, e, exc_info=True)
            continue
        changed += int(did_change)
        logger.info("[%s] metadata migration: %s", domain, message)
    logger.info(
        "[done] metadata migration finished: %d of %d sidecars updated", changed, len(domains)
    )


def _explain_preflight_failure(
    exc: Exception, *, model: str, offline: str, profile: str
) -> tuple[str, str | None]:
    """One line of cause, and one command to run when there is one, for a failed preflight.

    An ``OSError`` is how transformers reports a Hugging Face cache miss. The fix is the
    setup-time download for the profile, never a download at runtime, so the command runs
    from the repository root and leaves ``HF_HUB_OFFLINE`` alone.
    """
    first_line = (str(exc).splitlines() or [type(exc).__name__])[0][:200]
    if isinstance(exc, OSError):
        cause = (
            f"Embedding model '{model}' cannot be loaded from the local Hugging Face cache "
            f"(HF_HUB_OFFLINE={offline!r}); no shard was touched. {first_line}"
        )
        profile_arg = profile or "<your-profile>"
        return cause, f"uv run python tools/download-models.py download --profile {profile_arg}"
    # Not a cache miss: a broken install, a bad embeddings.device, out of memory, ...
    cause = (
        f"Embedding model '{model}' failed to load: {first_line} (no shard was touched). "
        "Set logging.level to DEBUG in the agent configuration for the traceback."
    )
    return cause, None


def _prepare_environment() -> None:
    """macOS fork-safety prelude: the first statement of main(), before any heavy import.

    Runs in main(), not at import, so importing this module (pytest collection, for one) leaves
    the environment alone.
    """
    # sys.platform, not platform.system(): the latter routes through WMI on
    # Windows (Python 3.12+) and hangs indefinitely when Winmgmt is wedged.
    if sys.platform == "darwin":
        macos_fork_safety(sys.platform)
        with contextlib.suppress(RuntimeError):  # already set
            multiprocessing.set_start_method("spawn")
        # Fork-safety: single-threaded BLAS/torch on macOS only.
        os.environ["OMP_NUM_THREADS"] = "1"
        os.environ["MKL_NUM_THREADS"] = "1"
    else:
        # No fork-safety concern off macOS: OMP=1 here would throttle CPU
        # embedding to a single core (several times slower on a many-core
        # machine; scaling saturates around 16 threads). A dedicated
        # POLDER_FILESYSTEM_EMBED_THREADS always wins; otherwise a pre-set
        # OMP_NUM_THREADS from the environment is respected.
        if threads := os.environ.get("POLDER_FILESYSTEM_EMBED_THREADS"):
            os.environ["OMP_NUM_THREADS"] = threads
            os.environ["MKL_NUM_THREADS"] = threads
        else:
            threads = str(min(os.cpu_count() or 4, 16))
            os.environ.setdefault("OMP_NUM_THREADS", threads)
            os.environ.setdefault("MKL_NUM_THREADS", threads)
        # An inherited OMP_THREAD_LIMIT (e.g. "1", meant for tesseract children
        # of the pipeline process) silently overrides OMP_NUM_THREADS: libiomp
        # then warns 'Cannot form a team with N threads, using 1 instead' and
        # embeds single-threaded. Align it with the effective thread count;
        # POLDER_FILESYSTEM_EMBED_THREADS=1 is the supported way to throttle.
        os.environ["OMP_THREAD_LIMIT"] = os.environ["OMP_NUM_THREADS"]

    os.environ["LOKY_MAX_CPU_COUNT"] = "1"
    os.environ["TOKENIZERS_PARALLELISM"] = "false"
    os.environ.setdefault("HF_HUB_OFFLINE", "1")


def main(argv: list[str] | None = None) -> None:
    """Rebuild the dirty (or the named) domain shards."""
    _prepare_environment()
    parser = argparse.ArgumentParser(
        description="Per-domain incremental FAISS index builder (filesystem agent)"
    )
    parser.add_argument(
        "--config",
        "-c",
        default=None,
        help="Configuration file (default: POLDER_FILESYSTEM_CONFIG, then config.yaml, "
        "then config.example.yaml in the agent directory)",
    )
    parser.add_argument(
        "--domain",
        "-d",
        action="append",
        default=None,
        help="Only process this domain (repeatable). Default: all dirty domains.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="With --domain: embed every chunk of the named shard(s) again.",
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
        help="Only upgrade the metadata sidecars to format 2 "
        "(adds doc_key per record). Embedding-free: no "
        "model is loaded and no .faiss file is touched.",
    )
    parser.add_argument(
        "--run-id",
        type=int,
        default=None,
        help="Record this rebuild in the given pipeline run (set by the pipeline command and "
        "the scheduler; GET /status shows it as the run's embed phase).",
    )
    args = parser.parse_args(argv)

    from polder_agent_filesystem.config import load_config
    from polder_agent_filesystem.logging_config import setup_logging
    from polder_agent_filesystem.rag.versioning import EMBEDDING_VERSION
    from polder_agent_filesystem.storage.database import Database

    settings = load_config(args.config)
    setup_logging(settings.logging)

    if args.migrate_metadata:
        # Sidecar-only: no database, no embedding model, no .faiss write.
        _migrate_metadata(settings, args.domain or _known_domains_from_disk(settings))
        return

    db = Database(settings.storage.database_path)
    db.initialize()
    run_id: int | None = args.run_id

    def record(status: str, error: str | None = None) -> None:
        """Record the rebuild state in the run row when this rebuild belongs to a run."""
        if run_id is not None:
            db.set_rebuild(run_id, status, error, pid=os.getpid())

    record("running")

    if args.force_full:
        stats = db.get_stats()
        # Union with the dirty-shard planner: get_stats only counts
        # status='active' rows, which would skip a domain whose files were
        # all deleted, leaving its stale shard on disk to serve results.
        domains = sorted(
            {d["domain"] for d in stats["by_domain"] if d["domain"]}
            | set(db.get_domains_needing_embedding(EMBEDDING_VERSION))
        )
        force_domains = set(domains)
        if not domains:
            logger.info("[done] Nothing to do: no indexed domains in the database.")
            record("done")
            db.close()
            return
        logger.info("[plan] --force-full: rebuilding %d shards: %s", len(domains), domains)
    elif args.domain:
        domains = args.domain
        force_domains = set(args.domain) if args.force else set()
        logger.info(
            "[plan] --domain %s: %s", domains, "force rebuild" if args.force else "incremental"
        )
    else:
        known = [d["domain"] for d in db.get_stats()["by_domain"] if d["domain"]]
        other_model = _shards_of_another_model(settings, known)
        for domain, model in other_model.items():
            logger.info(
                "[plan] %s: embedded with %s, the configured model is %s",
                domain,
                model,
                settings.embeddings.model,
            )
        domains = sorted(
            set(db.get_domains_needing_embedding(EMBEDDING_VERSION)) | set(other_model)
        )
        force_domains = set()
        if not domains:
            logger.info("[done] Nothing to do: all shards are up-to-date.")
            record("done")
            db.close()
            return
        logger.info("[plan] %d dirty shards: %s", len(domains), domains)

    # Preflight: resolve the embedding engine ONCE before touching any shard.
    # get_corpus_embedder logs whether this rebuild runs on the local
    # sentence-transformers model or on the shared embedding server, and
    # the decision is sticky for the process, so every shard below inherits it.
    # On a local cache-miss under HF_HUB_OFFLINE=1 every domain would otherwise
    # fail with the same traceback wall; fail fast with one line of cause and
    # one command. The traceback is logged at DEBUG only (logging.level: DEBUG).
    from polder_agent_filesystem.rag.embedder import get_corpus_embedder

    try:
        dim = get_corpus_embedder(settings.embeddings).dimension
    except Exception as e:
        cause, command = _explain_preflight_failure(
            e,
            model=settings.embeddings.model,
            offline=os.environ.get("HF_HUB_OFFLINE", ""),
            profile=os.environ.get("POLDER_PROFILE", ""),
        )
        logger.error("[fatal] %s", cause)
        logger.debug("Embedding model preflight traceback", exc_info=True)
        if command:
            print(command)
        record("failed", cause)
        db.close()
        sys.exit(1)
    logger.info("[preflight] embedding model ready (dim=%d)", dim)

    # Route log lines through tqdm.write while progress bars are live, so the
    # periodic ETA log lines don't garble the bar. Point it at the "filesystem"
    # logger explicitly: setup_logging() attaches the console handler there,
    # not to the root logger, so the default `loggers=[logging.root]` would
    # miss it (and duplicate records via a second, unformatted handler).
    from tqdm.contrib.logging import logging_redirect_tqdm

    summary: list[tuple[str, str, int, int, int]] = []
    failed_shards = 0
    with logging_redirect_tqdm(loggers=[logging.getLogger("filesystem")]):
        for i, domain in enumerate(domains, start=1):
            logger.info("[%d/%d] processing domain %s ...", i, len(domains), domain)
            try:
                label, vectors, reused, embedded = _process_domain(
                    db, domain, settings, force=(domain in force_domains)
                )
                summary.append((domain, label, vectors, reused, embedded))
            except Exception as e:
                logger.error("[%s] FAILED: %s", domain, e, exc_info=True)
                # Single-line label: multi-line exception texts break the
                # summary table below; the full traceback is already in the
                # log line above.
                first_line = (str(e).splitlines() or [type(e).__name__])[0]
                summary.append((domain, f"ERROR: {first_line[:70]}", 0, 0, 0))
                failed_shards += 1

    logger.info("=== Summary ===")
    total = total_reused = total_embedded = 0
    for domain, label, vectors, reused, embedded in summary:
        logger.info(
            "  %-20s %-15s %8d vectors  %8d reused  %8d newly embedded",
            domain,
            label,
            vectors,
            reused,
            embedded,
        )
        total += vectors
        total_reused += reused
        total_embedded += embedded
    logger.info(
        "  %-20s %-15s %8d vectors  %8d reused  %8d newly embedded",
        "TOTAL",
        "",
        total,
        total_reused,
        total_embedded,
    )
    if failed_shards:
        # Still exit 0 (unchanged CLI contract), but the run is not searchable as a whole.
        record("failed", f"{failed_shards} of {len(domains)} shards failed to rebuild.")
    else:
        record("done")
    db.close()


if __name__ == "__main__":
    main()
