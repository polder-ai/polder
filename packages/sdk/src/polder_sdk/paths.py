"""Where Polder keeps its writable state: a git checkout, or one per-user data directory.

Two modes, chosen by one environment variable (ADR 0007):

* **Checkout mode** (``POLDER_DATA_DIR`` unset or empty). Everything stays where it has always
  been: agent configs, indices, and databases under ``agents/<id>/``, the gateway database in
  ``data/``, GGUF models in ``models/``, the Hugging Face cache in the user cache. Every
  function here returns None (or the checkout path) in this mode, so callers keep their
  existing behavior exactly.
* **Data-directory mode** (``POLDER_DATA_DIR`` names an absolute directory). Writable state
  moves under it::

      <data>/config/polder.yaml                 platform config (looked up before the repo's)
      <data>/config/agents/<id>/config.yaml     agent configs written by setup
      <data>/models/                            GGUF models
      <data>/models/huggingface/                HF_HOME (the Hugging Face cache)
      <data>/index/<id>/                        an agent's database, index shards, media
      <data>/db/                                the API gateway's database
      <data>/logs/<component>/                  log files
      <data>/branding/                          reserved for branding assets

The launcher always sets the variable; :func:`default_data_dir` gives it the OS convention
(macOS ``~/Library/Application Support/Polder``, Windows ``%LOCALAPPDATA%\\Polder``, Linux
``${XDG_DATA_HOME:-~/.local/share}/polder``). The directory name never follows branding.

``paths.modelsDir`` in ``polder.yaml`` (an absolute path) relocates the models in either mode;
:func:`polder_sdk.platform_config.configured_models_dir` reads it and passes it here.

Relative state paths in a config file (``data/filesystem.db``, ``logs/filesystem.log``,
``models/x.gguf``) are relocated with :func:`relocate`: in checkout mode they resolve against
the folder they always did; in data-directory mode a leading ``data``, ``logs`` or ``models``
segment names the checkout folder that the target directory replaces, and the rest of the path
lands under it.

Standard library only: ``tools/setup.py`` loads this file by path before the workspace
environment exists. The API gateway mirrors these rules in ``apps/api/src/config/data-dir.ts``.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath

ENV_DATA_DIR = "POLDER_DATA_DIR"
ENV_HF_HOME = "HF_HOME"

#: Folder name on macOS and Windows; Linux uses the lower-case form, as XDG apps do.
APP_DIR_NAME = "Polder"
APP_DIR_NAME_LINUX = "polder"

CONFIG_DIR_NAME = "config"
MODELS_DIR_NAME = "models"
HF_DIR_NAME = "huggingface"
INDEX_DIR_NAME = "index"
DB_DIR_NAME = "db"
LOGS_DIR_NAME = "logs"
BRANDING_DIR_NAME = "branding"
PLATFORM_CONFIG_NAME = "polder.yaml"
AGENT_CONFIG_NAME = "config.yaml"


class DataDirError(ValueError):
    """``POLDER_DATA_DIR`` is set but cannot be used."""


def _environ(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


# ---------------------------------------------------------------------------
# The OS default (for the launcher)
# ---------------------------------------------------------------------------


def default_data_dir_for(platform: str, env: Mapping[str, str], home: str | PurePath) -> PurePath:
    """The conventional per-user data directory of ``platform``, as a pure path.

    Pure, so a test (or a packaging script) can compute the Windows path on macOS:
    ``platform`` is a ``sys.platform`` value, ``env`` the environment to read, ``home`` the
    user's home directory.
    """
    if platform == "win32":
        win_home = PureWindowsPath(home)
        local = env.get("LOCALAPPDATA", "").strip()
        win_base = PureWindowsPath(local) if local else win_home / "AppData" / "Local"
        return win_base / APP_DIR_NAME
    posix_home = PurePosixPath(home)
    if platform == "darwin":
        return posix_home / "Library" / "Application Support" / APP_DIR_NAME
    xdg = env.get("XDG_DATA_HOME", "").strip()
    # The XDG spec says a relative value is invalid and must be ignored.
    base = PurePosixPath(xdg) if xdg.startswith("/") else posix_home / ".local" / "share"
    return base / APP_DIR_NAME_LINUX


def default_data_dir(*, env: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    """The per-user data directory this machine's OS convention names.

    Nothing reads it implicitly: the launcher calls it and sets ``POLDER_DATA_DIR``, so a
    checkout without the variable never moves its state.
    """
    return Path(default_data_dir_for(sys.platform, _environ(env), home or Path.home()))


# ---------------------------------------------------------------------------
# The active data directory
# ---------------------------------------------------------------------------


def data_dir(env: Mapping[str, str] | None = None) -> Path | None:
    """``POLDER_DATA_DIR`` as an absolute path, or None in checkout mode.

    Raises:
        DataDirError: the variable is set to a relative path. Every process would resolve it
            against its own working directory and they would disagree on where state lives.
    """
    raw = _environ(env).get(ENV_DATA_DIR, "").strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise DataDirError(f"{ENV_DATA_DIR} must be an absolute path, not {raw!r}")
    return path


def _under(name: str, env: Mapping[str, str] | None, *parts: str) -> Path | None:
    base = data_dir(env)
    return None if base is None else base.joinpath(name, *parts)


def config_dir(env: Mapping[str, str] | None = None) -> Path | None:
    """``<data>/config``, or None in checkout mode."""
    return _under(CONFIG_DIR_NAME, env)


def platform_config_file(env: Mapping[str, str] | None = None) -> Path | None:
    """``<data>/config/polder.yaml`` (whether or not it exists), or None in checkout mode."""
    return _under(CONFIG_DIR_NAME, env, PLATFORM_CONFIG_NAME)


def agent_config_file(agent: str, env: Mapping[str, str] | None = None) -> Path | None:
    """``<data>/config/agents/<agent>/config.yaml``, or None in checkout mode."""
    return _under(CONFIG_DIR_NAME, env, "agents", agent, AGENT_CONFIG_NAME)


def config_file_for(
    repo_relative: str | PurePath, env: Mapping[str, str] | None = None
) -> Path | None:
    """The data-directory counterpart of a repository-relative config file, or None.

    ``agents/filesystem/config.yaml`` becomes ``<data>/config/agents/filesystem/config.yaml``:
    the config tree mirrors the repository layout.
    """
    base = config_dir(env)
    return None if base is None else base / Path(repo_relative)


def agent_index_dir(agent: str, env: Mapping[str, str] | None = None) -> Path | None:
    """``<data>/index/<agent>``: the agent's database, index shards, media, exports."""
    return _under(INDEX_DIR_NAME, env, agent)


def db_dir(env: Mapping[str, str] | None = None) -> Path | None:
    """``<data>/db``: the API gateway's database."""
    return _under(DB_DIR_NAME, env)


def logs_dir(component: str | None = None, env: Mapping[str, str] | None = None) -> Path | None:
    """``<data>/logs``, or ``<data>/logs/<component>`` when a component is named."""
    return _under(LOGS_DIR_NAME, env, *([component] if component else []))


def branding_dir(env: Mapping[str, str] | None = None) -> Path | None:
    """``<data>/branding``: reserved for branding assets; nothing writes it yet."""
    return _under(BRANDING_DIR_NAME, env)


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


def relocated_models_dir(
    override: str | Path | None = None, env: Mapping[str, str] | None = None
) -> Path | None:
    """Where models live when they do not live in the checkout's ``models/``.

    ``override`` (``paths.modelsDir``, absolute) wins, then ``<data>/models``. None means
    checkout mode without an override: the models stay in ``<repo>/models``.

    Raises:
        DataDirError: ``override`` is a relative path.
    """
    text = str(override or "").strip()
    if text:
        path = Path(text).expanduser()
        if not path.is_absolute():
            raise DataDirError(f"paths.modelsDir must be an absolute path, not {text!r}")
        return path
    return _under(MODELS_DIR_NAME, env)


def models_dir(
    root: Path, override: str | Path | None = None, env: Mapping[str, str] | None = None
) -> Path:
    """The models directory: :func:`relocated_models_dir`, else ``<root>/models``."""
    return relocated_models_dir(override, env) or root / MODELS_DIR_NAME


def hf_home(
    override: str | Path | None = None, env: Mapping[str, str] | None = None
) -> Path | None:
    """``<models>/huggingface`` when the models are relocated, else None (the user cache)."""
    models = relocated_models_dir(override, env)
    return None if models is None else models / HF_DIR_NAME


# ---------------------------------------------------------------------------
# Relative paths from config files
# ---------------------------------------------------------------------------


def relocate(value: str, *, checkout_base: Path, target: Path | None, folder: str) -> str:
    """Resolve a relative state path from a config file.

    Args:
        value: the configured path. Empty, ``:memory:`` and absolute values are returned
            unchanged.
        checkout_base: what the path resolves against in checkout mode (the config file's
            folder, or the repository root).
        target: the directory that replaces the checkout folder, or None to resolve against
            ``checkout_base`` exactly as before.
        folder: the checkout folder ``target`` stands for (``data``, ``logs``, ``models``).
            A leading segment of that name is dropped, so ``data/filesystem.db`` lands at
            ``<target>/filesystem.db`` and ``data`` at ``<target>`` itself.

    Returns:
        The resolved path as a string, the form the config dataclasses hold.
    """
    if not value or value == ":memory:":
        return value
    path = Path(value)
    if path.is_absolute():
        return value
    if target is None:
        return str(checkout_base / path)
    parts = [part for part in path.parts if part != "."]
    if parts and parts[0] == folder:
        parts = parts[1:]
    return str(target.joinpath(*parts))


def model_path(value: str, *, root: Path, models: Path | None) -> Path:
    """A model file named in ``tools/models.yaml`` or ``tools/run-all.yaml``.

    Relative to the repository ``root`` while the models stay in the checkout (``models`` is
    None); otherwise a leading ``models/`` maps onto the relocated directory ``models`` (from
    :func:`relocated_models_dir`). Download, verification, cleanup and run-all all resolve model
    files through here, so they can never disagree about which file is which.
    """
    return Path(relocate(value, checkout_base=root, target=models, folder=MODELS_DIR_NAME))
