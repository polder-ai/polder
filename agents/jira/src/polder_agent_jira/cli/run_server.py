"""Server entry point of the Jira agent: ``polder-jira-server``.

Binds to ``server.host``/``server.port`` from the configuration (``127.0.0.1:9999`` by
default); ``--host`` and ``--port`` override them. The host must be a loopback address: the
agent API has no authentication of its own and is reached through the API gateway.

    polder-jira-server                          # configuration from the load order
    polder-jira-server --config my.yaml --port 8012
"""

import argparse
import contextlib
import multiprocessing
import os
import sys

from polder_sdk.device import macos_fork_safety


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

    os.environ.setdefault("LOKY_MAX_CPU_COUNT", "1")
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
    os.environ.setdefault("OMP_NUM_THREADS", "1")
    os.environ.setdefault("MKL_NUM_THREADS", "1")
    os.environ.setdefault("HF_HUB_OFFLINE", "1")


def main(argv: list[str] | None = None) -> None:
    """Parse the command line, load the configuration, and serve until interrupted."""
    _prepare_environment()
    parser = argparse.ArgumentParser(description="Jira agent server")
    parser.add_argument(
        "--config",
        "-c",
        default=None,
        help="Configuration file (default: POLDER_JIRA_CONFIG, then config.yaml, "
        "then config.example.yaml in the agent directory)",
    )
    parser.add_argument(
        "--host", default=None, help="Bind address, loopback only (default: server.host)"
    )
    parser.add_argument("--port", "-p", type=int, default=None, help="Port (default: server.port)")
    args = parser.parse_args(argv)

    import uvicorn

    from polder_agent_jira.config import SERVICE_NAME, load_config
    from polder_agent_jira.logging_config import setup_logging
    from polder_agent_jira.server.app import create_app
    from polder_sdk.net import loopback_hosts_only, require_loopback

    settings = load_config(args.config)
    logger = setup_logging(settings.logging)
    host = require_loopback(args.host or settings.server.host, SERVICE_NAME)
    port = args.port or settings.server.port

    app = create_app(settings)
    logger.info(
        "Starting Jira agent on %s:%d (config %s, language %s)",
        host,
        port,
        settings.source_path,
        settings.language,
    )
    # Only Host names on loopback, against DNS rebinding (polder_sdk.net).
    uvicorn.run(loopback_hosts_only(app, host), host=host, port=port)


if __name__ == "__main__":
    main()
