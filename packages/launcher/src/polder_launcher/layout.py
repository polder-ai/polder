"""Where the Polder installation is, and where the supervisor keeps its run file and logs.

The ``polder`` command drives ``tools/run-all.py`` of one installation. It finds that
installation in this order: ``POLDER_ROOT``; the installation this package lives in (the folders
above this module, as in a checkout's editable install); only when there is none, the working
directory or one of its parents. The installation is the first folder that holds
``tools/run-all.py``. So ``polder`` run inside another folder never runs that folder's code by
accident, and the commands that start something say which installation they use.

``POLDER_DATA_DIR`` decides where the run file and the logs are, as for every other component
(ADR 0007). run-all also reads the variable from the checkout's ``.env``, so the launcher does the
same, with a parser of its own (nothing from the installation is executed for it); the shell's
value always wins. Without it, the files stay in the checkout's ``data/`` folder, next to
``state.json``.

A packaged installation (a bundle: ``bundle.json`` at its root, see ``polder_sdk.bundle``) is
read-only and replaced on update, so there the launcher sets ``POLDER_DATA_DIR`` itself when
neither the shell nor ``.env`` does: the per-user data directory of the operating system
(``polder_sdk.paths.default_data_dir``), passed on to run-all and every service. A checkout
never gets that default (ADR 0007).
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any

from polder_sdk import paths
from polder_sdk.bundle import Detection, detect_bundle
from polder_sdk.profile import state_file
from polder_sdk.runfile import run_file

ENV_ROOT = "POLDER_ROOT"
RUN_ALL = Path("tools") / "run-all.py"
ENV_FILE = ".env"
#: The supervisor's daily logs (run-all's own `logging.file_prefix` default).
LOG_COMPONENT = "run-all"
LOG_PATTERN = "run-all-*.log"
#: What the detached supervisor prints before its daily log is open (start-up errors).
CONSOLE_LOG_NAME = "run-all.console.log"
#: How a checkout runs the `polder` command, as the messages name it.
CHECKOUT_COMMAND = "uv run polder"
#: How a bundle runs it: its double-click entries (deploy/bundle/) take the command as argument.
#: ``BUNDLE_COMMAND_WINDOWS`` is the file; messages name it as ``BUNDLE_ENTRY_WINDOWS``, with
#: the ``.\`` PowerShell needs to run a script in the current folder (cmd.exe accepts it too).
BUNDLE_COMMAND_WINDOWS = "Polder.cmd"
BUNDLE_ENTRY_WINDOWS = ".\\" + BUNDLE_COMMAND_WINDOWS
BUNDLE_COMMAND_POSIX = "./Polder.command"
#: In a bundle, the interpreter ignores PYTHON* variables (-E: PYTHONPATH, PYTHONHOME) and the
#: user's site-packages (-s), so another installation cannot shadow the bundle's packages. Not
#: -I: its -P would drop tools/ from sys.path, and run-all imports its siblings from there.
BUNDLE_PYTHON_FLAGS = ("-E", "-s")


class LauncherError(RuntimeError):
    """The installation cannot be found or used; the message says what to do.

    ``code`` names the reason for a page in another language (the setup wizard's
    ``setup.job.errors.<code>``), ``params`` the values it names; the message stays the English
    text, the fallback. Only the errors the wizard can show have a code; without one,
    ``code`` is None.
    """

    def __init__(self, message: str, code: str | None = None, **params: Any) -> None:
        super().__init__(message)
        self.code = code
        self.params: dict[str, Any] = params


def _candidates(env: Mapping[str, str], cwd: Path, module_file: Path) -> Iterable[Path]:
    override = env.get(ENV_ROOT, "").strip()
    if override:
        yield Path(override).expanduser()
        return
    here = module_file.resolve().parent
    yield from (here, *here.parents)
    origin = cwd.resolve()
    yield from (origin, *origin.parents)


def find_root(
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    module_file: Path | None = None,
) -> Path:
    """The installation's root folder (the one that holds ``tools/run-all.py``).

    Raises:
        LauncherError: no candidate holds run-all.
    """
    environ = os.environ if env is None else env
    for candidate in _candidates(environ, cwd or Path.cwd(), module_file or Path(__file__)):
        if (candidate / RUN_ALL).is_file():
            return candidate
    if environ.get(ENV_ROOT, "").strip():
        raise LauncherError(f"{ENV_ROOT} names {environ[ENV_ROOT]}, which has no {RUN_ALL}")
    raise LauncherError(
        "cannot find the Polder installation: run `polder` inside the Polder folder, or set "
        f"{ENV_ROOT} to it"
    )


def env_file_value(path: Path, key: str) -> str:
    """The first value of ``key`` in a KEY=VALUE ``.env`` file, as run-all reads it ("" if none).

    The rules of ``tools/bootstrap_helpers.parse_env_file``: comments and blank lines are
    skipped, an ``export `` or ``$env:`` prefix is dropped, one layer of matching quotes is
    stripped, and the first occurrence wins. Parsed here, so nothing in the file's installation
    is executed.
    """
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return ""
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        for prefix in ("export ", "$env:"):
            if line.startswith(prefix):
                line = line[len(prefix) :].lstrip()
        name, sep, value = line.partition("=")
        if not sep or name.strip() != key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        return value
    return ""


@dataclass(frozen=True)
class Installation:
    """One Polder installation and the environment the launcher runs it with."""

    root: Path
    env: dict[str, str] = field(repr=False)

    @property
    def run_all(self) -> Path:
        return self.root / RUN_ALL

    @property
    def run_file(self) -> Path:
        return run_file(self.env, self.root)

    @property
    def state_file(self) -> Path:
        return state_file(self.env, self.root)

    @property
    def data_dir(self) -> Path | None:
        return paths.data_dir(self.env)

    @property
    def log_dir(self) -> Path:
        """``<data>/logs/run-all``, or ``<checkout>/data/logs/run-all`` without a data dir."""
        in_data = paths.logs_dir(LOG_COMPONENT, self.env)
        return in_data if in_data is not None else self.run_file.parent / "logs" / LOG_COMPONENT

    @property
    def bundle(self) -> Detection:
        """Whether this is a packaged installation (``bundle.json``), and why not when unusable."""
        return detect_bundle(self.root)

    @property
    def python(self) -> str:
        """The interpreter that runs run-all: this one, the workspace's."""
        return sys.executable

    @property
    def python_cmd(self) -> list[str]:
        """The interpreter and its flags, for run-all and the other tools the launcher runs.

        In a bundle with :data:`BUNDLE_PYTHON_FLAGS`; in a checkout the interpreter alone.
        """
        flags = BUNDLE_PYTHON_FLAGS if self.bundle.is_bundle else ()
        return [self.python, *flags]

    def polder_command(self, command: str, *, windows: bool | None = None) -> str:
        """How a user runs ``polder <command>`` here, for messages.

        ``uv run polder <command>`` in a checkout; in a bundle its entry script,
        ``.\\Polder.cmd <command>`` on Windows and ``./Polder.command <command>`` elsewhere.
        """
        if not self.bundle.is_bundle:
            return f"{CHECKOUT_COMMAND} {command}"
        is_windows = os.name == "nt" if windows is None else windows
        entry = BUNDLE_ENTRY_WINDOWS if is_windows else BUNDLE_COMMAND_POSIX
        return f"{entry} {command}"


#: A release name as ``bundle.json`` writes it: SemVer (``0.1.0-rc.1``) or PEP 440 (``0.1.0b4``),
#: with an optional ``+build`` suffix that does not count.
_RELEASE = re.compile(
    r"v?(\d+)\.(\d+)\.(\d+)(?:[-.]?(a|alpha|b|beta|rc|c)[-.]?(\d+))?(?:\+[0-9A-Za-z.-]+)?",
    re.IGNORECASE,
)
_STAGES = {"a": 0, "alpha": 0, "b": 1, "beta": 1, "rc": 2, "c": 2}
_FINAL = 3


def release_key(release: str) -> tuple[int, int, int, int, int] | None:
    """A sortable key for a release name (``0.1.0b4`` < ``0.1.0-rc.1`` < ``0.1.0``), or None
    when it is neither SemVer nor PEP 440 in the plain forms above (then it is never "older")."""
    found = _RELEASE.fullmatch(release.strip())
    if found is None:
        return None
    major, minor, patch, stage, number = found.groups()
    rank = _FINAL if stage is None else _STAGES[stage.lower()]
    return int(major), int(minor), int(patch), rank, int(number or 0)


def is_local_drive(path: str) -> bool:
    """Whether a Windows path text is on a lettered drive, or has no drive part at all.

    A UNC path (``\\\\host\\share``), ``\\\\?\\UNC\\`` and ``\\\\.\\`` are not: probing them
    may reach the network, so the launcher never looks at them. Pure string work.
    """
    drive = PureWindowsPath(path).drive
    return drive == "" or re.fullmatch(r"[A-Za-z]:", drive) is not None


def may_take_over(installation: Installation, other: Path) -> bool:
    """Whether this bundle may re-point the user's shortcut or autostart from ``other`` (#283).

    Only when ``other`` is gone, or is a Polder bundle of an OLDER release than this one. A
    newer or equal release, a release that cannot be compared, a folder that is not a bundle,
    and one that cannot be looked at are left alone, so two live installs never take the
    shortcut back and forth.
    """
    if not is_local_drive(str(other)):
        return False
    try:
        if not other.exists():
            return True
    except (OSError, ValueError):
        return False
    mine = installation.bundle.bundle
    theirs = detect_bundle(other, platform=mine.os if mine else None).bundle
    if mine is None or theirs is None:
        return False
    older, newer = release_key(theirs.release), release_key(mine.release)
    return older is not None and newer is not None and older < newer


def load_installation(
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    module_file: Path | None = None,
) -> Installation:
    """Find the installation and complete the environment from its ``.env``.

    Only ``POLDER_DATA_DIR`` is taken from ``.env`` (when the shell has none): it decides where
    the run file is. run-all loads the rest of the file itself. When neither sets it and the
    installation is a usable bundle, it is the per-user data directory.

    Raises:
        LauncherError: no installation, ``POLDER_DATA_DIR`` is not an absolute path, or a
            bundle's default data directory cannot be found (no home directory).
    """
    environ = dict(os.environ if env is None else env)
    root = find_root(environ, cwd, module_file)
    if not environ.get(paths.ENV_DATA_DIR, "").strip():
        value = env_file_value(root / ENV_FILE, paths.ENV_DATA_DIR).strip()
        if value:
            environ[paths.ENV_DATA_DIR] = value
    if not environ.get(paths.ENV_DATA_DIR, "").strip() and detect_bundle(root).is_bundle:
        try:
            default = paths.default_data_dir(env=environ)
        except RuntimeError as exc:  # Path.home() without a home directory
            raise LauncherError(
                f"cannot find your data directory ({exc}); set {paths.ENV_DATA_DIR}"
            ) from exc
        environ[paths.ENV_DATA_DIR] = str(default)
    try:
        paths.data_dir(environ)
    except paths.DataDirError as exc:
        raise LauncherError(str(exc)) from exc
    return Installation(root=root, env=environ)
