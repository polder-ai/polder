#!/usr/bin/env python3
"""Bootstrap a Polder checkout on this machine.

Runs the setup steps in order; each one can be skipped, and re-running is cheap
because every step reuses what is already in place::

    python3 tools/setup.py --profile auto              # detect the hardware, pick a profile
    python3 tools/setup.py --profile cpu-16gb          # full bootstrap for a profile
    python3 tools/setup.py --extra model --extra ocr   # add optional Python extras
    python3 tools/setup.py --only python,node          # just the toolchains
    python3 tools/setup.py --dry-run --profile strix-halo-128gb

Phases:

    prereqs  check uv (0.9+), Node.js (22.22.3+, 24.15+, or the LTS in .node-version),
             and pnpm (or Corepack)
    python   ``uv sync --all-packages`` plus every ``--extra``
    profile  validate the system profile through polder-sdk and add the extras
             it recommends (``profile.setup.extras``) with a second ``uv sync``
    node     ``pnpm install`` (through ``corepack pnpm`` when pnpm is not on PATH)
    llama    ``tools/setup-llama.py``: download, verify, and unpack llama.cpp
    models   ``tools/download-models.py download --profile <id>``
    ollama   ``tools/setup-ollama.py`` (only with ``--with-ollama``; needs a
             running Ollama daemon, which is checked before anything downloads)

The llama, models, and ollama phases reach the network (github.com,
huggingface.co, the Ollama registry) to fetch pinned, checksum-verified files.
The services themselves never download anything at runtime.

Without ``--profile`` (or ``POLDER_PROFILE``) the models phase is skipped,
because it would otherwise fetch the weights of every profile.

``--profile auto`` detects the hardware after the python phase (it runs
``python -m polder_sdk.profile select`` in the workspace environment) and uses
the recommended profile. When a GPU build of llama.cpp is installed
(``setup-llama.py --active-server``), detection also asks its ``llama-server``;
a CPU-only build is not asked, and a build installed with ``--allow-unpinned`` is
flagged. A dry run still detects, but never runs that ``llama-server``: it leaves
out ``--with-llama`` and says what the real run would pass. Setup never switches
on its own: when ``state.json`` records a profile chosen on different hardware and
the recommendation differs, or no profile matches, it stops before the profile
phase and asks for an explicit ``--profile <id>``. When the hardware changed but
the recommendation is still the recorded profile, setup keeps it and prints a
notice.
A successful run records the profile and a hardware fingerprint in
``state.json`` (``<data>/state.json``, or ``data/state.json`` in a checkout).

With ``POLDER_DATA_DIR`` set (the launcher sets it), the filesystem agent's
``config.yaml`` is written to ``<data>/config/agents/filesystem/``, a copy of
``polder.example.yaml`` to ``<data>/config/polder.yaml`` (the file to edit), and the
models phase downloads into ``<data>/models`` (see docs/what-lives-where.md). Without
it, everything lands in the checkout, as it always has.

This script uses the standard library only, so it runs with any Python 3.12+
before the workspace environment exists. The data-directory rules come from
``polder_sdk/paths.py``, which is stdlib-only too and is loaded by file path.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from types import ModuleType
from typing import Literal

from bootstrap_helpers import pnpm_install_command, recommended_node, resolve_uv

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = REPO_ROOT / "tools"
# The SDK's data-directory resolver; standard library only, so it loads before the venv exists.
SDK_PATHS_FILE = REPO_ROOT / "packages" / "sdk" / "src" / "polder_sdk" / "paths.py"
ENV_PROFILE = "POLDER_PROFILE"
ENV_ROOT = "POLDER_ROOT"
ENV_PROFILES_DIR = "POLDER_PROFILES_DIR"
# `--profile auto`: detect the hardware and use the recommended profile (polder_sdk.profile).
AUTO_PROFILE = "auto"
# The backend name `setup-llama.py --active-server` reports for a build without a GPU backend.
CPU_BACKEND = "cpu"
OLLAMA_INSTALL_URL = "https://ollama.com"
# The `status` values `python -m polder_sdk.profile fit --json` reports.
FIT_STATUSES = ("fits", "does_not_fit", "skipped")
# Output of a subprocess is shown capped: a line of an error, a message of the check.
LINE_LIMIT = 200
FIT_MESSAGE_LIMIT = 600
FILESYSTEM_CONFIG = Path("agents") / "filesystem" / "config.yaml"
FILESYSTEM_CONFIG_EXAMPLE = Path("agents") / "filesystem" / "config.example.yaml"
PLATFORM_CONFIG = Path("polder.yaml")
PLATFORM_CONFIG_EXAMPLE = Path("polder.example.yaml")
ENV_PLATFORM_CONFIG = "POLDER_CONFIG"

PHASES = ("prereqs", "python", "profile", "node", "llama", "models", "ollama")
# The phases that need to know the profile; `--profile auto` is resolved before the first.
PROFILE_PHASES = ("profile", "llama", "models", "ollama")
UV_MIN = (0, 9)
# Mirrors `engines.node` in the root package.json (`^22.22.3 || >=24.15`): 23 is odd and
# unsupported, 24 needs 24.15, 25 and newer are accepted.
NODE_22_MIN = (22, 22, 3)
NODE_24_MIN = (24, 15)

# Run inside the workspace environment by the profile phase: validate the
# profile and print the extras it recommends, one per line after a marker.
# One line, so a dry run can show the exact command.
PROFILE_PROBE = (
    "import sys; "
    "from polder_sdk.profile import load_profile, summary_lines; "
    "profile = load_profile(sys.argv[1]); "
    "print(*summary_lines(profile), sep='\\n'); "
    "print('@@extras@@'); "
    "print(*((profile.runtime.get('setup') or {}).get('extras') or []), sep='\\n')"
)


Level = Literal["info", "warn", "error"]


def info(message: str) -> None:
    print(f"[setup] {message}", flush=True)


def warn(message: str) -> None:
    print(f"[setup] WARNING: {message}", file=sys.stderr, flush=True)


def err(message: str) -> None:
    print(f"[setup] ERROR: {message}", file=sys.stderr, flush=True)


def printable_line(text: str, *, limit: int = LINE_LIMIT) -> str:
    """``text`` from a subprocess on one line: control characters dropped, capped at ``limit``."""
    clean = "".join(ch if ch.isprintable() else " " for ch in text)
    clean = " ".join(clean.split())
    return clean if len(clean) <= limit else clean[: limit - 3].rstrip() + "..."


# ---------------------------------------------------------------------------
# Version checks (pure, unit-testable)
# ---------------------------------------------------------------------------


def parse_version(text: str) -> tuple[int, ...] | None:
    """First dotted version number in ``text`` (``v24.11.0`` -> (24, 11, 0))."""
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text)
    if not match:
        return None
    return tuple(int(part) for part in match.groups() if part is not None)


def node_problem(version: tuple[int, ...] | None) -> str | None:
    """Why this Node.js version is unsuitable, or None when it is fine."""
    if version is None:
        return "could not read the Node.js version"
    major = version[0]
    padded = (*version, 0, 0)[:3]
    if major == 22:
        supported = padded >= NODE_22_MIN
    elif major == 24:
        supported = padded[:2] >= NODE_24_MIN
    else:
        supported = major > 24
    if not supported:
        return (
            f"Node.js {'.'.join(map(str, version))} is too old or unsupported; "
            f"install {recommended_node(REPO_ROOT)} (22.22.3+ or 24.15+ also work)"
        )
    return None


def uv_problem(version: tuple[int, ...] | None) -> str | None:
    if version is None:
        return "could not read the uv version"
    if version[:2] < UV_MIN:
        return f"uv {'.'.join(map(str, version))} is too old; install 0.9 or newer"
    return None


# ---------------------------------------------------------------------------
# Process helpers
# ---------------------------------------------------------------------------


class Runner:
    """Runs (or, with ``dry_run``, prints) commands from the repository root."""

    def __init__(self, *, dry_run: bool) -> None:
        self.dry_run = dry_run

    def run(self, cmd: Sequence[str], *, env: dict[str, str] | None = None) -> int:
        info("$ " + shlex.join(cmd))
        if self.dry_run:
            return 0
        try:
            return subprocess.run(list(cmd), cwd=REPO_ROOT, env=env, check=False).returncode
        except OSError as exc:
            err(f"cannot run {cmd[0]}: {exc}")
            return 127

    def capture(self, cmd: Sequence[str], *, env: dict[str, str] | None = None) -> tuple[int, str]:
        try:
            done = subprocess.run(
                list(cmd),
                cwd=REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
                check=False,
                timeout=600,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return 127, str(exc)
        return done.returncode, (done.stdout or "") + (done.stderr or "")


def find_uv() -> str | None:
    """uv via the shared resolver: $POLDER_UV_BIN, PATH, then ~/.local/bin."""
    command = resolve_uv()
    return command[0] if command else None


def tool_version(executable: str) -> tuple[int, ...] | None:
    try:
        done = subprocess.run(
            [executable, "--version"], capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_version(done.stdout + done.stderr)


def _load_tool(filename: str, module_name: str) -> ModuleType:
    """Import a hyphenated tools/ script (its imports are stdlib at module level)."""
    spec = importlib.util.spec_from_file_location(module_name, TOOLS_DIR / filename)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load tools/{filename}")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(module_name, module)  # dataclasses resolve annotations through it
    spec.loader.exec_module(module)
    return module


def load_sdk_paths() -> ModuleType:
    """``polder_sdk.paths`` loaded by file path: the one resolver for the data directory."""
    name = "polder_sdk_paths_for_setup"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, SDK_PATHS_FILE)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {SDK_PATHS_FILE}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def filesystem_config_target(root: Path = REPO_ROOT, env: Mapping[str, str] | None = None) -> Path:
    """Where the filesystem agent's ``config.yaml`` belongs.

    ``<data>/config/agents/filesystem/config.yaml`` with ``POLDER_DATA_DIR`` set, else
    ``agents/filesystem/config.yaml`` in the checkout.
    """
    in_data_dir = load_sdk_paths().config_file_for(FILESYSTEM_CONFIG, env)
    return in_data_dir if in_data_dir is not None else root / FILESYSTEM_CONFIG


def prepare_data_dir(env: Mapping[str, str] | None = None) -> None:
    """Create the data directory and its folders owner-only; warn when others could write."""
    paths = load_sdk_paths()
    data = paths.ensure_data_dir(env)
    if data is None:
        return
    for problem in paths.private_dir_problems(data / paths.CONFIG_DIR_NAME):
        warn(problem)


def _shown(path: Path, root: Path) -> str:
    """A path for the console: repository-relative in a checkout, else absolute and quoted.

    Quoted for the shell the command is shown for: POSIX quoting (``shlex.quote``) on macOS
    and Linux, double quotes for PowerShell on Windows.
    """
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return f'"{path}"' if os.name == "nt" else shlex.quote(str(path))


def ollama_problem(host: str, *, binary: str | None, reachable: bool) -> str | None:
    """Why Ollama cannot serve the model pulls, as one line, or None when it can.

    A daemon that answers is enough: it may run from an app or a container, so the
    ``ollama`` binary is only asked about to say what is missing when nothing answers.
    """
    if reachable:
        return None
    if binary is None:
        return (
            f"Ollama is not installed and nothing answers at {host}: install it from "
            f"{OLLAMA_INSTALL_URL}, start it, and re-run (or leave out --with-ollama)"
        )
    return (
        f"Ollama is installed but not running (nothing answers at {host}): start it with "
        "`ollama serve` (or open the Ollama app) and re-run"
    )


def pnpm_command() -> list[str] | None:
    """``pnpm`` from PATH, else ``corepack pnpm`` (which honors packageManager)."""
    pnpm = shutil.which("pnpm")
    if pnpm:
        return [pnpm]
    corepack = shutil.which("corepack")
    if corepack:
        return [corepack, "pnpm"]
    return None


def profiles_dir() -> Path:
    override = os.environ.get(ENV_PROFILES_DIR, "").strip()
    return Path(override).expanduser() if override else REPO_ROOT / "profiles"


def available_profiles() -> list[str]:
    directory = profiles_dir()
    return sorted(p.stem for p in directory.glob("*.yaml")) if directory.is_dir() else []


# ---------------------------------------------------------------------------
# --profile auto (pure, unit-testable)
# ---------------------------------------------------------------------------


def parse_selection(output: str) -> dict[str, object] | None:
    """The JSON object ``python -m polder_sdk.profile select --json`` printed, or None.

    The output may hold log lines as well; the selection is the last line that is a JSON
    object.
    """
    for line in reversed(output.splitlines()):
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            value = json.loads(text)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def parse_active_server(output: str) -> tuple[str, bool] | None:
    """The GPU ``(llama-server, pinned)`` that ``setup-llama.py --active-server`` printed, or None.

    ``pinned`` is False only when the record says so (an ``--allow-unpinned`` install).
    None when nothing is installed (``{}``) or the build is CPU-only: a CPU build tells
    nothing the hardware inference does not, so it is never asked. Raises ``ValueError``
    when the output holds no JSON object, or a record without a ``server`` path and a
    ``backend`` name.
    """
    record = parse_selection(output)
    if record is None:
        raise ValueError("no JSON object in the output")
    if not record:
        return None
    server, backend = record.get("server"), record.get("backend")
    if not isinstance(server, str) or not server or not isinstance(backend, str) or not backend:
        raise ValueError("the record has no `server` path and `backend` name")
    if backend.strip().lower() == CPU_BACKEND:
        return None
    return server, record.get("pinned") is not False


def auto_profile_choice(
    selection: Mapping[str, object],
) -> tuple[str | None, list[tuple[Level, str]]]:
    """The profile ``--profile auto`` uses, and the lines to show; None means: ask.

    Returns the recorded or recommended profile, unless the hardware changed since a profile
    was recorded (and the recommendation differs) or nothing matches: then None, and the last
    line says which ``--profile`` to pass. Each line carries its level: the reason and the
    notices are information, the warnings are warnings, only that refusal is an error.
    """
    lines: list[tuple[Level, str]] = [("info", str(selection.get("reason") or ""))]
    notices = selection.get("notices")
    if isinstance(notices, list):
        lines += [("info", n) for n in notices if isinstance(n, str)]
    warnings = selection.get("warnings")
    if isinstance(warnings, list):
        lines += [("warn", w) for w in warnings if isinstance(w, str)]
    chosen = selection.get("profile_to_use")
    if isinstance(chosen, str) and chosen:
        return chosen, lines
    recommended = selection.get("profile_id")
    current = selection.get("current_profile_id")
    if selection.get("needs_confirmation") and isinstance(recommended, str) and recommended:
        keep = f", or --profile {current} to keep it" if current and current != recommended else ""
        lines.append(
            (
                "error",
                "--profile auto does not switch profiles on its own. Pass "
                f"--profile {recommended} to use the recommendation{keep}.",
            )
        )
    else:
        lines.append(
            (
                "error",
                "--profile auto found no profile for this computer. Pass --profile <id>; known: "
                f"{', '.join(available_profiles()) or '(none)'}.",
            )
        )
    return None, lines


# ---------------------------------------------------------------------------
# Phases
# ---------------------------------------------------------------------------


class Setup:
    """The bootstrap state shared by the phases."""

    def __init__(self, args: argparse.Namespace, profile_id: str, phases: Sequence[str]) -> None:
        self.args = args
        self.profile_id = profile_id
        self.phases = tuple(phases)
        self.extras: list[str] = list(dict.fromkeys(args.extra))
        self.runner = Runner(dry_run=args.dry_run)
        self.uv = find_uv()
        #: What ``setup-llama.py --active-server`` said, asked once per run (see below).
        self._active_build: tuple[str, bool] | None = None
        self._asked_build = False

    def uv_python(self, script: str, *script_args: str) -> list[str]:
        assert self.uv is not None
        return [self.uv, "run", "--no-sync", "python", str(TOOLS_DIR / script), *script_args]

    def profile_cli(self, *cli_args: str) -> list[str]:
        """``python -m polder_sdk.profile <args>`` in the workspace environment."""
        assert self.uv is not None
        return [self.uv, "run", "--no-sync", "python", "-m", "polder_sdk.profile", *cli_args]

    def active_llama_build(self) -> tuple[str, bool] | None:
        """The installed GPU build as ``(llama-server, pinned)``; else None.

        Asks ``tools/setup-llama.py --active-server``, which only reads ``active.json``, so a
        dry run asks too. Nothing installed, or a CPU-only build, is None without a word; a
        failed query is None with one warning, and selection carries on inferring the backend
        from the graphics hardware. The answer is kept for the rest of the run, so that
        warning (and the query) happens once however many steps ask.
        """
        if self._asked_build:
            return self._active_build
        self._asked_build = True
        rc, output = self.runner.capture(self.uv_python("setup-llama.py", "--active-server"))
        try:
            if rc != 0:
                raise ValueError(f"rc={rc}")
            self._active_build = parse_active_server(output)
        except ValueError as exc:
            lines = [line.strip() for line in output.splitlines() if line.strip()]
            detail = f": {lines[-1]}" if lines else ""
            warn(
                f"could not read the installed llama.cpp ({exc}{detail}); the backend is "
                "inferred from the graphics hardware instead"
            )
        return self._active_build

    def active_llama_server(self) -> str | None:
        """The installed GPU ``llama-server``, which detection can then ask; else None.

        A build installed with ``--allow-unpinned`` gets a warning, since detection would run an
        unverified binary. Only detection asks this way: the fit check never runs such a build.
        """
        found = self.active_llama_build()
        if found is None:
            return None
        server, pinned = found
        if not pinned:
            warn(
                "the llama.cpp build being asked is not pinned (installed with "
                "--allow-unpinned): its checksum was never verified"
            )
        return server

    def choose_auto_profile(self) -> bool:
        """Resolve ``--profile auto`` into ``self.profile_id``; False when the user must choose.

        Detection runs in the workspace environment, so it needs the python phase (or an
        earlier ``uv sync``). It reads only: even a dry run detects.
        """
        if self.uv is None:
            err("--profile auto needs uv to detect the hardware; pass --profile <id> instead")
            return False
        cmd = self.profile_cli("select", "--json")
        server = self.active_llama_server()
        if server is not None:
            if self.args.dry_run:
                # A dry run must not run a third-party binary: `--with-llama` makes select
                # execute `llama-server --list-devices`, so only say what the real run does.
                info(f"a real run would pass --with-llama {shlex.quote(server)} to detection")
            else:
                cmd += ["--with-llama", server]
        info("detecting the hardware: " + shlex.join(cmd))
        rc, output = self.runner.capture(cmd)
        selection = parse_selection(output)
        if selection is None:
            err(
                f"hardware detection failed (rc={rc}); run without --skip-python first, or "
                f"pass --profile <id>:\n{output.strip()}"
            )
            return False
        chosen, lines = auto_profile_choice(selection)
        emit = {"info": info, "warn": warn, "error": err}
        for level, line in lines:
            emit[level](line)
        if chosen is None:
            return False
        self.profile_id = chosen
        os.environ[ENV_PROFILE] = chosen
        info(f"profile: {chosen} (--profile auto)")
        return True

    def record_profile(self, *, chosen: str) -> None:
        """Record the profile and this computer's hardware fingerprint in state.json.

        Never fails the run: without a record, ``--profile auto`` simply asks again later.
        """
        if not self.profile_id or self.args.dry_run:
            return
        if self.uv is None:
            warn(f"uv not found; profile {self.profile_id} is not recorded in state.json")
            return
        cmd = self.profile_cli("record", self.profile_id, "--chosen", chosen)
        if self.runner.run(cmd) != 0:
            warn(f"could not record profile {self.profile_id} in state.json")

    def phase_prereqs(self) -> bool:
        ok = True
        needs_uv = any(p in self.phases for p in ("python", "profile", "llama", "models", "ollama"))
        if self.uv is None:
            if needs_uv:
                err(
                    "uv not found (POLDER_UV_BIN, PATH, ~/.local/bin). Install it: "
                    "https://docs.astral.sh/uv/getting-started/installation/"
                )
                ok = False
        else:
            problem = uv_problem(tool_version(self.uv))
            if problem:
                err(problem)
                ok = False
            else:
                info(f"uv: {self.uv}")
        if "node" in self.phases:
            node = shutil.which("node")
            if node is None:
                err(
                    f"Node.js not found. Install {recommended_node(REPO_ROOT)} (https://nodejs.org)."
                )
                ok = False
            else:
                version = tool_version(node)
                problem = node_problem(version)
                if problem:
                    err(problem)
                    ok = False
                else:
                    info(f"node: {'.'.join(map(str, version or ()))}")
                    if version and version[0] % 2:
                        warn(
                            f"odd Node.js majors are not LTS; prefer {recommended_node(REPO_ROOT)}"
                        )
            if pnpm_command() is None:
                err(
                    "neither pnpm nor corepack found. Install pnpm: "
                    f"`{pnpm_install_command()}` (Node.js 25 and newer ship no Corepack)."
                )
                ok = False
        return ok

    def preflight_ollama(
        self,
        *,
        which: Callable[[str], str | None] | None = None,
        installed_models: Callable[..., list[str] | None] | None = None,
    ) -> bool:
        """With --with-ollama: fail fast, before any download, if Ollama cannot be used.

        Checks the ``ollama`` binary and whether the daemon answers on its loopback
        address, the one ``tools/setup-ollama.py`` pulls into.
        """
        if not self.args.with_ollama or "ollama" not in self.phases:
            return True
        setup_ollama = _load_tool("setup-ollama.py", "setup_ollama")
        host = str(setup_ollama.DEFAULT_HOST)
        if self.args.dry_run:
            info(f"dry run: would check that Ollama is installed and answers at {host}")
            return True
        probe = installed_models or setup_ollama.installed_models
        # Resolve shutil.which at call time, so tests that patch it are honored.
        which = which or shutil.which
        reachable = probe(host, timeout=3.0) is not None
        problem = ollama_problem(host, binary=which("ollama"), reachable=reachable)
        if problem:
            err(problem)
            return False
        info(f"ollama: answers at {host}")
        return True

    def _uv_sync(self) -> bool:
        assert self.uv is not None
        cmd = [self.uv, "sync", "--all-packages"]
        for extra in self.extras:
            cmd += ["--extra", extra]
        if self.args.locked:
            cmd.append("--locked")
        return self.runner.run(cmd) == 0

    def phase_python(self) -> bool:
        if self.uv is None:
            err("uv not found")
            return False
        if "pdf-fallback-agpl" in self.extras:
            warn("the pdf-fallback-agpl extra installs AGPL-3.0 code (PyMuPDF)")
        return self._uv_sync()

    def phase_profile(self) -> bool:
        if not self.profile_id:
            info("no profile; skipping profile validation")
            return True
        if self.uv is None:
            err("uv not found")
            return False
        probe = [self.uv, "run", "--no-sync", "python", "-c", PROFILE_PROBE, self.profile_id]
        if self.args.dry_run:
            self.runner.run(probe)
            return True
        rc, output = self.runner.capture(probe)
        if rc != 0:
            err(f"profile {self.profile_id} failed to load:\n{output.strip()}")
            return False
        summary, _, extras_text = output.partition("@@extras@@")
        for line in summary.strip().splitlines():
            info(line)
        recommended = [e.strip() for e in extras_text.split() if e.strip()]
        missing = [e for e in recommended if e not in self.extras]
        if not missing:
            return True
        if self.args.no_profile_extras:
            warn(f"profile recommends extras {', '.join(missing)}; skipped (--no-profile-extras)")
            return True
        info(f"profile {self.profile_id} recommends extras: {', '.join(missing)}")
        self.extras += missing
        return self._uv_sync()

    def phase_node(self) -> bool:
        pnpm = pnpm_command()
        if pnpm is None:
            err(f"neither pnpm nor corepack found. Install pnpm: `{pnpm_install_command()}`")
            return False
        cmd = [*pnpm, "install"]
        if self.args.locked:
            cmd.append("--frozen-lockfile")
        return self.runner.run(cmd) == 0

    def phase_llama(self) -> bool:
        if self.uv is None:
            err("uv not found")
            return False
        extra: list[str] = []
        if self.profile_id:
            extra += ["--profile", self.profile_id]
        if self.args.llama_backend:
            extra += ["--backend", self.args.llama_backend]
        if self.args.allow_unpinned:
            extra.append("--allow-unpinned")
        return self.runner.run(self.uv_python("setup-llama.py", *extra)) == 0

    def check_model_fit(self) -> None:
        """Warn when the models of the profile do not fit in memory; never blocks the download.

        Runs ``python -m polder_sdk.profile fit <id> --json``, with ``--with-llama`` when a GPU
        llama.cpp build is installed (the llama phase runs first, so its device figure is
        usually known). A dry run only prints the command: it never runs the llama-server or
        the check. Any failure of the check is one warning, so this always returns normally.
        """
        assert self.uv is not None
        profile = self.profile_id
        cmd = self.profile_cli("fit", profile, "--json")
        found = self.active_llama_build()
        if found is not None and not found[1]:
            # Asking runs the binary; one whose checksum was never verified is not run for this.
            info("not asking the unpinned llama.cpp build for its memory figures")
        elif found is not None:
            server = found[0]
            if self.args.dry_run:
                info(f"a real run would pass --with-llama {shlex.quote(server)} to the fit check")
            else:
                cmd += ["--with-llama", server]
        if self.args.dry_run:
            self.runner.run(cmd)  # prints the command, runs nothing
            return
        info("checking whether the models fit in memory: " + shlex.join(cmd))
        # The check reads the profile and tools/models.yaml of this checkout, as the download
        # does, not those of a POLDER_ROOT that points elsewhere.
        rc, output = self.runner.capture(cmd, env={**os.environ, ENV_ROOT: str(REPO_ROOT)})
        result = parse_selection(output) if rc == 0 else None
        status = result.get("status") if result else None
        message = result.get("message") if result else None
        if (
            result is None
            or status not in FIT_STATUSES
            or not isinstance(message, str)
            or not message.strip()
        ):
            lines = [line for line in output.splitlines() if line.strip()]
            detail = f": {printable_line(lines[-1])}" if lines else ""
            warn(
                f"could not check whether the models of profile {profile} fit in memory "
                f"(rc={rc}){detail}; the download continues"
            )
            return
        text = printable_line(message, limit=FIT_MESSAGE_LIMIT)
        if status != "does_not_fit":
            info(text)
            return
        advice = result.get("advice")
        advice_text = (
            printable_line(advice, limit=FIT_MESSAGE_LIMIT) if isinstance(advice, str) else ""
        )
        warn(
            f"{text.rstrip('.')}. {advice_text + ' ' if advice_text else ''}"
            f"The download continues; to choose another profile, run setup again with "
            f"--profile <id>."
        )

    def phase_models(self) -> bool:
        if not self.profile_id:
            warn(
                "no profile: skipping the model download (it would fetch the models of every "
                f"profile). Pass --profile; known: {', '.join(available_profiles()) or '(none)'}"
            )
            return True
        if self.uv is None:
            err("uv not found")
            return False
        self.check_model_fit()
        extra = ["download", "--profile", self.profile_id]
        for token in self.args.accept_license:
            extra += ["--accept-license", token]
        if self.args.allow_unpinned:
            extra.append("--allow-unpinned")
        return self.runner.run(self.uv_python("download-models.py", *extra)) == 0

    def phase_ollama(self) -> bool:
        if not self.args.with_ollama:
            info("skipping Ollama models (pass --with-ollama; needs a running Ollama daemon)")
            return True
        if self.uv is None:
            err("uv not found")
            return False
        extra: list[str] = []
        if self.profile_id:
            extra += ["--profile", self.profile_id]
        for token in self.args.accept_license:
            extra += ["--accept-license", token]
        return self.runner.run(self.uv_python("setup-ollama.py", *extra)) == 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Bootstrap a Polder checkout: toolchains, dependencies, llama.cpp, models.",
    )
    parser.add_argument(
        "--profile",
        default=None,
        help=(
            "system profile id (default: POLDER_PROFILE), or `auto` to detect the hardware "
            "and use the recommended profile"
        ),
    )
    parser.add_argument(
        "--extra",
        action="append",
        default=[],
        metavar="NAME",
        help="optional dependency extra for uv sync, e.g. model, ocr, local-models (repeatable)",
    )
    parser.add_argument(
        "--no-profile-extras",
        action="store_true",
        help="do not add the extras the profile recommends",
    )
    parser.add_argument(
        "--locked",
        action="store_true",
        help="fail if uv.lock or pnpm-lock.yaml is out of date (--locked, --frozen-lockfile)",
    )
    parser.add_argument("--llama-backend", default=None, help="llama.cpp backend override")
    parser.add_argument(
        "--accept-license",
        action="append",
        default=[],
        metavar="ID",
        help="accept a restricted model license by SPDX id or model name (repeatable)",
    )
    parser.add_argument(
        "--allow-unpinned",
        action="store_true",
        help="allow llama.cpp archives and models without a SHA256 pin (loud warning)",
    )
    parser.add_argument("--with-ollama", action="store_true", help="also pull the Ollama models")
    parser.add_argument(
        "--only",
        default="",
        help=f"comma-separated phases to run (known: {', '.join(PHASES)})",
    )
    for phase in PHASES:
        parser.add_argument(f"--skip-{phase}", action="store_true", help=f"skip the {phase} phase")
    parser.add_argument("--dry-run", action="store_true", help="print the commands, run nothing")
    return parser


def selected_phases(args: argparse.Namespace) -> list[str]:
    only = {item.strip() for item in args.only.split(",") if item.strip()}
    unknown = only - set(PHASES)
    if unknown:
        raise ValueError(f"unknown phase(s) in --only: {', '.join(sorted(unknown))}")
    return [
        phase
        for phase in PHASES
        if (not only or phase in only) and not getattr(args, f"skip_{phase}")
    ]


def ensure_filesystem_config(
    *, dry_run: bool = False, root: Path = REPO_ROOT, env: Mapping[str, str] | None = None
) -> bool:
    """Create the filesystem agent's ``config.yaml`` from the example; True when it was created.

    The example indexes the sample corpus, so the agent can start without any editing.
    An existing file is never touched, and neither is any other agent's configuration:
    the Confluence and Jira agents need credentials and stay unconfigured (run-all skips
    them). With ``dry_run`` the file is not written and the line says what would happen.
    The file goes where :func:`filesystem_config_target` says: the data directory when
    ``POLDER_DATA_DIR`` is set, else the checkout.
    """
    target = filesystem_config_target(root, env)
    shown = _shown(target, root)
    example = root / FILESYSTEM_CONFIG_EXAMPLE
    if target.exists():
        info(f"{shown} already exists; left as it is")
        return False
    if not example.is_file():
        warn(f"{FILESYSTEM_CONFIG_EXAMPLE.as_posix()} not found; no filesystem config created")
        return False
    if dry_run:
        info(f"dry run: would create {shown} from {FILESYSTEM_CONFIG_EXAMPLE.as_posix()}")
        return False
    try:
        _create_copy(example, target, root)
    except OSError as exc:
        warn(f"could not create {shown}: {exc}")
        return False
    info(
        f"created {shown} from {FILESYSTEM_CONFIG_EXAMPLE.as_posix()} "
        "(indexes the sample corpus in examples/corpus)"
    )
    return True


def _create_copy(example: Path, target: Path, root: Path) -> None:
    """Copy ``example`` to a new ``target``; raises OSError, also when ``target`` exists."""
    if target.is_relative_to(root):
        target.parent.mkdir(parents=True, exist_ok=True)
    else:
        # In the data directory: owner-only, like every folder Polder creates there.
        load_sdk_paths().ensure_private_dir(target.parent)
    # "x": fail instead of overwriting when the file appears between the check and now.
    with open(target, "xb") as out:
        out.write(example.read_bytes())


def ensure_platform_config(
    *, dry_run: bool = False, root: Path = REPO_ROOT, env: Mapping[str, str] | None = None
) -> bool:
    """In data-directory mode, create ``<data>/config/polder.yaml`` from the example.

    True when it was created. ``polder.yaml`` replaces ``polder.example.yaml`` as a whole (the
    two are not merged), so the file to edit starts as a full copy: a file with only the one key
    you meant to change would leave the rest at the code defaults, and some of those are
    fail-closed (``identity.allowAnonymousIdentity`` is false, so the gateway refuses to start).

    Nothing happens in checkout mode, where the services read the example until you copy it
    yourself. An existing file is never touched. ``POLDER_CONFIG`` or a ``polder.yaml`` in the
    checkout is left in charge: a new data-directory copy would hide the checkout file.
    """
    environ = os.environ if env is None else env
    target = load_sdk_paths().platform_config_file(env)
    if target is None:
        return False
    shown = _shown(target, root)
    if target.exists():
        info(f"{shown} already exists; left as it is")
        return False
    if environ.get(ENV_PLATFORM_CONFIG, "").strip():
        info(f"{ENV_PLATFORM_CONFIG} is set and names the platform config; {shown} not created")
        return False
    if (root / PLATFORM_CONFIG).is_file():
        info(
            f"{PLATFORM_CONFIG.as_posix()} in the checkout stays in use; {shown} not created "
            "(move the file there to keep it in the data directory)"
        )
        return False
    example = root / PLATFORM_CONFIG_EXAMPLE
    if not example.is_file():
        warn(f"{PLATFORM_CONFIG_EXAMPLE.as_posix()} not found; no platform config created")
        return False
    if dry_run:
        info(f"dry run: would create {shown} from {PLATFORM_CONFIG_EXAMPLE.as_posix()}")
        return False
    try:
        _create_copy(example, target, root)
    except OSError as exc:
        warn(f"could not create {shown}: {exc}")
        return False
    info(
        f"created {shown} from {PLATFORM_CONFIG_EXAMPLE.as_posix()} "
        "(edit this copy to change the platform settings)"
    )
    return True


def closing_lines(
    profile_id: str,
    *,
    dry_run: bool = False,
    root: Path = REPO_ROOT,
    config_created: bool = False,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """What to run next, as literal commands for the profile that was chosen.

    The `polder` command is the same on every OS: it starts Polder in the background with the
    profile setup recorded, and indexes without a second terminal. The run-all line stays for
    developers who want the output in this terminal. With ``config_created`` the filesystem
    config was just written from the example, so no ``cp`` step is shown; a dry run never shows
    it either, because a real run creates the file.
    """
    # On Windows run-all does not re-run itself with the workspace interpreter (see its
    # _ensure_dependencies), so a bare `python` would stop on the missing PyYAML.
    run_all = "uv run python tools/run-all.py" if os.name == "nt" else "python3 tools/run-all.py"
    if profile_id:
        run_all += f" --profile {profile_id}"
    profile = profile_id or "<your-profile>"
    if os.name == "nt":
        index = f'$env:POLDER_PROFILE = "{profile}"; uv run polder-filesystem-pipeline'
    else:
        index = f"POLDER_PROFILE={profile} uv run polder-filesystem-pipeline"
    # `polder start` uses the profile this run records in state.json (`--profile auto`).
    start = "uv run polder start"
    double_click = {"nt": "Polder.cmd"}.get(os.name, "")
    if not double_click and sys.platform == "darwin":
        double_click = "Polder.command"
    or_click = f"; or double-click {double_click} in this folder" if double_click else ""
    steps = [
        f"{start}   (starts Polder in the background and opens http://127.0.0.1:3000/{or_click})",
        "uv run polder index   (indexes the documents; `uv run polder status` shows progress)",
        "uv run polder stop    (stops Polder cleanly)",
    ]
    developers = (
        f"  Developers: {run_all} keeps everything in this terminal (Ctrl+C stops it); "
        f"index with {index} in a second one."
    )
    lines = ["dry run: nothing was changed. After a real run, next:" if dry_run else "done. Next:"]
    target = filesystem_config_target(root, env)
    if not dry_run and not target.is_file():
        lines.append(
            f"  1. cp {FILESYSTEM_CONFIG_EXAMPLE.as_posix()} {_shown(target, root)}"
            "   (then point sources.roots at your documents)"
        )
        lines.extend(f"  {n}. {step}" for n, step in enumerate(steps, start=2))
    else:
        lines.extend(f"  {step}" for step in steps)
        if config_created:
            lines.append(
                "  The filesystem agent indexes the sample corpus in examples/corpus; set "
                "POLDER_FILESYSTEM_ROOT to a folder of your own to index that instead."
            )
    lines.append(developers)
    data = load_sdk_paths().data_dir(env)
    if data is not None:
        lines.append(
            f"  Keep POLDER_DATA_DIR={data} set in every terminal that runs Polder: "
            "without it the services read and write the checkout instead."
        )
    return lines


def warn_profile_differs(machine_profile: str, chosen: str) -> None:
    """``--profile auto`` chose another profile than the machine's ``POLDER_PROFILE``."""
    if machine_profile and machine_profile not in (AUTO_PROFILE, chosen):
        warn(
            f"{ENV_PROFILE} is {machine_profile}; --profile auto chose {chosen} for this setup "
            f"run only. Set {ENV_PROFILE}={chosen} for the services (see profiles/README.md)."
        )


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")

    args = build_parser().parse_args(argv)
    try:
        phases = selected_phases(args)
    except ValueError as exc:
        err(str(exc))
        return 1

    machine_profile = os.environ.get(ENV_PROFILE, "").strip()
    profile_id = (args.profile or machine_profile).strip()
    auto = profile_id == AUTO_PROFILE
    if auto:
        profile_id = ""  # resolved before the first phase that needs it
        info("profile: auto (chosen from the hardware before the profile phase)")
    if profile_id:
        if profile_id not in available_profiles():
            known = ", ".join(available_profiles()) or "(none)"
            err(f"unknown profile '{profile_id}' in {profiles_dir()}; known: {known}")
            return 1
        if args.profile and machine_profile != profile_id:
            warn(
                f"{ENV_PROFILE} is {machine_profile or 'unset'}; --profile {profile_id} applies to "
                f"this setup run only. Set {ENV_PROFILE}={profile_id} for the services "
                "(see profiles/README.md)."
            )
        os.environ[ENV_PROFILE] = profile_id
        info(f"profile: {profile_id}")

    try:
        data = load_sdk_paths().data_dir()
    except ValueError as exc:
        err(str(exc))
        return 1
    if data is not None:
        info(f"data directory: {data} (POLDER_DATA_DIR)")
        if not args.dry_run:
            prepare_data_dir()

    setup = Setup(args, profile_id, phases)
    info(f"phases: {', '.join(phases) or '(none)'}")
    if not setup.preflight_ollama():
        return 1
    for phase in phases:
        if auto and not setup.profile_id and phase in PROFILE_PHASES:
            if not setup.choose_auto_profile():
                return 1
            warn_profile_differs(machine_profile, setup.profile_id)
        info(f"--- {phase}")
        if not getattr(setup, f"phase_{phase}")():
            err(f"phase {phase} failed; stopping")
            return 1
    ensure_platform_config(dry_run=args.dry_run, root=REPO_ROOT)

    if auto and not setup.profile_id:
        if not setup.choose_auto_profile():
            return 1
        warn_profile_differs(machine_profile, setup.profile_id)
    setup.record_profile(chosen="auto" if auto else "explicit")
    config_created = ensure_filesystem_config(dry_run=args.dry_run, root=REPO_ROOT)
    for line in closing_lines(
        setup.profile_id, dry_run=args.dry_run, root=REPO_ROOT, config_created=config_created
    ):
        info(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
