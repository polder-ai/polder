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
      <data>/branding/                          the uploaded logo (written by the API gateway)

The launcher always sets the variable; :func:`default_data_dir` gives it the OS convention
(macOS ``~/Library/Application Support/Polder``, Windows ``%LOCALAPPDATA%\\Polder``, Linux
``${XDG_DATA_HOME:-~/.local/share}/polder``). The directory name never follows branding.

``paths.modelsDir`` in ``polder.yaml`` (an absolute path) relocates the models in either mode;
:func:`polder_sdk.platform_config.configured_models_dir` reads it and passes it here.

Relative state paths in a config file (``data/filesystem.db``, ``logs/filesystem.log``,
``models/x.gguf``) are relocated with :func:`relocate`: in checkout mode they resolve against
the folder they always did; in data-directory mode a leading ``data``, ``logs`` or ``models``
segment names the checkout folder that the target directory replaces, and the rest of the path
lands under it. A relative path that would leave that directory (``data/../../x``) is refused:
a location outside the data directory must be written as an absolute path.

``POLDER_DATA_DIR`` and ``paths.modelsDir`` must be absolute. On Windows that means a drive
letter with a root (``C:/Polder``) or a UNC share; ``C:x`` (drive-relative) and ``\\foo``
(rooted, without a drive) are refused, because each process would complete them differently.
Only ``~``, ``~/`` (and ``~\\`` on Windows) expand to the home directory, as in the gateway.

:func:`ensure_private_dir` creates the data directory and its folders owner-only (0o700 on
POSIX, a protected access list that grants only the current user on Windows);
:func:`private_dir_problems` names a folder others could write to, one Windows could not make
owner-only, or one whose access list lets in anyone else (on Windows). On Windows
:func:`ensure_data_dir` also repairs an existing data folder whose access list is exactly the
one Python's ``os.mkdir`` writes; it changes no other access list.

Standard library only: ``tools/setup.py`` loads this file by path before the workspace
environment exists. The API gateway mirrors these rules in ``apps/api/src/config/data-dir.ts``.
On Windows the access list is set and read through :mod:`polder_sdk.runfile`, imported only
when needed, and only if the SDK is importable.
"""

from __future__ import annotations

import os
import stat
import sys
from collections.abc import Callable, Mapping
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
#: The folders setup and run-all create in a data directory, owner-only.
TOP_LEVEL_DIRS = (CONFIG_DIR_NAME, MODELS_DIR_NAME, INDEX_DIR_NAME, DB_DIR_NAME, LOGS_DIR_NAME)
#: Written by tools/download-models.py into a models folder it downloads to; cleanup-models.py
#: deletes unattended (-y) only in a folder that carries it.
MODELS_MARKER_NAME = ".polder-models"
#: Next to ``state.json``: when the last index run started (see :func:`index_state_file`).
INDEX_STATE_FILE_NAME = "index-state.json"
PRIVATE_MODE = 0o700
#: How deep, and how many folders in all, :func:`ensure_data_dir` looks under ``<data>/config``
#: for folders to repair (``config/agents/<id>`` is two levels deep). Safety caps, not settings.
CONFIG_WALK_DEPTH = 4
CONFIG_WALK_LIMIT = 200


class DataDirError(ValueError):
    """``POLDER_DATA_DIR`` is set but cannot be used."""


def _environ(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _expand_home(raw: str, windows: bool) -> str:
    """Expand ``~``, ``~/`` and (on Windows) ``~\\``; never ``~user``, matching the gateway."""
    prefixes = ("~/", "~\\") if windows else ("~/",)
    if raw != "~" and not raw.startswith(prefixes):
        return raw
    try:
        home = Path.home()
    except RuntimeError as exc:
        raise DataDirError(f"cannot expand ~ in {raw!r}: {exc}") from exc
    return str(home) + raw[1:]


def absolute_dir_value(raw: str, what: str, *, windows: bool | None = None) -> PurePath:
    """Validate a configured absolute folder (``POLDER_DATA_DIR``, ``paths.modelsDir``).

    ``windows`` picks the path rules (default: this machine's); with an explicit value no ``~``
    is expanded, so a test can check the Windows rules anywhere. Returns a concrete
    :class:`~pathlib.Path` for this machine's rules.

    Raises:
        DataDirError: the value is relative, drive-relative (``C:x``), rooted without a drive
            (``\\foo`` on Windows), or ``~`` cannot be expanded.
    """
    host = windows is None
    is_windows = sys.platform == "win32" if windows is None else windows
    text = _expand_home(raw, is_windows) if host else raw
    flavor: type[PurePath] = PureWindowsPath if is_windows else PurePosixPath
    pure: PurePath = Path(text) if host else flavor(text)
    if pure.anchor and not pure.is_absolute():
        raise DataDirError(
            f"{what} must be an absolute path with a drive letter and a root (or a "
            f"\\\\server\\share path), not {raw!r}"
        )
    if not pure.is_absolute():
        raise DataDirError(f"{what} must be an absolute path, not {raw!r}")
    return pure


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
    return Path(absolute_dir_value(raw, ENV_DATA_DIR))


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
    """``<data>/branding``: the uploaded logo's PNG files, written by the API gateway."""
    return _under(BRANDING_DIR_NAME, env)


def index_state_file(env: Mapping[str, str] | None = None, root: Path | None = None) -> Path:
    """``index-state.json`` next to ``state.json`` (see :func:`polder_sdk.profile.state_file`).

    run-all writes it when an index run starts; the setup status and ``polder doctor`` read it.
    Imported here, not at the top: :mod:`polder_sdk.profile` imports this module, and this file
    must also load by file path before the SDK is importable (``tools/setup.py``), which never
    calls this function.

    Raises:
        DataDirError: ``POLDER_DATA_DIR`` is set to a relative path.
    """
    from polder_sdk.profile import state_file

    return state_file(env, root).parent / INDEX_STATE_FILE_NAME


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
        return Path(absolute_dir_value(text, "paths.modelsDir"))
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
    # Normalize first, so `data/../x` is `x` (inside) and `data/../../x` climbs out.
    parts = [part for part in Path(os.path.normpath(value)).parts if part != "."]
    if parts and parts[0] == folder:
        parts = parts[1:]
    base = os.path.normpath(target)
    result = os.path.normpath(os.path.join(base, *parts))
    if os.path.commonpath([base, result]) != base:
        raise DataDirError(
            f"{value!r} leaves {base}: use an absolute path for a location outside the data "
            "directory"
        )
    return result


def model_path(value: str, *, root: Path, models: Path | None) -> Path:
    """A model file named in ``tools/models.yaml`` or ``tools/run-all.yaml``.

    Relative to the repository ``root`` while the models stay in the checkout (``models`` is
    None); otherwise a leading ``models/`` maps onto the relocated directory ``models`` (from
    :func:`relocated_models_dir`). Download, verification, cleanup and run-all all resolve model
    files through here, so they can never disagree about which file is which.
    """
    return Path(relocate(value, checkout_base=root, target=models, folder=MODELS_DIR_NAME))


# ---------------------------------------------------------------------------
# Owner-only folders
# ---------------------------------------------------------------------------


#: Folders this process created but could not make owner-only on Windows, with the reason;
#: :func:`private_dir_problems` reports them, so the callers' existing warnings carry them.
_UNRESTRICTED: dict[str, str] = {}


def _dir_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(path))


def _restrict_to_owner(path: Path) -> str:
    """:func:`polder_sdk.runfile.restrict_to_owner` for a folder; ``""`` on success.

    Imported here, not at the top: runfile imports this module, and this file must also load
    by file path before the workspace environment exists (``tools/setup.py``). There the SDK
    is not importable, and the folder keeps the access list it inherited.
    """
    try:
        from polder_sdk.runfile import restrict_to_owner
    except ImportError as exc:
        return f"could not make {path} private to you (the Polder SDK is not importable: {exc})"
    return restrict_to_owner(path, folder=True)


def _folder_access_problems(path: Path) -> list[str]:
    """:func:`polder_sdk.runfile.folder_access_problems`; ``[]`` when the SDK is not importable.

    Imported here for the reasons :func:`_restrict_to_owner` gives. Without the SDK the access
    list is not read, as before this check existed.
    """
    try:
        from polder_sdk.runfile import folder_access_problems
    except ImportError:
        return []
    return folder_access_problems(path)


def _repair_python_default(path: Path) -> str:
    """:func:`polder_sdk.runfile.repair_python_default`; ``""`` when the SDK is not importable.

    Imported here for the reasons :func:`_restrict_to_owner` gives.
    """
    try:
        from polder_sdk.runfile import repair_python_default
    except ImportError:
        return ""
    return repair_python_default(path)


def ensure_private_dir(
    path: Path,
    *,
    windows: bool | None = None,
    restrict: Callable[[Path], str] | None = None,
) -> Path:
    """Create ``path`` (and missing parents) and make a folder it created owner-only.

    On POSIX a newly created folder gets mode 0o700 whatever the umask. On Windows it gets a
    protected access list that grants only the current user (``icacls``, through
    :func:`polder_sdk.runfile.restrict_to_owner`): the SYSTEM, Administrators, and OWNER RIGHTS
    entries Python's ``os.mkdir`` adds are removed too. A folder where that fails is reported by
    :func:`private_dir_problems`. An existing folder is left as it is on either system:
    :func:`private_dir_problems` reports it instead (with the command that repairs it), except
    that :func:`ensure_data_dir` repairs Python's own default access list.

    ``windows`` and ``restrict`` (returns ``""`` or why it failed) are for tests.
    """
    missing = [p for p in (path, *path.parents) if not p.exists()]
    path.mkdir(mode=PRIVATE_MODE, parents=True, exist_ok=True)
    if not (sys.platform == "win32" if windows is None else windows):
        for created in missing:
            os.chmod(created, PRIVATE_MODE)
        return path
    # Outermost first: each folder gets its own protected list, so the order only decides
    # which folder is private first.
    for created in reversed(missing):
        problem = (restrict or _restrict_to_owner)(created)
        if problem:
            _UNRESTRICTED[_dir_key(created)] = problem
        else:
            _UNRESTRICTED.pop(_dir_key(created), None)
    return path


def _config_folders(config: Path) -> list[Path]:
    """The folders under ``config``, level by level and by name; never a link or a junction.

    At most :data:`CONFIG_WALK_DEPTH` levels and :data:`CONFIG_WALK_LIMIT` folders. A folder
    that cannot be listed is skipped, and so is ``config`` itself when it is a link or junction.
    """
    if _is_link(config):
        return []
    found: list[Path] = []
    level = [config]
    for _depth in range(CONFIG_WALK_DEPTH):
        below: list[Path] = []
        for folder in level:
            try:
                with os.scandir(folder) as listing:
                    entries = sorted(listing, key=lambda entry: entry.name)
            except OSError:
                continue
            for entry in entries:
                if entry.is_symlink() or entry.is_junction():
                    continue
                if not entry.is_dir(follow_symlinks=False):
                    continue
                if len(found) >= CONFIG_WALK_LIMIT:
                    return found
                found.append(Path(entry.path))
                below.append(Path(entry.path))
        level = below
    return found


def ensure_data_dir(
    env: Mapping[str, str] | None = None,
    *,
    windows: bool | None = None,
    repair: Callable[[Path], str] | None = None,
    check: Callable[[Path], list[str]] | None = None,
) -> Path | None:
    """Create ``<data>`` and its top-level folders owner-only; None in checkout mode.

    On Windows a folder that already exists is repaired when its access list is exactly the
    one Python's ``os.mkdir(path, 0o700)`` writes (SYSTEM, Administrators, OWNER RIGHTS):
    setup creates these folders before the SDK is importable, so it cannot restrict them
    itself. A top-level folder that is a link or junction is never repaired (it is still
    reported). ``<data>`` is repaired first, and its folders only once it is private; the
    folders under ``config`` are looked at too (setup's ``config/agents/<id>``), without
    following links or junctions (see :func:`_config_folders`), and only once ``<data>/config``
    is private as well: a private parent chain means nobody else can swap a folder below for a
    junction while it is repaired. The repair
    (:func:`polder_sdk.runfile.repair_python_default`) leaves any other access list as it is,
    for :func:`private_dir_problems` to report; a repair that fails is reported there too.
    Without the SDK nothing is repaired.

    ``windows``, ``repair`` (returns ``""`` or why it failed), and ``check`` (the access-list
    problems of a folder) are for tests.
    """
    base = data_dir(env)
    if base is None:
        return None
    on_windows = sys.platform == "win32" if windows is None else windows
    existing: list[Path] = []
    for folder in (base, *(base / name for name in TOP_LEVEL_DIRS)):
        if folder.is_dir() and not _is_link(folder):
            existing.append(folder)
        ensure_private_dir(folder, windows=windows)
    if not on_windows:
        return base
    fix = repair or _repair_python_default
    access_problems = check or _folder_access_problems
    if base in existing:
        _record_repair(base, fix)
    # The folders below are repaired only inside a private <data> (no junction swapped in).
    if _is_link(base) or access_problems(base):
        return base
    for folder in existing:
        if folder != base:
            _record_repair(folder, fix)
    config = base / CONFIG_DIR_NAME
    if _is_link(config) or access_problems(config):
        return base
    for folder in _config_folders(config):
        _record_repair(folder, fix)
    return base


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _record_repair(folder: Path, repair: Callable[[Path], str]) -> None:
    problem = repair(folder)
    if problem:
        _UNRESTRICTED[_dir_key(folder)] = problem


def private_dir_problems(
    path: Path,
    *,
    windows: bool | None = None,
    read_acl: Callable[[Path], list[str]] | None = None,
) -> list[str]:
    """Why others could get at what is in ``path``; nothing for a folder that does not exist.

    POSIX checks the owner and the mode (not yours, or group/world-writable). On Windows the
    list holds why :func:`ensure_private_dir` could not make ``path`` owner-only when this
    process created it; else the access list is read
    (:func:`polder_sdk.runfile.folder_access_problems`): an allow entry for anyone but the
    current user is reported with the ``icacls`` command that repairs it, and so is an owner
    other than the user (or the Administrators group, for a folder an elevated start of the user
    made) and an owner or access list that cannot be read. For a link or
    junction, the folder it points to is checked. Nothing is changed. For warnings, never a
    refusal: a shared models disk may be set up that way on purpose.

    ``windows`` and ``read_acl`` (returns the problems of an access list) are for tests.
    """
    try:
        info = path.lstat()
    except OSError:
        return []
    if sys.platform == "win32" if windows is None else windows:
        problem = _UNRESTRICTED.get(_dir_key(path))
        if problem:
            return [problem]
        # A link or junction has an access list of its own (inherited from the folder it sits
        # in); what others can reach is the folder it points to.
        checked = path.resolve() if _is_link(path) else path
        return (read_acl or _folder_access_problems)(checked)
    if sys.platform == "win32":  # windows=False on Windows, in a test: there is no uid here
        return []
    problems: list[str] = []
    if info.st_uid != os.getuid():
        problems.append(f"{path} is not owned by you (uid {info.st_uid})")
    if stat.S_IMODE(info.st_mode) & (stat.S_IWGRP | stat.S_IWOTH):
        problems.append(f"{path} is writable by other users (mode {stat.S_IMODE(info.st_mode):o})")
    return problems
