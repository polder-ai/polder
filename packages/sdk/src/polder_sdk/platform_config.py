"""The shared platform configuration file (``polder.yaml``).

Services that belong to the platform rather than to one agent (fusion, rerank, document tools,
and the API gateway) read their settings from one file, each from its own top-level section::

    fusion:
      port: 8001
    rerank:
      model: cross-encoder/mmarco-mMiniLMv2-L12-H384-v1

A few settings are shared by every component and sit at the top level instead, such as
``language``; :func:`load_value` reads them.

Lookup order: ``POLDER_CONFIG``; otherwise ``polder.yaml`` in the project root; otherwise
``polder.example.yaml`` there (logged as a warning, so a fresh checkout still starts).
``${VAR}`` references are resolved per section, so a missing secret only stops the service
that actually needs it.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

import yaml

from polder_sdk.env import resolve_env_refs
from polder_sdk.profile import project_root

logger = logging.getLogger(__name__)

ENV_CONFIG = "POLDER_CONFIG"
CONFIG_NAME = "polder.yaml"
EXAMPLE_NAME = "polder.example.yaml"


class PlatformConfigError(ValueError):
    """The platform config file exists but cannot be used."""


def platform_config_path() -> Path | None:
    """Path of the platform config file, or None when there is none at all."""
    override = os.environ.get(ENV_CONFIG, "").strip()
    if override:
        path = Path(override).expanduser()
        if not path.is_file():
            raise PlatformConfigError(f"{ENV_CONFIG} points to a missing file: {path}")
        return path
    root = project_root()
    if (root / CONFIG_NAME).is_file():
        return root / CONFIG_NAME
    if (root / EXAMPLE_NAME).is_file():
        logger.warning("no %s in %s; using %s", CONFIG_NAME, root, EXAMPLE_NAME)
        return root / EXAMPLE_NAME
    return None


def load_section(name: str, path: Path | None = None) -> dict[str, Any]:
    """Return the ``name`` section of the platform config, with env references resolved.

    A missing file or section yields ``{}`` so services can fall back to their defaults.

    Raises:
        PlatformConfigError: if the file is not valid YAML or the section is not a mapping.
        polder_sdk.env.UnresolvedEnvVarError: if the section references an unset variable.
    """
    config_path = path or platform_config_path()
    if config_path is None:
        return {}
    section = _read_file(config_path).get(name)
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise PlatformConfigError(f"section {name!r} in {config_path} must be a mapping")
    resolved: dict[str, Any] = resolve_env_refs(section)
    return resolved


def load_value(name: str, path: Path | None = None) -> Any:
    """Return the top-level setting ``name`` (a scalar, such as ``language``), env refs resolved.

    A missing file or key yields None, so callers can fall back to their own default.

    Raises:
        PlatformConfigError: if the file is not valid YAML or the value is a mapping or a list.
        polder_sdk.env.UnresolvedEnvVarError: if the value references an unset variable.
    """
    config_path = path or platform_config_path()
    if config_path is None:
        return None
    value = _read_file(config_path).get(name)
    if isinstance(value, dict | list):
        raise PlatformConfigError(f"top-level key {name!r} in {config_path} must be a single value")
    return resolve_env_refs(value)


def _read_file(config_path: Path) -> dict[str, Any]:
    """The top-level mapping of the platform config file, without env resolution."""
    try:
        data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise PlatformConfigError(f"{config_path} is not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise PlatformConfigError(f"{config_path} must contain a mapping at the top level")
    return data
