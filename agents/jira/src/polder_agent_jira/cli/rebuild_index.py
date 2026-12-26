"""Per-project incremental FAISS index builder: ``polder-jira-rebuild-index``.

Invoked as a SUBPROCESS by the pipeline command (``python -m
polder_agent_jira.cli.rebuild_index``), never in-process: FAISS and the embedding libraries
are not fork-safe on macOS, so the environment prelude (``_prepare_environment``, the first
statement of ``main()``) must run before any of them is imported. Importing this module leaves
the environment alone. Also works standalone:

    polder-jira-rebuild-index                            # incremental, all dirty projects
    polder-jira-rebuild-index --project PROJ             # only PROJ, incremental
    polder-jira-rebuild-index --project PROJ --force     # embed all of PROJ again
    polder-jira-rebuild-index --project PROJ --project OPS
    polder-jira-rebuild-index --force-full               # embed ALL shards again
    polder-jira-rebuild-index --migrate-metadata         # sidecars -> format 2, no embedding

Ordinary rebuilds are reconstruct-based: vectors of unchanged issues are read back out of the
previous shard, so only the chunks of changed or new issues are embedded. The forced ones reuse
nothing; use --force-full after changing embeddings.model. Every shard line reports the split as
`N reused / M newly embedded`.

A failed shard does not stop the others; the command then exits 1 and names it.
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

# Child of the "jira" logger that logging_config.setup_logging() configures,
# so every line below lands in the agent log file as well as on the console.
logger = logging.getLogger("jira.rebuild_index")


def _to_doc(issue: dict, db: Any = None) -> dict:
    """Build one index document, including its issue-level images.

    `_images_by_name` is an internal hand-off to IndexManager; underscore
    keys are stripped before anything is written to a shard.
    """
    doc: dict[str, Any] = {
        "issue_key": issue["issue_key"],
        "summary": issue.get("summary") or "",
        "text": issue["full_text"],
        "metadata": {
            "project_key": issue["project_key"],
            "issue_key": issue["issue_key"],
            "status": issue.get("status") or "",
            "updated": issue.get("updated") or "",
        },
    }

    if db is not None:
        images_by_name: dict[str, dict] = {}
        for row in db.get_media_for_issue(issue["issue_key"]):
            file_name = row.get("file_name") or ""
            images_by_name[file_name] = {
                "media_id": row.get("media_id"),
                "file_name": file_name,
                "mime": row.get("mime") or "",
                "caption": row.get("caption") or "",
                "width": row.get("width"),
                "height": row.get("height"),
                # Jira-native attachment id: lets synthesize build the
                # {base}/secure/attachment/{attachment_id}/{file_name}
                # deep link at query time.
                "attachment_id": row.get("attachment_id") or "",
            }
        if images_by_name:
            doc["_images_by_name"] = images_by_name

    return doc


def _known_projects_from_disk(settings: Any) -> list[str]:
    """Discover shard projects from the metadata sidecars on disk.

    Deliberately database-free: the sidecar migration touches nothing but the
    JSON files, so it must not open (and thus dirty) the SQLite database.
    """
    index_dir = Path(settings.embeddings.index_dir)
    prefix = settings.embeddings.index_prefix
    offset = len(prefix) + len("_meta_")
    return sorted(p.stem[offset:] for p in index_dir.glob(f"{prefix}_meta_*.json"))


def _migrate_metadata(settings: Any, projects: list[str]) -> None:
    """Stamp every sidecar with doc_keys and the format version.

    Embedding-free and index-free: only the JSON sidecars are rewritten.
    """
    from polder_agent_jira.rag.index_manager import IndexManager

    changed = 0
    for project_key in projects:
        mgr = IndexManager(settings.embeddings, project_key=project_key)
        try:
            did_change, message = mgr.migrate_metadata_format()
        except Exception as e:  # one bad sidecar must not stop the rest
            logger.error("[%s] metadata migration FAILED: %s", project_key, e, exc_info=True)
            continue
        changed += int(did_change)
        logger.info("[%s] metadata migration: %s", project_key, message)
    logger.info(
        "[done] metadata migration finished: %d of %d sidecars updated", changed, len(projects)
    )


def _process_project(
    db: Any, project_key: str, settings: Any, force: bool
) -> tuple[str, int, int, int]:
    """Process one project shard.

    Returns (status_label, vectors_in_shard, reused_vectors, embedded_vectors).
    The last two feed the `N reused / M newly embedded` reporting.
    """
    from polder_agent_jira.rag.index_manager import IndexManager
    from polder_agent_jira.storage.database import compute_text_hash
    from polder_agent_jira.storage.versioning import EMBEDDING_VERSION

    def _manager() -> IndexManager:
        return IndexManager(
            settings.embeddings,
            project_key=project_key,
            max_images_per_chunk=settings.media.max_per_source,
        )

    if force:
        all_issues = db.get_issues_with_text_for_project(project_key)
        if not all_issues:
            logger.info("[%s] no issues with full_text — skip", project_key)
            return "skip", 0, 0, 0
        mgr = _manager()
        mgr.rebuild_from([_to_doc(i, db) for i in all_issues], reuse=False)
        mgr.save()
        for it in all_issues:
            db.mark_embedded(it["id"], EMBEDDING_VERSION, compute_text_hash(it["full_text"]))
        stats = mgr.last_rebuild_stats
        logger.info(
            "[%s] rebuild (force): %d issues -> %d vectors (%s)",
            project_key,
            len(all_issues),
            mgr.total_vectors,
            stats.as_log_fragment(),
        )
        return "rebuild", mgr.total_vectors, stats.reused, stats.embedded

    candidates = db.get_issues_to_embed_for_project(project_key, EMBEDDING_VERSION)
    mgr = _manager()
    refusal = mgr.append_refusal()
    if not candidates and refusal is None:
        logger.info("[%s] up-to-date (%d vectors), skip", project_key, mgr.total_vectors)
        return "skip", mgr.total_vectors, 0, 0

    # A candidate that was embedded before still has its old chunks in the shard (its text changed,
    # or EMBEDDING_VERSION went up), and a flat index has no point delete: rebuild, never append.
    already_in_shard = any(c.get("embedding_version") is not None for c in candidates)

    if refusal is not None or already_in_shard:
        all_issues = db.get_issues_with_text_for_project(project_key)
        mgr.rebuild_from([_to_doc(i, db) for i in all_issues])
        mgr.save()
        for it in all_issues:
            db.mark_embedded(it["id"], EMBEDDING_VERSION, compute_text_hash(it["full_text"]))
        stats = mgr.last_rebuild_stats
        logger.info(
            "[%s] rebuild (%s): %d dirty -> %d issues -> %d vectors (%s)",
            project_key,
            refusal or "documents changed or an older embedding version",
            len(candidates),
            len(all_issues),
            mgr.total_vectors,
            stats.as_log_fragment(),
        )
        return "rebuild", mgr.total_vectors, stats.reused, stats.embedded

    mgr.add_documents_incremental([_to_doc(c, db) for c in candidates])
    mgr.save()
    for c in candidates:
        db.mark_embedded(c["id"], EMBEDDING_VERSION, compute_text_hash(c["full_text"]))
    stats = mgr.last_rebuild_stats
    logger.info(
        "[%s] incremental: +%d issues -> %d vectors (%s)",
        project_key,
        len(candidates),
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
        macos_fork_safety(sys.platform)
        with contextlib.suppress(RuntimeError):  # already set
            multiprocessing.set_start_method("spawn")

    os.environ["LOKY_MAX_CPU_COUNT"] = "1"
    os.environ["TOKENIZERS_PARALLELISM"] = "false"
    # Single-threaded BLAS is a macOS fork-safety measure, not a universal
    # requirement: pinning it everywhere would throttle bge-m3 to one core on a
    # many-core ingest machine. Elsewhere POLDER_JIRA_EMBED_THREADS wins,
    # otherwise min(cores, 16).
    if sys.platform == "darwin":
        os.environ["OMP_NUM_THREADS"] = "1"
        os.environ["MKL_NUM_THREADS"] = "1"
    else:
        threads = os.environ.get("POLDER_JIRA_EMBED_THREADS") or str(min(os.cpu_count() or 4, 16))
        os.environ["OMP_NUM_THREADS"] = threads
        os.environ["MKL_NUM_THREADS"] = threads
    # setdefault, not assignment: an operator can pass an explicit HF_HUB_OFFLINE=0
    # for a one-time model-cache warmup; the offline default still applies
    # whenever the variable is absent.
    os.environ.setdefault("HF_HUB_OFFLINE", "1")


def main(argv: list[str] | None = None) -> None:
    """Rebuild the dirty (or the named) project shards."""
    _prepare_environment()
    parser = argparse.ArgumentParser(
        description="Per-project incremental FAISS index builder (Jira agent)",
    )
    parser.add_argument(
        "--config",
        "-c",
        default=None,
        help="Configuration file (default: POLDER_JIRA_CONFIG, then config.yaml, "
        "then config.example.yaml in the agent directory)",
    )
    parser.add_argument(
        "--project",
        "-p",
        action="append",
        default=None,
        help="Process only this project key (repeatable). Default: all dirty projects.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Combined with --project: embed every chunk of the named shard(s) again.",
    )
    parser.add_argument(
        "--force-full",
        action="store_true",
        help="Embed every chunk of ALL shards again; needed after changing embeddings.model.",
    )
    parser.add_argument(
        "--migrate-metadata",
        action="store_true",
        help="Only upgrade the metadata sidecars to format 2 (adds doc_key per "
        "record). Embedding-free: no model is loaded and no .faiss file "
        "is touched.",
    )
    args = parser.parse_args(argv)

    from polder_agent_jira.config import load_config
    from polder_agent_jira.logging_config import setup_logging
    from polder_agent_jira.storage.database import Database
    from polder_agent_jira.storage.versioning import EMBEDDING_VERSION

    settings = load_config(args.config)
    # The agent's own logging setup (file + console), so an hour of embedding
    # leaves a trace in the agent log file and not only on the console.
    setup_logging(settings.logging)

    if args.migrate_metadata:
        # Sidecar-only: no database, no embedding model, no .faiss write.
        _migrate_metadata(settings, args.project or _known_projects_from_disk(settings))
        return

    # Resolve the embedding engine once, before any shard: this logs whether
    # the corpus runs on the local sentence-transformers model or on the
    # shared embedding server. Constructing it is free (the local model only
    # loads on first use), and the decision is sticky for the process, so
    # every IndexManager below inherits it.
    from polder_agent_jira.rag.embedder import get_corpus_embedder

    get_corpus_embedder(settings.embeddings)

    db = Database(settings.storage.database_path)
    db.initialize()

    if args.force_full:
        projects = db.get_all_known_projects()
        force_set = set(projects)
        logger.info("[plan] --force-full: %d shards rebuilding: %s", len(projects), projects)
    elif args.project:
        projects = args.project
        force_set = set(args.project) if args.force else set()
        logger.info(
            "[plan] --project %s: %s", projects, "force rebuild" if args.force else "incremental"
        )
    else:
        projects = sorted(db.get_projects_needing_embedding(EMBEDDING_VERSION))
        force_set = set()
        if not projects:
            logger.info("[done] Nothing to do: all shards up-to-date.")
            db.close()
            return
        logger.info("[plan] %d dirty shards: %s", len(projects), projects)

    summary: list[tuple[str, str, int, int, int]] = []
    failed: list[str] = []
    for pkey in projects:
        try:
            label, vectors, reused, embedded = _process_project(
                db,
                pkey,
                settings,
                force=(pkey in force_set),
            )
            summary.append((pkey, label, vectors, reused, embedded))
        except Exception as e:
            logger.error("[%s] FAILED: %s", pkey, e, exc_info=True)
            # Single-line label: a multi-line exception text breaks the
            # summary table; the full traceback is in the log line above.
            first_line = (str(e).splitlines() or [type(e).__name__])[0]
            summary.append((pkey, f"ERROR: {first_line[:70]}", 0, 0, 0))
            failed.append(pkey)

    logger.info("=== Summary ===")
    total = total_reused = total_embedded = 0
    for pkey, label, vectors, reused, embedded in summary:
        logger.info(
            "  %-20s %-15s %8d vectors  %8d reused  %8d newly embedded",
            pkey,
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

    db.close()

    if failed:
        logger.error("%d of %d shards failed: %s", len(failed), len(projects), ", ".join(failed))
        sys.exit(1)


if __name__ == "__main__":
    main()
