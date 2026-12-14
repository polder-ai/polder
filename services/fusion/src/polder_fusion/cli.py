"""Command-line entry point of the fusion service: ``polder-fusion``.

Serves the FastAPI app on ``fusion.host``/``fusion.port`` from the platform config file
(overridable with ``POLDER_FUSION_HOST``/``POLDER_FUSION_PORT``). The host must be a loopback
address; anything else is rejected at startup.
"""

from __future__ import annotations

import logging

import uvicorn
from pydantic import ValidationError

from polder_fusion.app import app
from polder_fusion.config import get_assistant_settings, get_settings
from polder_sdk.env import UnresolvedEnvVarError
from polder_sdk.net import loopback_hosts_only
from polder_sdk.platform_config import PlatformConfigError, platform_config_path
from polder_sdk.profile import ProfileError

try:  # python-json-logger 3.x moved the formatter; 2.x keeps it in ``jsonlogger``
    from pythonjsonlogger import json as json_logger
except ImportError:  # pragma: no cover - python-json-logger 2.x
    from pythonjsonlogger import jsonlogger as json_logger  # type: ignore[no-redef, unused-ignore]


def configure_logging() -> None:
    """Log structured JSON to stderr at INFO level."""
    handler = logging.StreamHandler()
    handler.setFormatter(
        json_logger.JsonFormatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    logging.basicConfig(level=logging.INFO, handlers=[handler])


def main() -> None:
    """Load the settings and serve until interrupted."""
    try:
        settings = get_settings()
    except (ValidationError, PlatformConfigError, UnresolvedEnvVarError, ProfileError) as exc:
        raise SystemExit(f"polder-fusion: invalid configuration: {exc}") from exc
    try:
        get_assistant_settings()
    except (ValidationError, PlatformConfigError, UnresolvedEnvVarError) as exc:
        # Shared with the API gateway, so name the file: the fix may be needed there.
        raise SystemExit(
            f"polder-fusion: invalid assistant section in {platform_config_path()} "
            f"(or POLDER_ASSISTANT_*): {exc}"
        ) from exc
    configure_logging()
    # Only Host names on loopback: a page on another name that resolves to 127.0.0.1 (DNS
    # rebinding) cannot reach the service through the browser.
    uvicorn.run(
        loopback_hosts_only(app, settings.host),
        host=settings.host,
        port=settings.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
