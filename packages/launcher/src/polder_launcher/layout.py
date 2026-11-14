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
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from polder_sdk import paths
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


class LauncherError(RuntimeError):
    """The installation cannot be found or used; the message says what to do."""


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
    def python(self) -> str:
        """The interpreter that runs run-all: this one, the workspace's."""
        return sys.executable


def load_installation(
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    module_file: Path | None = None,
) -> Installation:
    """Find the installation and complete the environment from its ``.env``.

    Only ``POLDER_DATA_DIR`` is taken from ``.env`` (when the shell has none): it decides where
    the run file is. run-all loads the rest of the file itself.

    Raises:
        LauncherError: no installation, or ``POLDER_DATA_DIR`` is not an absolute path.
    """
    environ = dict(os.environ if env is None else env)
    root = find_root(environ, cwd, module_file)
    if not environ.get(paths.ENV_DATA_DIR, "").strip():
        value = env_file_value(root / ENV_FILE, paths.ENV_DATA_DIR).strip()
        if value:
            environ[paths.ENV_DATA_DIR] = value
    try:
        paths.data_dir(environ)
    except paths.DataDirError as exc:
        raise LauncherError(str(exc)) from exc
    return Installation(root=root, env=environ)
