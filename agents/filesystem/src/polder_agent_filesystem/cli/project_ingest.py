"""One project ingest job: ``polder-filesystem-project-ingest --project <id>``.

The server's job queue (``projects/jobs.py``) runs this as a SUBPROCESS, never in-process:
embedding libraries are not fork-safe on macOS, so the environment prelude of the index rebuild
(``rebuild_index._prepare_environment``) runs first in ``main()``, before any heavy import.
Importing this module leaves the environment alone. It also works by hand, for example to retry
a project after the embedding server was down:

    polder-filesystem-project-ingest --project 0b6f3f5e-1c2d-4e5f-8a9b-0c1d2e3f4a5b

It parses the project's queued documents and brings its shard up to date (see
``projects/ingest.py``). Run it only while no job for the same project runs in the server.
Exit code 0 also when documents failed: their status says why. 2 for an invalid id, 1 for an
unexpected error.

With ``--ephemeral`` the id names an incognito session under ``projects.ephemeral_dir``
(ADR 0020) instead of a project. The server then also points ``TMPDIR``, ``TEMP`` and ``TMP``
into the session directory, so no parser leaves a temporary copy in the system's temporary
directory.
"""

from __future__ import annotations

import argparse
import logging
import sys

from polder_agent_filesystem.cli.rebuild_index import _prepare_environment

logger = logging.getLogger("filesystem.projects.ingest")


def main(argv: list[str] | None = None) -> None:
    """Run one ingest job for the project named on the command line."""
    _prepare_environment()
    parser = argparse.ArgumentParser(description="Parse and index one project's documents")
    parser.add_argument("--project", required=True, help="Project id (a lowercase UUIDv4)")
    parser.add_argument(
        "--ephemeral",
        action="store_true",
        help="The id is an incognito session under projects.ephemeral_dir, not a project",
    )
    parser.add_argument(
        "--config",
        "-c",
        default=None,
        help="Configuration file (default: POLDER_FILESYSTEM_CONFIG, then config.yaml, "
        "then config.example.yaml in the agent directory)",
    )
    args = parser.parse_args(argv)

    from polder_agent_filesystem.config import load_config
    from polder_agent_filesystem.logging_config import setup_logging
    from polder_agent_filesystem.processor.isolation import children_end_first_on_sigterm
    from polder_agent_filesystem.projects import is_valid_id
    from polder_agent_filesystem.projects.ingest import ingest_project

    if not is_valid_id(args.project):
        print("[error] --project must be a lowercase UUIDv4", file=sys.stderr)
        sys.exit(2)

    settings = load_config(args.config)
    if args.ephemeral:
        from polder_agent_filesystem.projects.ephemeral import session_settings

        settings = session_settings(settings)
    setup_logging(settings.logging)
    try:
        # A cancelled job gets SIGTERM: the parse children end their LibreOffice runs first. The
        # job runs in a process group of its own, so it also ends that way once the server is
        # gone (a kill of the server's group does not reach it).
        with children_end_first_on_sigterm(with_parent=True):
            ingest_project(settings, args.project)
    except Exception as exc:
        if args.ephemeral:
            # A parser's message can quote the document, which must not reach the log.
            logger.error(
                "Incognito session %s: ingest job failed (%s)", args.project, type(exc).__name__
            )
        else:
            logger.error("Project %s: ingest job failed", args.project, exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
