"""Ingestion pipeline of the Jira agent: ``polder-jira-pipeline``.

Processes the Jira system XML backup ZIPs in ``pipeline.exports_dir``, stores everything in
SQLite, then runs ``python -m polder_agent_jira.cli.rebuild_index`` as a subprocess to build
the per-project FAISS shards.

Usage:
    polder-jira-pipeline                    # ZIP ingestion + index build
    polder-jira-pipeline --no-rebuild       # ingestion only
    polder-jira-pipeline --rebuild-only     # rebuild only, no ingestion
    polder-jira-pipeline --force-full       # full rebuild after ingestion
    polder-jira-pipeline --dry-run          # config + DB check, writes nothing

Exit codes:
    0   run completed
    1   the pipeline or the index rebuild failed; also when only some of the export ZIPs or
        shards failed, after the others were ingested and built
    2   the run completed but found no export ZIPs while the database already
        held issues: almost always missing exports, not an empty backup
        (a supervisor should treat 2 as a warning, not a hard failure)
"""

# === Environment guards BEFORE any heavy import ===
import os

os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
os.environ.setdefault("HF_HUB_OFFLINE", "1")

import argparse
import logging
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from polder_sdk.sigterm import run_child

if TYPE_CHECKING:
    from polder_agent_jira.config import Settings

EXIT_OK = 0
EXIT_ERROR = 1
# Completed, but nothing was ingested while the database already held issues.
EXIT_NO_SOURCES = 2

#: Module run as the index-rebuild subprocess.
REBUILD_MODULE = "polder_agent_jira.cli.rebuild_index"

logger = logging.getLogger("jira.pipeline")


def main(argv: list[str] | None = None) -> int:
    """Run one pipeline pass and return the exit code (see the module docstring)."""
    parser = argparse.ArgumentParser(
        description="Jira agent pipeline: ingestion + FAISS index",
        epilog=(
            "Exit codes: 0 = ok, 1 = failure, "
            "2 = no export ZIPs found while the database already held issues."
        ),
    )
    parser.add_argument(
        "--config",
        "-c",
        default=None,
        help="Configuration file (default: POLDER_JIRA_CONFIG, then config.yaml, "
        "then config.example.yaml in the agent directory)",
    )
    parser.add_argument(
        "--exports-dir",
        default=None,
        help="Directory containing backup ZIPs (default: pipeline.exports_dir)",
    )
    parser.add_argument("--no-rebuild", action="store_true", help="Skip the FAISS index rebuild")
    parser.add_argument(
        "--rebuild-only", action="store_true", help="Only rebuild the FAISS index, skip ingestion"
    )
    parser.add_argument(
        "--force-full",
        action="store_true",
        help="Embed every chunk of ALL shards again. Not needed after changing embeddings.model: "
        "an ordinary run does that.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check config + DB and exit. WRITES NOTHING: the database is opened "
        "read-only, no schema or migration runs, and no pipeline_runs row is "
        "recorded, so the database file stays untouched",
    )
    args = parser.parse_args(argv)

    from polder_agent_jira.config import load_config
    from polder_agent_jira.logging_config import setup_logging
    from polder_agent_jira.storage.database import Database

    settings = load_config(args.config)
    setup_logging(settings.logging)

    db_path = Path(settings.storage.database_path)

    if args.dry_run:
        return _dry_run(settings, db_path)

    db = Database(db_path)
    db.initialize()

    exit_code = EXIT_OK

    if not args.rebuild_only:
        from polder_agent_jira.pipeline.orchestrator import Orchestrator

        logger.info("Pipeline started")
        orch = Orchestrator(settings, db)
        result = orch.run(
            exports_dir=args.exports_dir or settings.pipeline.exports_dir,
        )
        logger.info(
            "Pipeline done: run_id=%d, issues=%d, projects=%s, status=%s",
            result.run_id,
            result.issues_ingested,
            result.projects_touched,
            result.status,
        )

        if result.status == "error":
            logger.error("Pipeline error: %s", result.error_message)
            db.close()
            return EXIT_ERROR

        if result.status == "partial":
            # The rest was ingested: rebuild the index with it, then exit 1.
            logger.error("Pipeline finished with errors: %s", result.error_message)
            exit_code = EXIT_ERROR

        if result.status == "warning":
            # Nothing was ingested while the database already held issues.
            # Keep going (the index rebuild is still valid work) but surface it
            # as exit code 2 instead of a silent success.
            exit_code = EXIT_NO_SOURCES

    db.close()

    if not args.no_rebuild:
        rebuild_code = run_rebuild_subprocess(settings.source_path, force_full=args.force_full)
        if rebuild_code != 0:
            return rebuild_code

    return exit_code


def _dry_run(settings: "Settings", db_path: Path) -> int:
    """Inspect config + database without writing a single byte.

    The database is opened through a `file:...?mode=ro` URI, so neither the schema DDL nor
    a `pipeline_runs` row can touch the file.
    """
    from polder_agent_jira.storage.database import Database

    embeddings = f"model={settings.embeddings.model}, device={settings.embeddings.device}"
    if not db_path.exists():
        print(f"[dry-run] DB: {db_path} (does not exist yet: no ingest has run)")
        print(f"[dry-run] Embeddings: {embeddings}")
        logger.info("Dry-run: config loaded, database does not exist yet — nothing written")
        return EXIT_OK

    db = Database(db_path)
    db.initialize(read_only=True)
    try:
        known = db.get_all_known_projects()
        issue_count = db.count_issues()
    finally:
        db.close()

    logger.info("Dry-run: config loaded, DB opened read-only — nothing written")
    print(f"[dry-run] DB: {db_path} (read-only, nothing written)")
    print(f"[dry-run] Known projects in DB: {known}")
    print(f"[dry-run] Issues in DB: {issue_count}")
    print(f"[dry-run] Embeddings: {embeddings}")
    return EXIT_OK


def run_rebuild_subprocess(config_path: str, *, force_full: bool = False) -> int:
    """Run the index rebuild in a child process and return its exit code.

    A subprocess, never in-process: the embedding libraries are not fork-safe on macOS, so
    the rebuild needs its own interpreter whose environment prelude runs before they load. A
    ``SIGTERM`` to this process ends the rebuild too (``polder_sdk.sigterm``).
    """
    cmd = [sys.executable, "-m", REBUILD_MODULE, "--config", config_path]
    if force_full:
        cmd.append("--force-full")

    logger.info("[rebuild] %s", " ".join(cmd))
    returncode = run_child(cmd)
    if returncode != 0:
        logger.error("[rebuild] %s exited with code %d", REBUILD_MODULE, returncode)
    return returncode


if __name__ == "__main__":
    sys.exit(main())
