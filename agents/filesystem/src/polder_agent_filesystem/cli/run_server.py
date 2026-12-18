"""Server entry point of the filesystem agent: ``polder-filesystem-server``.

Binds to ``server.host``/``server.port`` from the configuration (``127.0.0.1:7777`` by
default); ``--host`` and ``--port`` override them. The host must be a loopback address; any
other address stops the process (``polder_sdk.net.require_loopback``): only the API gateway
listens on the network.

    polder-filesystem-server                       # configuration from the load order
    polder-filesystem-server --config my.yaml --port 7778

Stopping: uvicorn runs the app's shutdown only once the open connections have ended, so the
agent's own pipeline run and its calculations are told to stop as soon as the stop signal
arrives (:func:`stopping_server`), not when the shutdown starts: a calculation stream still open
then ends at once with ``stopped``. Connections still open after ``GRACEFUL_SHUTDOWN_S`` are
cancelled, so the shutdown (which waits for the pipeline run and the parse processes) starts
well within run-all's grace period (``shutdown.grace_s``, 20 s by default).
"""

# === Environment guards BEFORE any heavy import ===
import os

os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
os.environ.setdefault("HF_HUB_OFFLINE", "1")

import argparse
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from types import FrameType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import uvicorn

#: Seconds uvicorn waits for open connections after the stop signal before it cancels them and
#: runs the shutdown. With the shutdown's own waits it stays below run-all's grace period.
GRACEFUL_SHUTDOWN_S = 5


def stopping_server(config: "uvicorn.Config", on_signal: Callable[[], None]) -> "uvicorn.Server":
    """A uvicorn server that calls ``on_signal`` when a stop signal arrives, then stops as usual.

    ``on_signal`` runs in the signal handler, so it may only do what is safe there, such as set
    a ``threading.Event``. It runs for the first stop signal only. A stop usually brings two:
    run-all signals the process group, and ``uv run`` forwards the same SIGTERM to this process.
    Python can run the handler for the second one on the same thread while the first is still
    inside ``on_signal``, and a ``threading.Event.set()`` there would then wait forever on the
    lock the first call holds: the server never shut down and was killed (#454).
    """
    import uvicorn

    class _StoppingServer(uvicorn.Server):
        _signalled = False

        def handle_exit(self, sig: int, frame: FrameType | None) -> None:
            if not self._signalled:
                self._signalled = True  # before the call: a nested signal must see it
                on_signal()
            super().handle_exit(sig, frame)

    return _StoppingServer(config)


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
    calculation = app.state.projects.calculation

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        scheduler.start()
        try:
            async with projects_lifespan(app):
                try:
                    yield
                finally:
                    # At once, so a running pipeline run ends its parse processes (and their
                    # LibreOffice conversions) while the project jobs end.
                    scheduler.stop()
        finally:
            scheduler.stop()  # also when the projects' startup or shutdown raised
            # A run that did not stop in time still uses the database: it closes with the
            # process.
            if await scheduler.wait_stopped():
                db.close()

    app.router.lifespan_context = lifespan

    def on_signal() -> None:
        # Events only (safe in a signal handler); the shutdown above does the rest later.
        scheduler.request_stop()
        calculation.stop_event.set()

    logger.info(
        "Starting filesystem agent on %s:%d (config %s, language %s, schedule enabled: %s)",
        host,
        port,
        settings.source_path,
        settings.language,
        settings.schedule.enabled,
    )
    # Only Host names on loopback, against DNS rebinding (polder_sdk.net).
    config = uvicorn.Config(
        loopback_hosts_only(app, host),
        host=host,
        port=port,
        log_level="info",
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_S,
    )
    stopping_server(config, on_signal).run()


if __name__ == "__main__":
    main()
