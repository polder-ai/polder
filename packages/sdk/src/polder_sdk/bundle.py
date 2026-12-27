"""Bundle mode: a Polder installation that ships its own runtimes (ADR 0006, beta.1).

A packaged installation carries ``bundle.json`` at its root, next to ``tools/run-all.py``. The
marker is what tells bundle mode from a git checkout: with it, run-all starts the Python
services with the bundled interpreter and the gateway with the bundled Node.js, and needs
neither uv nor pnpm; the launcher puts all writable state in the per-user data directory
(ADR 0007).

The marker (schema version 1)::

    {
      "version": 1,                         # schema version of this file (an integer)
      "release": "0.1.0b1",                 # optional: the Polder release, for reports
      "os": "win32",                        # sys.platform the bundle is built for
      "arch": "x86_64",                     # the CPU architecture, for reports
      "runtime": {
        "python": "runtime/python",         # required: python-build-standalone, packages inside
        "node": "runtime/node",             # optional: the official Node.js archive
        "llama_cpp": "runtime/llama.cpp",   # optional: the llama.cpp install of setup-llama.py
        "tesseract": "runtime/tesseract"    # optional: Tesseract and its tessdata folder (OCR)
      },
      "node_apps": {                        # optional; this is the default
        "@polder-ai/api": {"dir": "apps/api", "main": "dist/main.js"}
      }
    }

Every path is relative to the bundle root, written with ``/``, and stays inside the root (no
``..``, no drive, no leading ``/``), so the bundle can be moved or unpacked anywhere. The
executables follow the upstream archive layouts: ``python.exe`` and ``node.exe`` at the top of
their folder on Windows, ``bin/python3`` and ``bin/node`` elsewhere. Tesseract is Polder's own
build: the program (``tesseract.exe`` on Windows, ``tesseract`` elsewhere) and the ``tessdata``
folder with the language files lie at the top of its folder on every operating system.

Detection never raises. A missing marker means "not a bundle" (a checkout); a marker that
cannot be used (unreadable, not JSON, an unknown schema version, built for another operating
system, a path that leaves the root) also means "not a bundle", and :class:`Detection` says
why in ``problem``. The callers decide what that means: the launcher refuses to start and
``polder doctor`` reports it, so a damaged bundle never falls back to writing into its install
folder.

Services run as ``python -I -m polder_sdk.bundle run <console-script> [args...]``: the runner
looks the name up in the installed packages' ``console_scripts`` entry points and calls it, as
the script trampoline would. Trampolines are not used in a bundle, because they record the
absolute path of the interpreter they were installed with. With ``run --target
<module:function> <console-script>`` the runner calls the script only when exactly one
installed package provides it and its entry point is that target: run-all passes the target an
agent's manifest names (``entrypoints.server``), so the name cannot run other code.

Standard library only.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from importlib.metadata import EntryPoint, entry_points
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

MARKER_NAME = "bundle.json"
SCHEMA_VERSION = 1
#: A marker is a few hundred bytes; anything far larger is not one.
MARKER_MAX_BYTES = 64 * 1024
CONSOLE_SCRIPTS = "console_scripts"
#: This module, as `python -m` runs it (``__name__`` is ``__main__`` there).
RUNNER_MODULE = "polder_sdk.bundle"
#: The node apps a bundle runs when its marker names none: the built API gateway, the output
#: of `pnpm --filter @polder-ai/api deploy` plus `nest build`.
DEFAULT_NODE_APPS: Mapping[str, Mapping[str, str]] = {
    "@polder-ai/api": {"dir": "apps/api", "main": "dist/main.js"},
}


@dataclass(frozen=True)
class NodeApp:
    """A built Node.js app in the bundle: run as ``node <main>`` from ``dir``."""

    dir: Path
    main: Path


@dataclass(frozen=True)
class Bundle:
    """A valid ``bundle.json`` and the absolute paths it names."""

    root: Path
    version: int
    release: str
    os: str
    arch: str
    python_dir: Path
    node_dir: Path | None
    llama_cpp_dir: Path | None
    node_apps: Mapping[str, NodeApp] = field(default_factory=dict)
    tesseract_dir: Path | None = None

    @property
    def marker(self) -> Path:
        return self.root / MARKER_NAME

    @property
    def python(self) -> Path:
        """The bundled interpreter (whether or not the file exists)."""
        return python_executable(self.python_dir, self.os)

    @property
    def node(self) -> Path | None:
        """The bundled ``node`` (whether or not the file exists); None without a Node runtime."""
        return None if self.node_dir is None else node_executable(self.node_dir, self.os)

    @property
    def tesseract(self) -> Path | None:
        """The bundled ``tesseract`` (whether or not the file exists); None without one."""
        if self.tesseract_dir is None:
            return None
        return self.tesseract_dir / ("tesseract.exe" if self.os == "win32" else "tesseract")

    @property
    def tessdata_dir(self) -> Path | None:
        """The folder with the bundled ``*.traineddata`` files; None without Tesseract."""
        return None if self.tesseract_dir is None else self.tesseract_dir / "tessdata"

    def node_app(self, package: str) -> NodeApp | None:
        """The built app of a pnpm workspace package (``@polder-ai/api``), or None."""
        return self.node_apps.get(package)


@dataclass(frozen=True)
class Detection:
    """What :func:`detect_bundle` found: a bundle, a checkout, or an unusable marker."""

    bundle: Bundle | None
    #: Why the marker cannot be used; "" for a valid bundle and for a checkout (no marker).
    problem: str = ""

    @property
    def is_bundle(self) -> bool:
        return self.bundle is not None


def python_executable(python_dir: Path, platform: str) -> Path:
    """The interpreter in a python-build-standalone ``install_only`` folder."""
    if platform == "win32":
        return python_dir / "python.exe"
    return python_dir / "bin" / "python3"


def node_executable(node_dir: Path, platform: str) -> Path:
    """``node`` in an unpacked official Node.js archive."""
    if platform == "win32":
        return node_dir / "node.exe"
    return node_dir / "bin" / "node"


class _Invalid(ValueError):
    """One reason the marker cannot be used (internal: detection returns it as text)."""


def _relative(value: object, what: str) -> PurePosixPath:
    """A ``/``-separated path that stays inside the bundle root."""
    if not isinstance(value, str) or not value.strip():
        raise _Invalid(f"{what} must be a relative path, not {value!r}")
    if "\\" in value or PureWindowsPath(value).anchor or PurePosixPath(value).is_absolute():
        raise _Invalid(
            f"{what} must be a relative path inside the bundle, written with /: {value!r}"
        )
    path = PurePosixPath(value)
    if ".." in path.parts:
        raise _Invalid(f"{what} must stay inside the bundle: {value!r}")
    return path


def _text(raw: Mapping[str, Any], key: str, *, required: bool = True) -> str:
    value = raw.get(key)
    if value is None and not required:
        return ""
    if not isinstance(value, str) or not value.strip():
        raise _Invalid(f"`{key}` must be a non-empty string, not {value!r}")
    return value.strip()


def _node_apps(raw: object, root: Path) -> dict[str, NodeApp]:
    if raw is None:
        raw = DEFAULT_NODE_APPS
    if not isinstance(raw, Mapping):
        raise _Invalid("`node_apps` must be an object")
    apps: dict[str, NodeApp] = {}
    for package, entry in raw.items():
        if not isinstance(entry, Mapping):
            raise _Invalid(f"`node_apps.{package}` must be an object with `dir` and `main`")
        directory = root / _relative(entry.get("dir"), f"node_apps.{package}.dir")
        main = _relative(entry.get("main"), f"node_apps.{package}.main")
        apps[str(package)] = NodeApp(dir=directory, main=directory / main)
    return apps


def _parse(raw: object, root: Path, platform: str) -> Bundle:
    if not isinstance(raw, Mapping):
        raise _Invalid("it is not a JSON object")
    version = raw.get("version")
    if isinstance(version, bool) or not isinstance(version, int):
        raise _Invalid(f"`version` must be an integer, not {version!r}")
    if version != SCHEMA_VERSION:
        raise _Invalid(
            f"schema version {version} is not supported (this Polder reads {SCHEMA_VERSION})"
        )
    built_for = _text(raw, "os")
    if built_for != platform:
        raise _Invalid(f"it was built for {built_for}, and this computer runs {platform}")
    runtime = raw.get("runtime")
    if not isinstance(runtime, Mapping):
        raise _Invalid("`runtime` must be an object naming at least `python`")

    def optional(key: str) -> Path | None:
        value = runtime.get(key)
        return None if value is None else root / _relative(value, f"runtime.{key}")

    return Bundle(
        root=root,
        version=version,
        release=_text(raw, "release", required=False),
        os=built_for,
        arch=_text(raw, "arch"),
        python_dir=root / _relative(runtime.get("python"), "runtime.python"),
        node_dir=optional("node"),
        llama_cpp_dir=optional("llama_cpp"),
        tesseract_dir=optional("tesseract"),
        node_apps=_node_apps(raw.get("node_apps"), root),
    )


def detect_bundle(root: Path, *, platform: str | None = None) -> Detection:
    """Read ``<root>/bundle.json``. Never raises.

    Args:
        root: the installation root (the folder that holds ``tools/run-all.py``).
        platform: the ``sys.platform`` to check the marker against (default: this one), so a
            test can check another operating system's paths.

    Returns:
        ``Detection(bundle)`` for a usable marker, ``Detection(None)`` without a marker, and
        ``Detection(None, problem)`` for a marker that cannot be used.
    """
    marker = root / MARKER_NAME
    host = sys.platform if platform is None else platform
    try:
        if not marker.is_file():
            if marker.exists() or marker.is_symlink():
                return Detection(None, f"{marker} is not a regular file")
            return Detection(None)
        with marker.open("rb") as handle:
            data = handle.read(MARKER_MAX_BYTES + 1)
    except OSError as exc:
        return Detection(None, f"{marker} cannot be read ({exc.strerror or exc})")
    if len(data) > MARKER_MAX_BYTES:
        return Detection(None, f"{marker} is larger than {MARKER_MAX_BYTES} bytes")
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return Detection(None, f"{marker} is not valid UTF-8 JSON ({exc})")
    try:
        return Detection(_parse(raw, root, host))
    except _Invalid as exc:
        return Detection(None, f"{marker} cannot be used: {exc}")


def find_bundle(root: Path) -> Bundle | None:
    """The bundle at ``root``, or None (a checkout, or an unusable marker)."""
    return detect_bundle(root).bundle


def current_bundle(prefix: Path | None = None) -> Bundle | None:
    """The bundle whose Python runs this process, or None (a checkout, another Python).

    Found from the interpreter's own folder (``sys.prefix``), not from an environment variable or
    the working directory, so a program named by the marker is always one that was installed
    together with this Python. ``prefix`` replaces ``sys.prefix`` in tests. Never raises.
    """
    try:
        home = Path(sys.prefix if prefix is None else prefix).resolve()
        for root in home.parents:
            if (root / MARKER_NAME).is_file():
                bundle = find_bundle(root)
                same = bundle is not None and bundle.python_dir.resolve() == home
                return bundle if same else None
    except (OSError, RuntimeError):  # RuntimeError: a loop of symbolic links
        return None
    return None


# ---------------------------------------------------------------------------
# The entry-point runner
# ---------------------------------------------------------------------------


def console_script(name: str) -> EntryPoint | None:
    """The installed ``console_scripts`` entry point called ``name``, or None."""
    for found in entry_points(group=CONSOLE_SCRIPTS, name=name):
        return found
    return None


#: The runner option that names the entry point a console script must have.
TARGET_OPTION = "--target"


def runner_args(command: str, args: Sequence[str] = (), *, target: str | None = None) -> list[str]:
    """The arguments after the interpreter that run console script ``command``.

    ``-I`` (isolated mode) ignores ``PYTHON*`` variables such as ``PYTHONPATH`` and
    ``PYTHONHOME``, the user's site-packages, and the working directory, so neither another
    Python installation nor a stray ``.py`` file can shadow the bundle's packages. With
    ``target`` (``module:function``) the runner refuses a script whose entry point differs.
    """
    expected = [TARGET_OPTION, target] if target is not None else []
    return ["-I", "-m", RUNNER_MODULE, "run", *expected, command, *args]


def run_console_script(name: str, args: Sequence[str], *, target: str | None = None) -> object:
    """Call console script ``name`` with ``args`` as its command line; returns what it returns.

    With ``target``, exactly one installed package must provide ``name``, and its entry point
    must be ``target``.

    Raises:
        LookupError: no installed package provides ``name``, or (with ``target``) several do or
            its entry point is another one.
    """
    if target is None:
        found = console_script(name)
    else:
        provided = list(entry_points(group=CONSOLE_SCRIPTS, name=name))
        if len(provided) > 1:
            raise LookupError(f"{len(provided)} installed packages provide the command {name!r}")
        found = provided[0] if provided else None
        if found is not None and found.value.strip() != target:
            raise LookupError(f"the command {name!r} does not run {target}")
    if found is None:
        raise LookupError(f"no installed package provides the command {name!r}")
    function: Callable[[], object] = found.load()
    sys.argv = [name, *args]
    return function()


_USAGE = (
    "usage: python -m polder_sdk.bundle run [--target <module:function>] <console-script> [args...]"
)


def main(argv: Sequence[str] | None = None) -> object:
    """``python -m polder_sdk.bundle run [--target T] <console-script> [args...]``.

    Returns the result for SystemExit.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 2 or args[0] != "run":
        print(_USAGE, file=sys.stderr)
        return 2
    rest = args[1:]
    target: str | None = None
    if rest[0] == TARGET_OPTION:
        if len(rest) < 3 or not rest[1].strip():
            print(_USAGE, file=sys.stderr)
            return 2
        target, rest = rest[1].strip(), rest[2:]
    try:
        return run_console_script(rest[0], rest[1:], target=target)
    except LookupError as exc:
        print(f"polder_sdk.bundle: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
