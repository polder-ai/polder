"""One-shot pipeline runner of the filesystem agent: ``polder-filesystem-pipeline``.

Usage:
    polder-filesystem-pipeline                     # scan + parse + classify + rebuild
    polder-filesystem-pipeline --dry-run           # partition report only, writes nothing
    polder-filesystem-pipeline --no-rebuild        # skip the FAISS rebuild subprocess
    polder-filesystem-pipeline --retry-failed      # also parse unchanged failed files again
    polder-filesystem-pipeline --rebuild-only      # only the FAISS rebuild subprocess
    polder-filesystem-pipeline --rollback --extension pdf   # restore previous generation
    polder-filesystem-pipeline --rollback --domain FINANCE
"""

# === Environment guards BEFORE any heavy import ===
import os

os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
os.environ.setdefault("HF_HUB_OFFLINE", "1")

import argparse
import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from polder_agent_filesystem.config import Settings

logger = logging.getLogger("filesystem.run_pipeline")


def main(argv: list[str] | None = None) -> None:
    """Run one pipeline pass (or a rollback) and exit non-zero on failure."""
    parser = argparse.ArgumentParser(description="Filesystem agent pipeline")
    parser.add_argument(
        "--config",
        "-c",
        default=None,
        help="Configuration file (default: POLDER_FILESYSTEM_CONFIG, then config.yaml, "
        "then config.example.yaml in the agent directory)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Partition report only; no parsing/classification. Writes NOTHING: the "
        "database is opened read-only and no pipeline_runs row is recorded.",
    )
    parser.add_argument(
        "--no-rebuild", action="store_true", help="Skip the FAISS rebuild subprocess afterwards."
    )
    parser.add_argument(
        "--rebuild-only", action="store_true", help="Only run the FAISS rebuild subprocess."
    )
    parser.add_argument(
        "--retry-failed",
        action="store_true",
        help="Also parse the files whose last parse failed (an error, no text, or over "
        "parsers.file_timeout_s or parsers.file_memory_limit_mb) although they did not "
        "change: for example after raising a limit or setting up OCR.",
    )
    parser.add_argument(
        "--rollback",
        action="store_true",
        help="Restore the previous generation for matching files.",
    )
    parser.add_argument(
        "--extension", default=None, help="Rollback filter: file extension (for example pdf)."
    )
    parser.add_argument(
        "--domain", default=None, help="Rollback filter: domain key (for example FINANCE)."
    )
    parser.add_argument("--file", default=None, help="Rollback filter: absolute file path.")
    args = parser.parse_args(argv)

    from polder_agent_filesystem.config import load_config
    from polder_agent_filesystem.logging_config import setup_logging
    from polder_agent_filesystem.processor.isolation import children_end_first_on_sigterm

    settings = load_config(args.config)
    setup_logging(settings.logging)
    # `polder stop` and a supervisor send SIGTERM, maybe to this process alone: the parse
    # children end their LibreOffice runs, and the index rebuild ends, before this process does.
    with children_end_first_on_sigterm():
        _run(args, settings)


def _run(args: argparse.Namespace, settings: "Settings") -> None:
    """The pass (or rollback) ``main`` asked for, with its configuration loaded."""
    from polder_agent_filesystem.pipeline.scheduler import run_rebuild_subprocess
    from polder_agent_filesystem.storage.database import Database

    if args.rebuild_only:
        raise SystemExit(run_rebuild_subprocess(settings.source_path))

    db = Database(settings.storage.database_path)
    # --rollback is a write, so it keeps a writable connection even when the
    # operator also typed --dry-run (a combination that would otherwise fail
    # with a bare "attempt to write a readonly database").
    db.initialize(read_only=args.dry_run and not args.rollback)

    if args.rollback:
        if not (args.extension or args.domain or args.file):
            raise SystemExit("--rollback requires --extension, --domain or --file")
        ids = db.find_file_ids(extension=args.extension, domain=args.domain, abspath=args.file)
        restored = sum(1 for fid in ids if db.rollback_file(fid))
        logger.info("[rollback] %d/%d files restored to previous generation", restored, len(ids))
        db.close()
        if restored and not args.no_rebuild:
            raise SystemExit(run_rebuild_subprocess(settings.source_path))
        return

    from polder_agent_filesystem.pipeline.orchestrator import INTERRUPTED, PipelineOrchestrator
    from polder_agent_filesystem.pipeline.progress import record_rebuild_exit
    from polder_agent_filesystem.pipeline.scheduler import tracked_rebuild_args

    # Decided before the run, so a successful run's row says "rebuild pending" (not
    # "finished") until the rebuild below has made its documents searchable.
    rebuild_follows = (
        not args.dry_run
        and not args.no_rebuild
        and settings.research.auto_rebuild_index_after_pipeline
    )
    orchestrator = PipelineOrchestrator(settings, db)
    try:
        result = orchestrator.run(
            dry_run=args.dry_run, rebuild_follows=rebuild_follows, retry_failed=args.retry_failed
        )
        logger.info(
            "[pipeline] %s | %s | failed: %d | domains: %s",
            result.status,
            result.partition_line(),
            result.files_failed,
            result.domains_touched,
        )

        # A failed run must not exit 0: supervisors and schedulers can only see the
        # exit code, and a silent success there hides a broken ingest until someone
        # reads the log by hand. Nor must an interrupted one: its files are not all done.
        if result.status in ("failed", INTERRUPTED):
            raise SystemExit(1)

        if result.status == "done" and rebuild_follows and result.run_id is not None:
            # The database stays open while the rebuild runs (WAL: an idle connection holds
            # no lock), to close the rebuild state when the subprocess could not record it.
            try:
                returncode = run_rebuild_subprocess(
                    settings.source_path, tracked_rebuild_args(result.run_id)
                )
            except OSError:
                db.set_rebuild(result.run_id, "failed", "Could not start the index rebuild.")
                raise
            record_rebuild_exit(db, result.run_id, returncode)
            raise SystemExit(returncode)
    finally:
        db.close()


if __name__ == "__main__":
    main()
