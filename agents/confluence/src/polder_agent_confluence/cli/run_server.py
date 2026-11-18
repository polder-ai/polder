"""Server entry point of the Confluence agent: ``polder-confluence-server``.

Binds to ``server.host``/``server.port`` from the configuration (``127.0.0.1:8888`` by
default); ``--host`` and ``--port`` override them. The host must be a loopback address: the
agent has no authentication of its own and is reached only through the API gateway, so any
other address stops the process (``polder_sdk.net.require_loopback``).

    polder-confluence-server                       # configuration from the load order
    polder-confluence-server --config my.yaml --port 8889
"""

# === Fork-safety prelude: MUST run before ANY heavy import ===
import contextlib
import multiprocessing
import os
import sys

# sys.platform, not platform.system(): the latter routes through WMI on
# Windows (Python 3.12+) and hangs indefinitely when Winmgmt is wedged.
if sys.platform == "darwin":
    os.environ["OBJC_DISABLE_INITIALIZE_FORK_SAFETY"] = "YES"
    os.environ["no_proxy"] = "*"
    with contextlib.suppress(RuntimeError):  # already set
        multiprocessing.set_start_method("spawn")

os.environ.setdefault("LOKY_MAX_CPU_COUNT", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("HF_HUB_OFFLINE", "1")

import argparse


def main(argv: list[str] | None = None) -> None:
    """Parse the command line, load the configuration, and serve until interrupted."""
    parser = argparse.ArgumentParser(description="Confluence agent server")
    parser.add_argument(
        "--config",
        "-c",
        default=None,
        help="Configuration file (default: POLDER_CONFLUENCE_CONFIG, then config.yaml, "
        "then config.example.yaml in the agent directory)",
    )
    parser.add_argument(
        "--host", default=None, help="Bind address, loopback only (default: server.host)"
    )
    parser.add_argument("--port", "-p", type=int, default=None, help="Port (default: server.port)")
    args = parser.parse_args(argv)

    from polder_agent_confluence.config import SERVICE_NAME, load_config
    from polder_agent_confluence.logging_config import setup_logging
    from polder_sdk.net import loopback_hosts_only, require_loopback

    settings = load_config(args.config)
    logger = setup_logging(settings.logging)
    try:
        host = require_loopback(args.host or settings.server.host, SERVICE_NAME)
    except ValueError as exc:
        raise SystemExit(f"[error] {exc}") from exc
    port = args.port or settings.server.port

    import uvicorn

    from polder_agent_confluence.server.app import create_app

    app = create_app(settings)
    logger.info(
        "Starting Confluence agent on %s:%d (config %s, language %s)",
        host,
        port,
        settings.source_path,
        settings.language,
    )
    # Only Host names on loopback, against DNS rebinding (polder_sdk.net).
    uvicorn.run(loopback_hosts_only(app, host), host=host, port=port)


if __name__ == "__main__":
    main()
