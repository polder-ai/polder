"""The shared platform configuration file (``polder.yaml``).

Services that belong to the platform rather than to one agent (fusion, rerank, document tools,
and the API gateway) read their settings from one file, each from its own top-level section::

    fusion:
      port: 8001
    rerank:
      model: cross-encoder/mmarco-mMiniLMv2-L12-H384-v1

A few settings are shared by every component and sit at the top level instead, such as
``language``; :func:`load_value` reads them.

Lookup order: ``POLDER_CONFIG``; otherwise, with ``POLDER_DATA_DIR`` set,
``<data>/config/polder.yaml`` (see :mod:`polder_sdk.paths`); otherwise ``polder.yaml`` in the
project root; otherwise ``polder.example.yaml`` there (logged as a warning, so a fresh checkout
still starts).
``${VAR}`` references are resolved per section, so a missing secret only stops the service
that actually needs it.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

import yaml

from polder_sdk import paths
from polder_sdk.env import resolve_env_refs
from polder_sdk.profile import project_root

logger = logging.getLogger(__name__)

ENV_CONFIG = "POLDER_CONFIG"
CONFIG_NAME = "polder.yaml"
EXAMPLE_NAME = "polder.example.yaml"
#: Top-level section with installation paths (``paths.modelsDir``).
PATHS_SECTION = "paths"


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
    in_data_dir = paths.platform_config_file()
    if in_data_dir is not None and in_data_dir.is_file():
        return in_data_dir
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


def configured_models_dir(path: Path | None = None) -> Path | None:
    """Where models live when not in ``<root>/models``: ``paths.modelsDir``, else ``<data>/models``.

    None means checkout mode without ``paths.modelsDir``: the models stay in the checkout.
    Pair it with :func:`polder_sdk.paths.models_dir` for the effective directory and
    :func:`polder_sdk.paths.hf_home` for the Hugging Face cache that goes with it.

    Raises:
        PlatformConfigError: ``paths`` is not a mapping, ``paths.modelsDir`` is not an absolute
            path, or ``POLDER_DATA_DIR`` is relative.
    """
    override = load_section(PATHS_SECTION, path).get("modelsDir")
    if override is not None and not isinstance(override, str):
        raise PlatformConfigError(f"paths.modelsDir must be a path, not {override!r}")
    try:
        return paths.relocated_models_dir(override)
    except paths.DataDirError as exc:
        raise PlatformConfigError(str(exc)) from exc


def _read_file(config_path: Path) -> dict[str, Any]:
    """The top-level mapping of the platform config file, without env resolution."""
    try:
        data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise PlatformConfigError(f"{config_path} is not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise PlatformConfigError(f"{config_path} must contain a mapping at the top level")
    return data
