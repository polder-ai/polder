"""Server entry point of the filesystem agent: ``polder-filesystem-server``.

Binds to ``server.host``/``server.port`` from the configuration (``127.0.0.1:7777`` by
default); ``--host`` and ``--port`` override them. The host must be a loopback address; any
other address stops the process (``polder_sdk.net.require_loopback``): only the API gateway
listens on the network.

    polder-filesystem-server                       # configuration from the load order
    polder-filesystem-server --config my.yaml --port 7778
"""

# === Environment guards BEFORE any heavy import ===
import os

os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
os.environ.setdefault("HF_HUB_OFFLINE", "1")

import argparse
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager


def main(argv: list[str] | None = None) -> None:
    """Parse the command line, load the configuration, and serve until interrupted."""
    parser = argparse.ArgumentParser(description="Filesystem agent server")
    parser.add_argument(
        "--host", default=None, help="Bind address, loopback only (default: server.host)"
    )
    parser.add_argument("--port", type=int, default=None, help="Port (default: server.port)")
    parser.add_argument(
        "--config",
        "-c",
        default=None,
        help="Configuration file (default: POLDER_FILESYSTEM_CONFIG, then config.yaml, "
        "then config.example.yaml in the agent directory)",
    )
    args = parser.parse_args(argv)

    import uvicorn
    from fastapi import FastAPI

    from polder_agent_filesystem.config import SERVICE_NAME, load_config
    from polder_agent_filesystem.logging_config import setup_logging
    from polder_agent_filesystem.pipeline.scheduler import PipelineScheduler
    from polder_agent_filesystem.projects import ENV_TOKEN as PROJECTS_ENV_TOKEN
    from polder_agent_filesystem.server.app import create_app
    from polder_agent_filesystem.storage.database import Database
    from polder_sdk.bearer import read_token
    from polder_sdk.net import loopback_hosts_only, require_loopback

    settings = load_config(args.config)
    logger = setup_logging(settings.logging)
    try:
        host = require_loopback(args.host or settings.server.host, SERVICE_NAME)
    except ValueError as exc:
        raise SystemExit(f"[error] {exc}") from exc
    port = args.port or settings.server.port

    # Read once, then dropped from the environment: no child process (the index rebuild, a
    # project ingest job, Tesseract) inherits it.
    projects_token = read_token(PROJECTS_ENV_TOKEN)
    os.environ.pop(PROJECTS_ENV_TOKEN, None)

    db = Database(settings.storage.database_path)
    db.initialize()

    scheduler = PipelineScheduler(settings, db)
    app = create_app(settings, db, scheduler, projects_token=projects_token)
    projects_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        scheduler.start()
        async with projects_lifespan(app):
            yield
        scheduler.stop()
        db.close()

    app.router.lifespan_context = lifespan

    logger.info(
        "Starting filesystem agent on %s:%d (config %s, language %s, schedule enabled: %s)",
        host,
        port,
        settings.source_path,
        settings.language,
        settings.schedule.enabled,
    )
    # Only Host names on loopback, against DNS rebinding (polder_sdk.net).
    uvicorn.run(loopback_hosts_only(app, host), host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
