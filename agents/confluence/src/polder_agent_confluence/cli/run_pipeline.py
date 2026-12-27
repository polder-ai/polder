"""Ingestion pipeline of the Confluence agent: ``polder-confluence-pipeline``.

Processes the space exports (and optionally the Confluence REST API), stores everything in
SQLite, and then runs the index rebuild as a subprocess
(``python -m polder_agent_confluence.cli.rebuild_index``) to build the per-space FAISS shards.

Usage:
    polder-confluence-pipeline                          # process exports + rebuild the index
    polder-confluence-pipeline --no-rebuild             # process only, no index rebuild
    polder-confluence-pipeline --sync-api               # also sync through the REST API
    polder-confluence-pipeline --sync-api --space HR    # API sync for one space
    polder-confluence-pipeline --dry-run                # read config + database, write nothing
    polder-confluence-pipeline --rebuild-only           # only rebuild the index (no ingestion)
    polder-confluence-pipeline --force-full             # full index rebuild after processing

Exit codes:
    0   the run succeeded
    1   the run failed (pipeline or rebuild error); also when only some of the sources or
        shards failed, after the others were ingested and built
    2   warning: no exports were found while the database already holds pages. Almost
        certainly an environment problem (exports not fetched onto this machine), not a
        legitimately empty run, so supervisors can count it as a warning and carry on.
"""

# === Environment guards BEFORE any heavy import ===
import os

os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
os.environ.setdefault("HF_HUB_OFFLINE", "1")

import argparse
import logging
import sys
from pathlib import Path
from typing import Any

from polder_sdk.sigterm import run_child

#: Module that the rebuild subprocess runs (``python -m``).
REBUILD_MODULE = "polder_agent_confluence.cli.rebuild_index"


def main(argv: list[str] | None = None) -> None:
    """Run one pipeline pass and exit with the code documented in the module docstring."""
    parser = argparse.ArgumentParser(
        description="Confluence pipeline: ingestion + FAISS index rebuild"
    )
    parser.add_argument(
        "--config",
        "-c",
        default=None,
        help="Configuration file (default: POLDER_CONFLUENCE_CONFIG, then config.yaml, "
        "then config.example.yaml in the agent directory)",
    )
    parser.add_argument(
        "--sync-api",
        action="store_true",
        help="Also sync through the Confluence REST API (requires api.enabled: true)",
    )
    parser.add_argument("--space", "-s", help="Limit the API sync to one space key")
    parser.add_argument(
        "--exports-dir",
        default=None,
        help="Directory with the space exports (default: pipeline.exports_dir)",
    )
    parser.add_argument("--no-rebuild", action="store_true", help="Skip the FAISS index rebuild")
    parser.add_argument(
        "--rebuild-only", action="store_true", help="Only rebuild the FAISS index, no ingestion"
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
        help="Check the configuration and the database without processing anything. "
        "WRITES NOTHING: the database is opened read-only (no schema update, no "
        "pipeline_runs row), so the database file stays unchanged.",
    )
    args = parser.parse_args(argv)

    from polder_agent_confluence.config import load_config
    from polder_agent_confluence.logging_config import setup_logging
    from polder_agent_confluence.storage.database import Database

    settings = load_config(args.config)
    setup_logging(settings.logging)
    logger = logging.getLogger("confluence.pipeline")

    db_path = Path(settings.storage.database_path)
    exports_dir = Path(args.exports_dir or settings.pipeline.exports_dir)

    if args.dry_run:
        _dry_run(settings, db_path, logger)
        return

    db = Database(db_path)
    db.initialize()

    sources_missing = False
    partial = False

    if not args.rebuild_only:
        from polder_agent_confluence.pipeline.orchestrator import Orchestrator

        logger.info("Pipeline started")
        orch = Orchestrator(settings, db, project_root=settings.base_dir)
        result = orch.run(
            sync_api=args.sync_api,
            space_key=args.space,
            exports_dir=exports_dir,
        )
        logger.info(
            "Pipeline done: run_id=%d, pages=%d, spaces=%s, status=%s",
            result.run_id,
            result.pages_ingested,
            result.spaces_touched,
            result.status,
        )

        if result.status == "error":
            logger.error("Pipeline error: %s", result.error_message)
            db.close()
            sys.exit(1)

        sources_missing = result.sources_missing
        partial = result.status == "partial"
        if partial:
            # The rest was ingested: rebuild the index with it, then exit 1.
            logger.error("Pipeline finished with errors: %s", result.error_message)

    db.close()

    if not args.no_rebuild:
        _run_rebuild_index(settings.source_path, force_full=args.force_full)

    if partial:
        sys.exit(1)

    if sources_missing:
        # The run itself went fine, but there was nothing to process while the
        # database is already filled. Exit 2 so a supervisor counts this as a
        # warning and the other agents simply carry on.
        logger.warning(
            "No exports found in %s while the database already holds pages: exit code 2 (warning)",
            exports_dir,
        )
        sys.exit(2)


def _dry_run(settings: Any, db_path: Path, logger: logging.Logger) -> None:
    """Show the configuration and database state without writing anything.

    The database is opened read-only (``file:...?mode=ro``): no schema update, no WAL
    switch, and no pipeline_runs row, so a dry run never touches the database file.
    """
    from polder_agent_confluence.storage.database import Database

    print(f"[dry-run] DB: {db_path}")
    print("[dry-run] Read-only: nothing is written")
    if not db_path.exists():
        logger.info("Dry run: no database at %s yet", db_path)
        print("[dry-run] The database does not exist yet: nothing has been ingested")
        _print_embeddings_config(settings)
        return

    db = Database(db_path)
    try:
        db.initialize(read_only=True)
        known_spaces = db.get_all_known_spaces()
        page_count = db.count_pages()
    except Exception as exc:  # a dry run must never fail hard
        logger.warning("Dry run: database could not be opened read-only: %s", exc)
        print(f"[dry-run] Could not open the database read-only: {exc}")
        print(
            "[dry-run] Is there still a -wal file next to it? Checkpoint the database "
            "first (for example: sqlite3 <db> 'PRAGMA wal_checkpoint(TRUNCATE)')."
        )
        _print_embeddings_config(settings)
        return
    finally:
        db.close()

    logger.info("Dry run: configuration loaded, database read read-only, no processing")
    print(f"[dry-run] Known spaces in DB: {known_spaces}")
    print(f"[dry-run] Pages in DB: {page_count}")
    _print_embeddings_config(settings)


def _print_embeddings_config(settings: Any) -> None:
    print(
        f"[dry-run] Embeddings config: model={settings.embeddings.model}, "
        f"device={settings.embeddings.device}"
    )


def rebuild_command(config_path: str, *, force_full: bool = False) -> list[str]:
    """The command line of the index rebuild subprocess."""
    cmd = [sys.executable, "-m", REBUILD_MODULE]
    if config_path:
        cmd += ["--config", config_path]
    if force_full:
        cmd.append("--force-full")
    return cmd


def _run_rebuild_index(config_path: str, *, force_full: bool = False) -> None:
    """Run the index rebuild as a subprocess (embedding libraries are not fork-safe on macOS).

    Exits with the subprocess's return code when it fails. A ``SIGTERM`` to this process ends the
    rebuild too (``polder_sdk.sigterm``).
    """
    cmd = rebuild_command(config_path, force_full=force_full)
    cwd = Path(config_path).parent if config_path else None
    print(f"[rebuild] {' '.join(cmd)}")
    returncode = run_child(cmd, cwd=cwd)
    if returncode != 0:
        print(f"[rebuild] {REBUILD_MODULE} exited with code {returncode}", file=sys.stderr)
        sys.exit(returncode)


if __name__ == "__main__":
    main()
