#!/usr/bin/env python3
"""Shared, dependency-free helpers for the operator tooling.

This module is imported by `run-all.py`, `setup.py` and `setup-ollama.py` so the
cross-platform plumbing (workspace interpreter, uv/pnpm/npm resolution,
subprocess streaming, .env parsing) lives in exactly one place. Keeping it
stdlib-only means importing it can never fail because of a missing third-party
package, a property the supervisor relies on.

The tools run as `python tools/<name>.py`, so `tools/` is always on
`sys.path[0]` and `from bootstrap_helpers import ...` resolves without any path
juggling.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

# tools/bootstrap_helpers.py → repo root is two levels up.
REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = REPO_ROOT / "tools"
IS_WINDOWS = os.name == "nt"

# A pinned pnpm version ends up in a command users paste, so only a semver shape passes.
_SEMVER = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?")

# `.node-version` holds the LTS major (`26`), optionally with a `v` prefix or minor and patch.
_NODE_VERSION = re.compile(r"v?([0-9]+)(?:\.[0-9]+){0,2}")

# Overrides `uv` on PATH, for example a uv binary outside PATH under a scheduled task.
ENV_UV_BIN = "POLDER_UV_BIN"


# ---------------------------------------------------------------------------
# .env parsing (run-all.py merges it; setup-ollama.py only reads one key)
# ---------------------------------------------------------------------------


def parse_env_file(path: Path) -> tuple[dict[str, str], list[str]]:
    """Parse a KEY=VALUE .env file without touching os.environ.

    Blank lines and `#` comments are ignored, an optional `export ` (bash) or
    `$env:` (PowerShell) prefix is dropped, and one layer of matching quotes
    around the value is stripped. A repeated key keeps its first value, as
    when run-all.py merged line by line. Returns the pairs and the malformed
    lines (no `=`), so a caller can warn without ever logging a value.
    """
    pairs: dict[str, str] = {}
    malformed: list[str] = []
    if not path.is_file():
        return pairs, malformed
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        elif line.startswith("$env:"):
            line = line[len("$env:") :].lstrip()
        if "=" not in line:
            malformed.append(line)
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in pairs:
            pairs[key] = value
    return pairs, malformed


# ---------------------------------------------------------------------------
# Workspace interpreter and uv
# ---------------------------------------------------------------------------


def venv_python(workdir: Path, venv_name: str = ".venv") -> Path:
    """Resolve a venv's Python interpreter cross-platform.

    Windows uses `<venv>/Scripts/python.exe`; POSIX uses `<venv>/bin/python`.
    `uv sync --all-packages` creates the workspace venv as `<repo>/.venv`.
    """
    if IS_WINDOWS:
        return workdir / venv_name / "Scripts" / "python.exe"
    return workdir / venv_name / "bin" / "python"


def resolve_uv() -> list[str] | None:
    """Resolve a runnable uv command prefix, or None when uv is absent.

    Order (first hit wins): `$POLDER_UV_BIN`, `uv` on PATH, then the standalone
    installer's default location (`~/.local/bin/uv[.exe]`), which a scheduled
    task or a login-less service often has no PATH entry for. A set but
    non-existent `$POLDER_UV_BIN` returns None instead of silently falling back,
    so a typo in it surfaces instead of another binary starting.
    """
    configured = os.environ.get(ENV_UV_BIN, "").strip()
    if configured:
        path = Path(configured).expanduser()
        return [str(path)] if path.is_file() else None
    found = shutil.which("uv")
    if found:
        return [found]
    fallback = Path.home() / ".local" / "bin" / ("uv.exe" if IS_WINDOWS else "uv")
    if fallback.is_file():
        return [str(fallback)]
    return None


# ---------------------------------------------------------------------------
# Node toolchain resolution (pnpm / npm)
# ---------------------------------------------------------------------------


def resolve_pnpm(allow_corepack: bool = True) -> list[str] | None:
    """Resolve a runnable pnpm command prefix, or None when pnpm is absent.

    Resolution cascade (first hit wins):
        1. `pnpm` on PATH (shutil.which honors PATHEXT, so it finds pnpm.cmd
           on Windows, the global `npm i -g pnpm` shim, and the fnm/nvm
           per-version shim once Node is activated in the shell).
        2. A corepack install directory (%LOCALAPPDATA%\\corepack\\bin\\pnpm.cmd)
           on Windows: the usual workaround when `corepack enable` cannot write
           next to node.exe (EPERM). It does not add itself to PATH.
        3. The corepack shim runner: `corepack pnpm ...` (honors the
           `packageManager` pin in the root package.json). Skipped when
           `allow_corepack=False`, used by setup.py so an operator who asked
           for a global `npm i -g pnpm` actually gets one instead of corepack.

    The returned list is the executable prefix only; append the pnpm args at the
    call site. The first element may end in `.cmd` (or `.CMD`), which callers
    must run with shell handling (see `needs_shell`).
    """
    for name in ("pnpm", "pnpm.cmd"):
        found = shutil.which(name)
        if found:
            return [found]

    if IS_WINDOWS:
        local_appdata = os.environ.get("LOCALAPPDATA")
        if local_appdata:
            shim = Path(local_appdata) / "corepack" / "bin" / "pnpm.cmd"
            if shim.is_file():
                return [str(shim)]

    if allow_corepack:
        corepack = shutil.which("corepack") or shutil.which("corepack.cmd")
        if corepack:
            return [corepack, "pnpm"]

    return None


def pinned_pnpm(root: Path = REPO_ROOT) -> str:
    """Return `pnpm@<version>` from the `packageManager` pin in `<root>/package.json`.

    Falls back to plain `pnpm` when the file is missing or malformed, is not a JSON
    object, pins another package manager, or pins a version that is not semver-shaped.
    A `+sha512...` integrity suffix is dropped.
    """
    try:
        data = json.loads((root / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "pnpm"
    if not isinstance(data, dict):
        return "pnpm"
    pin = data.get("packageManager")
    # Keep in sync with `_pinned_pnpm` in packages/launcher/src/polder_launcher/doctor.py.
    if isinstance(pin, str) and pin.startswith("pnpm@"):
        version = pin[len("pnpm@") :].split("+", 1)[0]
        if _SEMVER.fullmatch(version):
            return f"pnpm@{version}"
    return "pnpm"


def node_lts_major(root: Path = REPO_ROOT) -> str | None:
    """Return the Node.js major from `<root>/.node-version` (`26`, `v26`, `26.1.0`), or None.

    None when the file is missing or unreadable, or holds anything else (an alias such as
    `lts/*`, an empty file). The value ends up in a command users read, so only a numeric
    shape passes.
    """
    try:
        text = (root / ".node-version").read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return None
    # Keep in sync with `_recommended_node` in packages/launcher/src/polder_launcher/doctor.py.
    match = _NODE_VERSION.fullmatch(text)
    return match.group(1) if match else None


def recommended_node(root: Path = REPO_ROOT) -> str:
    """Return `Node.js <major> LTS` from `.node-version`, or a generic phrase when unknown."""
    major = node_lts_major(root)
    return f"Node.js {major} LTS" if major else "a Node.js LTS release"


def pnpm_install_command(root: Path = REPO_ROOT) -> str:
    """Return the command that installs the pinned pnpm without Corepack."""
    return f"npm install -g {pinned_pnpm(root)}"


def resolve_npm() -> list[str] | None:
    """Resolve a runnable npm command prefix, or None when npm is absent."""
    for name in ("npm", "npm.cmd"):
        found = shutil.which(name)
        if found:
            return [found]
    return None


# ---------------------------------------------------------------------------
# Subprocess streaming
# ---------------------------------------------------------------------------


def needs_shell(cmd: list[str]) -> bool:
    """Windows can only launch .cmd/.bat shims through the shell (cmd.exe /c).

    Case-insensitive on purpose: `shutil.which` appends the PATHEXT extension as
    written there, so the pnpm shim on PATH comes back as `pnpm.CMD`.
    """
    return IS_WINDOWS and bool(cmd) and str(cmd[0]).lower().endswith((".cmd", ".bat"))


def stream_run(
    cmd: list[str],
    cwd: Path | str | None = None,
    env: dict[str, str] | None = None,
) -> int:
    """Run `cmd` with inherited stdio so the operator sees live progress.

    Returns the child's exit code. Handles the Windows `.cmd` shim case
    transparently (pnpm/npm/corepack are batch shims that need shell=True).
    """
    shell = needs_shell(cmd)
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        shell=shell,
    )
    return proc.returncode
