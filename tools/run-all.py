#!/usr/bin/env python3
"""Operator tool: start the whole Polder platform in parallel and supervise it.

A cross-platform process supervisor for the local services. Every enabled service
in `tools/run-all.yaml` starts in parallel as a child process; each child's output
is prefixed with `[<service>]` and merged into run-all's own output (and into the
daily log file, when one is configured).

Stopping: press Ctrl+C once. It reaches every child too (they share the console or
process group). run-all then waits up to `--shutdown-grace` seconds (default 20)
for them to finish their own shutdown and only then stops what still runs. Usually
everything is gone within a few seconds.

A second Ctrl+C is a hard stop. It reaches the services as well, and uvicorn then
skips its clean shutdown: tracebacks with `CancelledError`, and SQLite may leave
its -wal/-shm files behind. run-all gives them two more seconds to exit on their
own and then stops what still runs. Do not close the console window either: that
kills the children without any cleanup.

Examples:

    # Start everything that has `enabled: true` in run-all.yaml:
    python tools/run-all.py

    # Only a subset (debugging one agent, or the gateway alone):
    python tools/run-all.py --only api,fusion

    # Everything except some services (for example an inference server you run
    # elsewhere):
    python tools/run-all.py --skip inference,embedding-shared

    # Print the inventory without starting anything:
    python tools/run-all.py --list

    # Pick the machine profile. tools/run-all.<profile>.yaml becomes the inventory
    # (when it exists), POLDER_PROFILE is passed to every child so each component
    # applies its overlay from profiles/<profile>.yaml, services whose `roles:` do
    # not include the profile's role are skipped with a notice, and the profile's
    # llama.gpu_layers reaches every llama-server service, and its `inference` block sets
    # the inference server's model and context size:
    python tools/run-all.py --profile <profile>

    # The profile tools/setup.py recorded for this computer (state.json); a hardware change
    # since then is reported, never acted on:
    python tools/run-all.py --profile auto

    # By default the gateway serves the built web app on http://127.0.0.1:3000/. run-all
    # builds it first when the build is missing or older than its sources;
    # `--skip-build` uses whatever build is there:
    python tools/run-all.py --skip-build

    # Development mode: each service's `dev:` overrides, which add the `ng serve` dev
    # server with live reload on http://127.0.0.1:4200 (and skip the web build):
    python tools/run-all.py --dev
    python tools/run-all.py --dev --only web,api,fusion

    # Production mode: one `pnpm build` at the repository root, then each service's
    # `prod:` overrides (the built API via `node dist/main.js` with POLDER_MODE=prod).
    # `--skip-build` skips the build and runs the existing output:
    python tools/run-all.py --prod
    python tools/run-all.py --prod --skip-build

Data directory: with POLDER_DATA_DIR set (the launcher sets it), every child inherits it,
the llama-server models come from <data>/models (or paths.modelsDir in polder.yaml), HF_HOME
defaults to <models>/huggingface, an agent also counts as configured when its config sits in
<data>/config/agents/<id>/, and the daily log goes to <data>/logs/run-all unless --log-dir or
logging.dir says otherwise. Without the variable nothing changes (docs/what-lives-where.md).

run-all does not order services: everything starts in parallel and every consumer
retries a dependency that comes up late. Run it under systemd, launchd or the
Windows Task Scheduler to keep it running across reboots (see
docs/operations/run-all.md).

Requirements: PyYAML and polder-sdk, both in the uv workspace (`uv sync
--all-packages`). Started with another interpreter that lacks PyYAML, run-all
re-runs itself with the workspace interpreter `.venv` on Linux and macOS.
"""

from __future__ import annotations

import argparse
import contextlib
import faulthandler
import importlib.util
import itertools
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

# Shared bootstrap plumbing lives in stdlib-only sibling modules, so these imports
# never fail on a missing third-party package. `tools/` is always sys.path[0] when
# this script runs as `python tools/run-all.py`.
from bootstrap_helpers import (
    ENV_UV_BIN,
    needs_shell,
    parse_env_file,
    resolve_pnpm,
    resolve_uv,
    stream_run,
    venv_python,
)
from log_sink import DailyFileSink, SinkConfig
from win_supervision import enable_kill_on_close_job, install_console_event_logger

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO_ROOT / "tools" / "run-all.yaml"
MODELS_INVENTORY = REPO_ROOT / "tools" / "models.yaml"
DEFAULT_ENV_FILE = REPO_ROOT / ".env"
WORKSPACE_VENV = REPO_ROOT / ".venv"
SDK_SRC = REPO_ROOT / "packages" / "sdk" / "src"
IS_WINDOWS = os.name == "nt"


def _ensure_dependencies() -> None:
    """Make PyYAML and polder_sdk importable, or explain how to get them.

    Without PyYAML (a bare system Python) run-all re-runs itself with the uv
    workspace interpreter when that exists. On Windows it prints the command
    instead: os.execv there spawns a second process and exits the first, which
    would break Ctrl+C and the scheduled task's view of the process.
    """
    if importlib.util.find_spec("yaml") is None:
        workspace_python = venv_python(REPO_ROOT)
        in_workspace = Path(sys.prefix).resolve() == WORKSPACE_VENV.resolve()
        if workspace_python.is_file() and not in_workspace and not IS_WINDOWS:
            script = str(Path(__file__).resolve())
            os.execv(str(workspace_python), [str(workspace_python), script, *sys.argv[1:]])
        print(
            "[run-all] ERROR: PyYAML is missing. Run `uv sync --all-packages` once, then start "
            f"run-all with the workspace interpreter: {workspace_python} tools/run-all.py "
            "(or `uv run python tools/run-all.py`).",
            file=sys.stderr,
        )
        raise SystemExit(1)
    if importlib.util.find_spec("polder_sdk") is None and SDK_SRC.is_dir():
        sys.path.append(str(SDK_SRC))


_ensure_dependencies()

import yaml  # noqa: E402

from polder_sdk.paths import (  # noqa: E402
    config_dir,
    config_file_for,
    data_dir,
    ensure_data_dir,
    logs_dir,
    model_path,
    private_dir_problems,
)
from polder_sdk.platform_config import (  # noqa: E402
    configured_models_dir,
    load_section,
    platform_config_path,
)
from polder_sdk.profile import (  # noqa: E402
    AUTO_PROFILE,
    ENV_PROFILE,
    VALID_ROLES,
    Profile,
    ProfileError,
    available_profiles,
    check_recorded_profile,
    load_profile,
    read_profile_state,
    state_file,
    summary_lines,
)

# Production build output, relative to the repository root. The web path mirrors the
# Angular outputPath (`dist/web`, browser bundle in `browser/`); the API path is what
# `nest build` emits and `pnpm --filter @polder-ai/api start` runs.
WEB_BUILD_ROOT = Path("apps/web/dist/web/browser")
# The workspace package of the web app, and what its build reads (its sources, the shared
# types, and the lockfile for dependency upgrades). A file newer than the build's index.html
# means the build is out of date (spec files do not count). Paths relative to the
# repository root.
WEB_PACKAGE = "@polder-ai/web"
WEB_BUILD_SOURCES = (
    Path("apps/web/src"),
    Path("apps/web/public"),
    Path("apps/web/angular.json"),
    Path("apps/web/package.json"),
    Path("apps/web/tsconfig.json"),
    Path("apps/web/tsconfig.app.json"),
    Path("packages/shared-types/src"),
    Path("pnpm-lock.yaml"),
)
PROD_BUILD_OUTPUTS = (
    WEB_BUILD_ROOT / "index.html",
    Path("apps/api/dist/main.js"),
)

# Override `caddy` / `ollama` on PATH (and Ollama's per-user Windows location).
ENV_CADDY_BIN = "POLDER_CADDY_BIN"
ENV_OLLAMA_BIN = "POLDER_OLLAMA_BIN"
# api.host values for which the gateway also listens on 127.0.0.1, so the proxy can
# dial it there, the address a locally issued gateway certificate covers. An absent
# host is the gateway's own default (127.0.0.1). `localhost` and `::1` are left out
# on purpose: Node may bind those to IPv6 loopback only.
_LOOPBACK_REACHABLE_HOSTS = {"", "0.0.0.0", "::", "127.0.0.1"}

# After Ctrl+C a service gets this long to finish its own shutdown before it is
# killed: uvicorn drains requests and runs its lifespan shutdown, and SQLite
# checkpoints and removes its -wal/-shm files only when the last connection closes.
# A kill skips all of that and leaves the WAL next to the database.
DEFAULT_SHUTDOWN_GRACE_S = 20.0

# A second Ctrl+C reaches the services as well, so they are already on their way
# out (uvicorn force-exits). This window lets them finish that exit instead of being
# killed halfway; whatever still runs after it is stopped.
FORCED_EXIT_WINDOW_S = 2.0

# Set by main() from --profile / POLDER_PROFILE. Read by the llama-server resolver so
# a machine can point at a build outside the repository.
ACTIVE_PROFILE: Profile | None = None

# Set by main() from POLDER_DATA_DIR and paths.modelsDir: where the llama-server models live
# when not in the checkout's models/ (None = the checkout, as always).
MODELS_DIR: Path | None = None

# Force UTF-8 on stdout/stderr so the prefixed output (`[svc]`, `→`) does not crash on
# Windows cp1252 consoles.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        with contextlib.suppress(AttributeError, OSError):
            _stream.reconfigure(encoding="utf-8", errors="replace")

# Lock around stdout writes so output prefixes don't interleave halfway through a line.
_print_lock = threading.Lock()

# Daily log file. None = console only, exactly as without a log directory.
_log_sink: DailyFileSink | None = None
_console_timestamps = False
# Lines emitted before the sink is known (profile banner, .env report, ...). They are
# replayed into the file once it is open; None = no longer collecting.
_EARLY_LINE_CAP = 200
_early_lines: list[str] | None = []


def emit(text: str, *, is_error: bool = False) -> None:
    """The single output path of run-all: console, plus the daily log if any.

    Without a sink, warnings and errors go to stderr as usual. With an active sink
    everything goes to stdout and the file, so the caller's stderr redirect only
    catches real start-up crashes; a sink that paused after an I/O error hands
    errors back to stderr.
    """
    with _print_lock:
        sink = _log_sink
        if sink is not None and sink.active:
            stream = sys.stdout
        else:
            stream = sys.stderr if is_error else sys.stdout
        shown = text
        if _console_timestamps:
            shown = f"{datetime.now().astimezone().isoformat(timespec='seconds')} {text}"
        print(shown, file=stream, flush=True)
        if sink is not None:
            sink.write(text)
        elif _early_lines is not None and len(_early_lines) < _EARLY_LINE_CAP:
            _early_lines.append(text)


def info(msg: str) -> None:
    emit(f"[run-all] {msg}")


def warn(msg: str) -> None:
    emit(f"[run-all] WARN: {msg}", is_error=True)


def err(msg: str) -> None:
    emit(f"[run-all] ERROR: {msg}", is_error=True)


def set_log_sink(sink: DailyFileSink | None, console_timestamps: bool = False) -> None:
    """Route emit() into ``sink`` (or back to console only with None)."""
    global _log_sink, _console_timestamps
    with _print_lock:
        _log_sink = sink
        _console_timestamps = console_timestamps


def flush_early_lines() -> None:
    """Replay what was printed before the sink opened, then stop collecting."""
    global _early_lines
    with _print_lock:
        pending, _early_lines = _early_lines or [], None
        if _log_sink is not None:
            for text in pending:
                _log_sink.write(text)


# ---------------------------------------------------------------------------
# .env loader (development convenience, mirrors systemd EnvironmentFile=)
# ---------------------------------------------------------------------------


def load_env_file(path: Path) -> int:
    """Parse a KEY=VALUE .env file and merge it into os.environ.

    Lines starting with `#` and blank lines are ignored. Surrounding single or
    double quotes on the value are stripped. Variables already set in the parent
    shell are NOT overwritten: the operator's shell always wins.

    Returns the number of new variables added (for logging only; values are never
    logged).
    """
    if not path.is_file():
        return 0
    # Parsing is shared with setup-ollama.py (bootstrap_helpers), which must read
    # the same file the same way.
    pairs, malformed = parse_env_file(path)
    for line in malformed:
        warn(f"{path.name}: skipping malformed line (no =): {line[:40]}...")
    added_keys: list[str] = []
    skipped_keys: list[str] = []
    for key, value in pairs.items():
        if key in os.environ:
            skipped_keys.append(key)
            continue
        os.environ[key] = value
        added_keys.append(key)
    info(
        f"loaded {len(added_keys)} env var(s) from {path} "
        f"({len(skipped_keys)} already set in shell)"
    )
    if added_keys:
        info(f"  added keys: {', '.join(sorted(added_keys))}")
    if skipped_keys:
        info(f"  shell-already-set: {', '.join(sorted(skipped_keys))}")
    return len(added_keys)


# ---------------------------------------------------------------------------
# Binary resolution
# ---------------------------------------------------------------------------


@dataclass
class ResolvedCommand:
    cmd: list[str]
    cwd: Path
    env: dict[str, str]


# tools/setup-llama.py installs llama.cpp under install_dir (tools/llama.yaml) and records the
# active install in this file there: {"dir": "<install>", "server": "<path in install>"}.
LLAMA_ACTIVE_FILE = "active.json"
DEFAULT_LLAMA_INSTALL_DIR = "runtime/llama.cpp"


def llama_install_root() -> Path:
    """Where setup-llama.py installs llama.cpp: `install_dir` of tools/llama.yaml.

    Relative paths resolve against the repository root, as in setup-llama.py. A
    missing or unreadable llama.yaml means the default, runtime/llama.cpp.
    """
    configured = DEFAULT_LLAMA_INSTALL_DIR
    try:
        raw = yaml.safe_load((REPO_ROOT / "tools" / "llama.yaml").read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        raw = None
    if isinstance(raw, dict) and str(raw.get("install_dir") or "").strip():
        configured = str(raw["install_dir"]).strip()
    path = Path(configured).expanduser()
    return path if path.is_absolute() else REPO_ROOT / path


def _active_llama_server(install_root: Path) -> Path | None:
    """The server recorded in <install_root>/active.json; None when there is no record.

    A record that exists but cannot be used is an error, not a reason to fall back:
    a stale record must not silently start another binary.
    """
    record_path = install_root / LLAMA_ACTIVE_FILE
    if not record_path.is_file():
        return None
    hint = "re-run `python tools/setup-llama.py`"
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FileNotFoundError(f"{record_path} is unreadable ({exc}); {hint}") from exc
    directory = record.get("dir") if isinstance(record, dict) else None
    server = record.get("server") if isinstance(record, dict) else None
    if not isinstance(directory, str) or not directory or not isinstance(server, str) or not server:
        raise FileNotFoundError(f"{record_path} names no `dir` and `server`; {hint}")
    path = install_root / directory / server
    if not path.is_file():
        raise FileNotFoundError(f"{record_path} points at {path}, which does not exist; {hint}")
    return path


def find_llama_server() -> Path:
    """Locate the llama.cpp server binary.

    Order (first hit wins):

    1. the active profile's `llama.dir`: a build OUTSIDE the repository, for example
       a GPU build installed elsewhere;
    2. the install recorded in `<install_dir>/active.json` by tools/setup-llama.py;
    3. `<install_dir>/current/llama-server[.exe]` (the symlink setup-llama.py keeps on
       Linux and macOS);
    4. `llama-server` on PATH.
    """
    binary_name = "llama-server.exe" if IS_WINDOWS else "llama-server"

    if ACTIVE_PROFILE is not None:
        configured = (ACTIVE_PROFILE.runtime.get("llama") or {}).get("dir", "")
        if configured:
            external = Path(str(configured)).expanduser()
            if not external.is_dir():
                raise FileNotFoundError(
                    f"profile '{ACTIVE_PROFILE.id}' points llama.dir at {external}, "
                    "but that directory does not exist"
                )
            for path in external.rglob(binary_name):
                if path.is_file():
                    return path
            raise FileNotFoundError(
                f"no {binary_name} under {external} (profile '{ACTIVE_PROFILE.id}', llama.dir)"
            )

    install_root = llama_install_root()
    active = _active_llama_server(install_root)
    if active is not None:
        return active
    current = install_root / "current" / binary_name
    if current.is_file():
        return current
    on_path = shutil.which("llama-server")
    if on_path:
        return Path(on_path)
    raise FileNotFoundError(
        f"no llama-server found (no {install_root / LLAMA_ACTIVE_FILE}, no "
        f"{current}, not on PATH). Run `python tools/setup-llama.py` to install the "
        "pinned llama.cpp release."
    )


def resolve_caddy() -> str | None:
    """Locate the Caddy binary: $POLDER_CADDY_BIN when set, else `caddy` on PATH.

    A set but non-existent $POLDER_CADDY_BIN returns None instead of silently
    falling back to PATH, so a typo in it surfaces instead of another binary starting.
    """
    configured = os.environ.get(ENV_CADDY_BIN, "").strip()
    if configured:
        path = Path(configured).expanduser()
        return str(path) if path.is_file() else None
    return shutil.which("caddy")


def resolve_ollama() -> str | None:
    """Locate the Ollama binary.

    Order: $POLDER_OLLAMA_BIN, then `ollama` on PATH, then on Windows the per-user
    installer location (%LOCALAPPDATA%/Programs/Ollama/ollama.exe): a scheduled task
    often has no PATH entry for it. Like $POLDER_CADDY_BIN, a set but non-existent
    $POLDER_OLLAMA_BIN returns None instead of silently falling back.
    """
    configured = os.environ.get(ENV_OLLAMA_BIN, "").strip()
    if configured:
        path = Path(configured).expanduser()
        return str(path) if path.is_file() else None
    found = shutil.which("ollama")
    if found:
        return found
    if IS_WINDOWS:
        local = os.environ.get("LOCALAPPDATA", "").strip()
        if local:
            candidate = Path(local) / "Programs" / "Ollama" / "ollama.exe"
            if candidate.is_file():
                return str(candidate)
    return None


def proxy_env(config_path: Path, root: Path | None = None) -> dict[str, str]:
    """Derive the reverse proxy's environment from the `api:` section of polder.yaml.

    polder.yaml stays the single source of truth: the public hostname, gateway port
    and TLS files are read from `api:` (with ${VAR} references resolved), and
    relative paths start at the project root, as in the gateway. Paths are passed
    with forward slashes, which Caddy accepts on every platform and which need no
    escaping in a Caddyfile.

    The upstream is always HTTPS: the proxy terminates TLS with api.tls, so that
    block is required, and with it set the gateway itself speaks HTTPS.

    Raises ValueError with an operator-readable message when a required key is
    missing or unusable.
    """
    base = root if root is not None else REPO_ROOT
    api = load_section("api", config_path)
    if not api:
        raise ValueError(f"{config_path}: the `api:` section is missing")

    public_url = str(api.get("publicUrl") or "").strip()
    if not public_url:
        raise ValueError(
            f"{config_path}: api.publicUrl is missing; the proxy needs the hostname it "
            "serves (for example https://polder.example.test)"
        )
    parsed = urlparse(public_url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError(
            f"{config_path}: api.publicUrl must be an https URL with a hostname, not {public_url!r}"
        )
    if parsed.port is not None or parsed.path not in ("", "/"):
        raise ValueError(
            f"{config_path}: api.publicUrl must not contain a port or path "
            f"({public_url!r}); the proxy serves the app at the root of :443"
        )

    tls = api.get("tls") if isinstance(api.get("tls"), dict) else {}
    cert = str(tls.get("certPath") or "").strip()
    key = str(tls.get("keyPath") or "").strip()
    if not cert or not key:
        raise ValueError(
            f"{config_path}: api.tls.certPath and api.tls.keyPath are required for the "
            "proxy; it terminates TLS on :443 with that certificate"
        )

    port = api.get("port", 3000)
    if not isinstance(port, int) or isinstance(port, bool):
        raise ValueError(f"{config_path}: api.port must be a number, not {port!r}")

    host = str(api.get("host") or "").strip()
    if host not in _LOOPBACK_REACHABLE_HOSTS:
        raise ValueError(
            f"{config_path}: api.host {host!r} does not listen on 127.0.0.1; the proxy "
            "connects over loopback (set api.host to 127.0.0.1 or 0.0.0.0)"
        )

    return {
        "POLDER_PUBLIC_HOST": parsed.hostname,
        "POLDER_API_UPSTREAM": f"https://127.0.0.1:{port}",
        "POLDER_TLS_CERT": (base / cert).resolve().as_posix(),
        "POLDER_TLS_KEY": (base / key).resolve().as_posix(),
        "POLDER_WEB_ROOT": (base / WEB_BUILD_ROOT).resolve().as_posix(),
    }


def _platform_config() -> Path:
    """polder.yaml as the services find it (POLDER_CONFIG, then the project root)."""
    path = platform_config_path()
    if path is None:
        raise ValueError(
            f"no polder.yaml in {REPO_ROOT} (copy polder.example.yaml or set POLDER_CONFIG)"
        )
    return path


def _caddy_missing_hint() -> str:
    if os.environ.get(ENV_CADDY_BIN, "").strip():
        return f"{ENV_CADDY_BIN}={os.environ[ENV_CADDY_BIN]} does not exist"
    return (
        "caddy not found on PATH. Install Caddy v2 (https://caddyserver.com/docs/install; "
        "on Windows `winget install CaddyServer.Caddy`, then open a new shell), or unpack a "
        "release archive, verify it against its checksums file, and set "
        f"{ENV_CADDY_BIN} to the caddy binary"
    )


def _ollama_missing_hint() -> str:
    if os.environ.get(ENV_OLLAMA_BIN, "").strip():
        return f"{ENV_OLLAMA_BIN}={os.environ[ENV_OLLAMA_BIN]} does not exist"
    return (
        f"ollama not found (not in ${ENV_OLLAMA_BIN}, not on PATH"
        + (", not in %LOCALAPPDATA%/Programs/Ollama" if IS_WINDOWS else "")
        + "). Install Ollama (https://ollama.com/download) or set "
        f"{ENV_OLLAMA_BIN} to the full path of ollama" + (".exe" if IS_WINDOWS else "")
    )


def _uv_missing_hint() -> str:
    if os.environ.get(ENV_UV_BIN, "").strip():
        return f"{ENV_UV_BIN}={os.environ[ENV_UV_BIN]} does not exist"
    return (
        f"uv not found (not in ${ENV_UV_BIN}, not on PATH, not in ~/.local/bin). "
        f"Install uv (https://docs.astral.sh/uv/) or set {ENV_UV_BIN} to its full path"
    )


_PNPM_MISSING_HINT = (
    "pnpm not found on PATH. If Node is managed by fnm or nvm, activate it first (for "
    "example `fnm use 24`); then `corepack enable` (or `npm i -g pnpm`), or run "
    "`python3 tools/setup.py --only node`"
)


# ---------------------------------------------------------------------------
# Service types: one handler per `type:` in run-all.yaml
# ---------------------------------------------------------------------------
#
# Each type supplies three functions: resolve (spec -> argv, cwd, env), describe (the
# --list column) and prereqs (a cheap pre-flight that only stats files and PATH). A new
# type is one more entry in SERVICE_TYPES. Discovering services from the agent manifests
# (agents/*/agent.yaml) instead of this static inventory is a later phase.


def _service_cwd(spec: dict[str, Any]) -> Path:
    return REPO_ROOT / spec["cwd"] if spec.get("cwd") else REPO_ROOT


def _str_args(spec: dict[str, Any], key: str = "args") -> list[str]:
    return [str(arg) for arg in (spec.get(key) or [])]


def _resolve_uv(name: str, spec: dict[str, Any]) -> ResolvedCommand:
    command = str(spec.get("command") or "").strip()
    if not command:
        raise ValueError(f"{name}: type 'uv' needs a `command` (a workspace entry point)")
    uv = resolve_uv()
    if uv is None:
        raise FileNotFoundError(f"{name}: {_uv_missing_hint()}")
    # --no-sync: run in the existing workspace venv; never install or download at runtime.
    cmd = [*uv, "run", "--no-sync", command, *_str_args(spec)]
    return ResolvedCommand(cmd=cmd, cwd=_service_cwd(spec), env=spec.get("env") or {})


def _describe_uv(spec: dict[str, Any]) -> str:
    return " ".join(["uv run", str(spec.get("command", "?")), *_str_args(spec)])


def _uv_prereqs(name: str, spec: dict[str, Any]) -> list[str]:
    if resolve_uv() is None:
        return [_uv_missing_hint()]
    if not venv_python(REPO_ROOT).is_file():
        return [f"{WORKSPACE_VENV} missing: run `uv sync --all-packages` at the repository root"]
    return []


def _resolve_pnpm(name: str, spec: dict[str, Any]) -> ResolvedCommand:
    script = str(spec.get("script") or "").strip()
    if not script:
        raise ValueError(f"{name}: type 'pnpm' needs a `script`")
    pnpm = resolve_pnpm()
    if pnpm is None:
        raise FileNotFoundError(f"{name}: {_PNPM_MISSING_HINT}")
    # --silent drops pnpm's own reporter lines but keeps the script's output. Without it every
    # normal shutdown logs ERR_PNPM_RECURSIVE_RUN_FIRST_FAIL: the dev servers exit with 143 on
    # SIGTERM and pnpm reports any non-zero exit as a failure. run-all reports exit codes itself.
    cmd = [*pnpm, "--silent"]
    filter_arg = spec.get("filter") or ""
    if filter_arg:
        cmd += ["--filter", str(filter_arg), "run", script]
    else:
        # Empty filter = a script of the root package.json.
        cmd += ["run", script]
    return ResolvedCommand(cmd=cmd, cwd=_service_cwd(spec), env=spec.get("env") or {})


def _describe_pnpm(spec: dict[str, Any]) -> str:
    return f"pnpm {spec.get('filter') or '(root)'} → {spec.get('script', '?')}"


def _pnpm_prereqs(name: str, spec: dict[str, Any]) -> list[str]:
    if resolve_pnpm() is None:
        return [_PNPM_MISSING_HINT]
    if not (REPO_ROOT / "node_modules").is_dir():
        return ["node_modules missing: run `pnpm install` at the repository root"]
    return []


# The spellings llama-server accepts for the number of layers it offloads to the GPU.
_GPU_LAYER_FLAGS = ("-ngl", "--gpu-layers", "--n-gpu-layers")


def profile_gpu_layers(profile: Profile | None) -> int | None:
    """The profile's `llama.gpu_layers`, or None when there is no profile or no value.

    Raises ValueError for anything other than a whole number >= 0.
    """
    if profile is None:
        return None
    block = profile.runtime.get("llama") or {}
    value = block.get("gpu_layers") if isinstance(block, dict) else None
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(
            f"profile '{profile.id}': llama.gpu_layers must be a whole number >= 0, not {value!r}"
        )
    return value


def gpu_layer_args(spec: dict[str, Any], profile: Profile | None) -> list[str]:
    """`--n-gpu-layers <n>` from the profile's `llama.gpu_layers` for a llama-server service.

    Empty when the profile sets no value, or when the service's `extra_args` already
    pass the layer count themselves: the inventory entry wins over the profile.
    """
    layers = profile_gpu_layers(profile)
    if layers is None:
        return []
    with_value = tuple(f"{flag}=" for flag in _GPU_LAYER_FLAGS)
    for arg in _str_args(spec, "extra_args"):
        if arg in _GPU_LAYER_FLAGS or arg.startswith(with_value):
            return []
    return ["--n-gpu-layers", str(layers)]


def model_file(model: str) -> Path:
    """A service's `model:` path: repository-relative, or under the relocated models directory."""
    return model_path(model, root=REPO_ROOT, models=MODELS_DIR)


# The spellings llama-server accepts for the context size.
_CTX_FLAGS = ("-c", "--ctx-size")


@dataclass(frozen=True)
class LlamaSettings:
    """The model and context size a llama-server service runs with, and where they came from."""

    model: str  # repository-relative path, as `model:` in run-all.yaml
    ctx_size: int | None
    source: (
        str  # "" (all from the inventory), else e.g. "model and ctx_size from profile inference"
    )


def models_inventory_path(name: str, inventory: Path | None = None) -> str:
    """`target_path` of the GGUF entry `name` in tools/models.yaml.

    Raises ValueError when there is no such entry or it is not a single GGUF file.
    """
    inventory = inventory or MODELS_INVENTORY
    raw = yaml.safe_load(inventory.read_text(encoding="utf-8")) or {}
    for entry in raw.get("models") or []:
        if isinstance(entry, dict) and entry.get("name") == name:
            target = entry.get("target_path")
            if entry.get("kind") != "gguf" or not isinstance(target, str) or not target:
                raise ValueError(
                    f"tools/models.yaml: {name} is not a GGUF model with a target_path"
                )
            return target
    raise ValueError(f"tools/models.yaml has no model named {name!r}")


def llama_settings(spec: dict[str, Any], profile: Profile | None) -> LlamaSettings:
    """Model and context size for a llama-server service.

    `model:` and `ctx_size:` in the service spec are the defaults. A service with
    `from_profile: <block>` takes `model` (a tools/models.yaml name) and `ctx_size` from that
    block of the active profile when the profile sets them. Raises ValueError for an
    invalid value or an unknown model name.
    """
    model = str(spec.get("model") or "")
    ctx = spec.get("ctx_size")
    taken: list[str] = []
    block_name = spec.get("from_profile")
    if block_name is not None and not isinstance(block_name, str):
        raise ValueError(f"from_profile must be the name of a profile block, not {block_name!r}")
    if block_name and profile is not None:
        block = profile.runtime.get(block_name) or {}
        if not isinstance(block, dict):
            raise ValueError(f"profile '{profile.id}': {block_name} must be a mapping")
        if block.get("model"):
            model = models_inventory_path(str(block["model"]))
            taken.append("model")
        if block.get("ctx_size") is not None:
            ctx = block["ctx_size"]
            taken.append("ctx_size")
    if ctx is not None and (isinstance(ctx, bool) or not isinstance(ctx, int) or ctx <= 0):
        raise ValueError(f"ctx_size must be a whole number > 0, not {ctx!r}")
    if not model:
        raise ValueError("a llama-server service needs a `model`")
    source = f"{' and '.join(taken)} from profile {block_name}" if taken else ""
    return LlamaSettings(model=model, ctx_size=ctx, source=source)


def ctx_size_args(spec: dict[str, Any], ctx_size: int | None) -> list[str]:
    """`--ctx-size <n>`, unless the service's `extra_args` already pass -c or --ctx-size."""
    if ctx_size is None:
        return []
    with_value = tuple(f"{flag}=" for flag in _CTX_FLAGS)
    for arg in _str_args(spec, "extra_args"):
        if arg in _CTX_FLAGS or arg.startswith(with_value):
            return []
    return ["--ctx-size", str(ctx_size)]


def _resolve_llama_server(name: str, spec: dict[str, Any]) -> ResolvedCommand:
    bin_path = find_llama_server()
    try:
        settings = llama_settings(spec, ACTIVE_PROFILE)
    except ValueError as exc:
        raise ValueError(f"{name}: {exc}") from exc
    model = model_file(settings.model)
    if not model.is_file():
        raise FileNotFoundError(
            f"{name}: model not found at {model}. Run "
            "`python tools/download-models.py download` first."
        )
    cmd = [
        str(bin_path),
        "--model",
        str(model),
        "--host",
        "127.0.0.1",
        "--port",
        str(spec["port"]),
        *ctx_size_args(spec, settings.ctx_size),
        *_str_args(spec, "extra_args"),
        *gpu_layer_args(spec, ACTIVE_PROFILE),
    ]
    return ResolvedCommand(cmd=cmd, cwd=REPO_ROOT, env=spec.get("env") or {})


def _describe_llama_server(spec: dict[str, Any]) -> str:
    try:
        settings = llama_settings(spec, ACTIVE_PROFILE)
    except (ValueError, OSError):
        return (
            f"llama-server {spec.get('model', '?')}  [profile {spec.get('from_profile')} invalid]"
        )
    text = f"llama-server {settings.model}"
    try:
        offload = gpu_layer_args(spec, ACTIVE_PROFILE)
    except ValueError:
        return f"{text}  [llama.gpu_layers invalid]"
    if offload:
        text += f"  {' '.join(offload)} (profile llama.gpu_layers)"
    ctx = ctx_size_args(spec, settings.ctx_size)
    if ctx:
        text += f"  {' '.join(ctx)}"
    if settings.source:
        text += f"  ({settings.source})"
    return text


def _llama_server_prereqs(name: str, spec: dict[str, Any]) -> list[str]:
    missing: list[str] = []
    try:
        find_llama_server()
    except FileNotFoundError as exc:
        missing.append(f"llama.cpp server: {exc}")
    try:
        model = llama_settings(spec, ACTIVE_PROFILE).model
    except (ValueError, OSError) as exc:
        return [*missing, f"{name}: {exc}"]
    if not model_file(model).is_file():
        missing.append(f"model missing ({model}): run `python tools/download-models.py download`")
    return missing


def _resolve_ollama(name: str, spec: dict[str, Any]) -> ResolvedCommand:
    # Binary resolution lives here so the YAML only says what to run: `ollama <args>`,
    # default `serve`. Bind it to loopback with OLLAMA_HOST in the spec's env.
    ollama = resolve_ollama()
    if ollama is None:
        raise FileNotFoundError(f"{name}: {_ollama_missing_hint()}")
    cmd = [ollama, *(_str_args(spec) or ["serve"])]
    return ResolvedCommand(cmd=cmd, cwd=REPO_ROOT, env=spec.get("env") or {})


def _describe_ollama(spec: dict[str, Any]) -> str:
    text = f"ollama {' '.join(_str_args(spec) or ['serve'])}"
    host = (spec.get("env") or {}).get("OLLAMA_HOST")
    return f"{text}  (OLLAMA_HOST={host})" if host else text


def _ollama_prereqs(name: str, spec: dict[str, Any]) -> list[str]:
    listening = str(spec.get("skip_if_listening") or "")
    # Something else already serves the port: no binary needed.
    if resolve_ollama() is None and not (listening and is_listening(listening)):
        return [_ollama_missing_hint()]
    return []


def _resolve_caddy(name: str, spec: dict[str, Any]) -> ResolvedCommand:
    # Like llama-server, the binary is resolved here rather than spelled out in YAML;
    # its POLDER_* settings come from polder.yaml so no port, hostname or path is
    # duplicated.
    caddy = resolve_caddy()
    if caddy is None:
        raise FileNotFoundError(f"{name}: {_caddy_missing_hint()}")
    env = proxy_env(_platform_config())
    cmd = [caddy, "run", "--config", str(spec["caddyfile"]), "--adapter", "caddyfile"]
    return ResolvedCommand(cmd=cmd, cwd=_service_cwd(spec), env={**env, **(spec.get("env") or {})})


def _describe_caddy(spec: dict[str, Any]) -> str:
    return f"caddy run --config {spec.get('caddyfile', '?')}"


def _caddy_prereqs(name: str, spec: dict[str, Any]) -> list[str]:
    missing: list[str] = []
    if resolve_caddy() is None:
        missing.append(_caddy_missing_hint())
    try:
        env = proxy_env(_platform_config())
    except (OSError, ValueError):
        return missing  # reported as a hard error by check_prod_proxy_config()
    for var in ("POLDER_TLS_CERT", "POLDER_TLS_KEY"):
        if not Path(env[var]).is_file():
            missing.append(f"{env[var]} missing (api.tls in polder.yaml)")
    return missing


def _resolve_command_type(name: str, spec: dict[str, Any]) -> ResolvedCommand:
    # Explicit argv, for runtimes this repository does not own (for example an MLX
    # server in its own environment). Keeping the argv as data in YAML beats guessing
    # another runtime's CLI in Python.
    argv = [os.path.expanduser(part) for part in _str_args(spec, "argv")]
    if not argv:
        raise ValueError(f"{name}: type 'command' needs a non-empty argv list")
    executable = Path(argv[0])
    if executable.is_absolute() and not executable.exists():
        raise FileNotFoundError(f"{name}: {executable} does not exist on this machine")
    return ResolvedCommand(cmd=argv, cwd=_service_cwd(spec), env=spec.get("env") or {})


def _describe_command(spec: dict[str, Any]) -> str:
    return " ".join(_str_args(spec, "argv"))


def _command_prereqs(name: str, spec: dict[str, Any]) -> list[str]:
    argv = _str_args(spec, "argv")
    if argv:
        executable = Path(os.path.expanduser(argv[0]))
        if executable.is_absolute() and not executable.exists():
            return [f"{executable} does not exist on this machine"]
    return []


@dataclass(frozen=True)
class ServiceType:
    """Everything run-all knows about one service `type:`.

    resolve:  spec -> concrete argv, cwd and env. Raises FileNotFoundError,
              ValueError or KeyError with an operator-readable message.
    describe: the one-line summary --list shows.
    prereqs:  a cheap pre-flight (stats files and PATH, starts nothing) that returns
              operator hints for missing prerequisites.
    """

    resolve: Callable[[str, dict[str, Any]], ResolvedCommand]
    describe: Callable[[dict[str, Any]], str]
    prereqs: Callable[[str, dict[str, Any]], list[str]]


SERVICE_TYPES: dict[str, ServiceType] = {
    "uv": ServiceType(_resolve_uv, _describe_uv, _uv_prereqs),
    "pnpm": ServiceType(_resolve_pnpm, _describe_pnpm, _pnpm_prereqs),
    "llama-server": ServiceType(
        _resolve_llama_server, _describe_llama_server, _llama_server_prereqs
    ),
    "ollama": ServiceType(_resolve_ollama, _describe_ollama, _ollama_prereqs),
    "caddy": ServiceType(_resolve_caddy, _describe_caddy, _caddy_prereqs),
    "command": ServiceType(_resolve_command_type, _describe_command, _command_prereqs),
}


def resolve_command(name: str, spec: dict[str, Any]) -> ResolvedCommand:
    """Translate a YAML spec into a concrete subprocess argv + cwd + env."""
    spec_type = spec.get("type")
    handler = SERVICE_TYPES.get(str(spec_type))
    if handler is None:
        known = ", ".join(SERVICE_TYPES)
        raise ValueError(f"{name}: unknown service type {spec_type!r} (known: {known})")
    return handler.resolve(name, spec)


# ---------------------------------------------------------------------------
# Restart policy (supervisor)
# ---------------------------------------------------------------------------

RESTART_MODES = ("no", "on-failure")
DEFAULT_RESTART_MAX = 5
DEFAULT_RESTART_WINDOW_S = 3600
# A crashed service is restarted after 5 s; the wait doubles per restart that is still
# inside the window, up to 5 minutes. A service that ran quietly for the whole window
# starts over at 5 s.
BACKOFF_INITIAL_S = 5.0
BACKOFF_MAX_S = 300.0
LISTEN_PROBE_TIMEOUT_S = 1.0


@dataclass(frozen=True)
class RestartPolicy:
    """The `restart*` / `skip_if_listening` keys of one service spec."""

    mode: str = "no"
    max_restarts: int = DEFAULT_RESTART_MAX
    window_s: float = float(DEFAULT_RESTART_WINDOW_S)
    skip_if_listening: str = ""

    @property
    def on_failure(self) -> bool:
        return self.mode == "on-failure"


def _whole_number(name: str, key: str, value: object, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name}: {key} must be a whole number >= {minimum}, not {value!r}")
    return value


def parse_listen_address(name: str, value: object) -> tuple[str, int]:
    """Split a `host:port` string; raises ValueError with an operator message."""
    text = str(value).strip()
    host, sep, port_text = text.rpartition(":")
    if not sep or not host or not port_text.isdigit() or not 0 < int(port_text) < 65536:
        raise ValueError(
            f"{name}: skip_if_listening must be 'host:port' (for example 127.0.0.1:11434), "
            f"not {value!r}"
        )
    return host.strip("[]"), int(port_text)


def parse_restart_policy(name: str, spec: dict[str, Any]) -> RestartPolicy:
    """Validate and read the supervisor keys of a spec.

    Absent keys mean no supervision (`restart: "no"`). An invalid value is a hard
    error: a typo must not silently turn supervision off.
    """
    mode = spec.get("restart", "no")
    if mode is False:  # YAML 1.1 reads an unquoted `no` as a boolean
        mode = "no"
    if mode not in RESTART_MODES:
        raise ValueError(f"{name}: restart must be one of {', '.join(RESTART_MODES)}, not {mode!r}")
    max_restarts = _whole_number(
        name, "restart_max", spec.get("restart_max", DEFAULT_RESTART_MAX), 0
    )
    window_s = _whole_number(
        name, "restart_window_s", spec.get("restart_window_s", DEFAULT_RESTART_WINDOW_S), 1
    )
    listening = spec.get("skip_if_listening") or ""
    if listening:
        parse_listen_address(name, listening)
    return RestartPolicy(
        mode=mode,
        max_restarts=max_restarts,
        window_s=float(window_s),
        skip_if_listening=str(listening).strip(),
    )


def restart_label(spec: dict[str, Any]) -> str:
    """The `restart` value as shown by --list (never raises)."""
    value = spec.get("restart", "no")
    return "no" if value in (None, False) else str(value)


def is_listening(address: str, timeout_s: float = LISTEN_PROBE_TIMEOUT_S) -> bool:
    """True when something accepts a TCP connection on ``host:port``."""
    host, port = parse_listen_address("skip_if_listening", address)
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


class RestartBudget:
    """Sliding-window restart budget with exponential backoff.

    ``request()`` is called when a service crashed. It returns ``(n, delay_s)``:
    this is restart number ``n`` within the window, to be done after ``delay_s``;
    or None when the budget is spent. Time comes from an injectable monotonic clock.
    """

    def __init__(
        self,
        policy: RestartPolicy,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.policy = policy
        self._clock = clock
        self._stamps: deque[float] = deque()

    def request(self) -> tuple[int, float] | None:
        now = self._clock()
        while self._stamps and now - self._stamps[0] >= self.policy.window_s:
            self._stamps.popleft()
        if len(self._stamps) >= self.policy.max_restarts:
            return None
        self._stamps.append(now)
        n = len(self._stamps)
        return n, min(BACKOFF_INITIAL_S * 2 ** (n - 1), BACKOFF_MAX_S)


# ---------------------------------------------------------------------------
# Process supervision
# ---------------------------------------------------------------------------


class Service:
    """One running child process plus its output-streaming thread."""

    def __init__(
        self,
        name: str,
        resolved: ResolvedCommand,
        policy: RestartPolicy | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.name = name
        self.resolved = resolved
        self.proc: subprocess.Popen[str] | None = None
        self.reader: threading.Thread | None = None
        # True when a cmd.exe wrapper runs the service (pnpm on Windows).
        self.shell_wrapped = False
        self.policy = policy or RestartPolicy()
        self.budget = RestartBudget(self.policy, clock)
        # Monotonic time of a scheduled restart; None = nothing scheduled.
        self.restart_at: float | None = None
        # The restart budget is spent: the service stays down.
        self.gave_up = False

    @property
    def restart_pending(self) -> bool:
        return self.restart_at is not None

    def start(self) -> bool:
        """Start the child; False when it could not be started at all."""
        full_env = {**os.environ, **self.resolved.env}
        info(f"starting {self.name}: {' '.join(str(c) for c in self.resolved.cmd)}")
        # shell=False everywhere: argv is already a list. On Windows a `.cmd` shim
        # (pnpm.cmd) needs shell=True, so that case is handled explicitly.
        use_shell = needs_shell(self.resolved.cmd)
        self.shell_wrapped = use_shell
        try:
            self.proc = subprocess.Popen(
                self.resolved.cmd,
                cwd=str(self.resolved.cwd),
                env=full_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=1,
                text=True,
                # Force UTF-8 on the pipe: Windows defaults to cp1252, which crashes
                # the pump thread on the first non-ASCII byte. errors="replace" makes
                # it best-effort instead of fatal.
                encoding="utf-8",
                errors="replace",
                shell=use_shell,
            )
        except OSError as exc:
            err(f"{self.name}: failed to start: {exc}")
            self.proc = None
            return False
        # Every (re)start gets its own pump thread; the old one ends when the
        # previous child's stdout closes.
        self.reader = threading.Thread(
            target=self._pump,
            args=(self.proc,),
            name=f"{self.name}-pump",
            daemon=True,
        )
        self.reader.start()
        return True

    def _pump(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        prefix = f"[{self.name}] "
        for line in proc.stdout:
            stripped = line.rstrip("\r\n")
            if not stripped:
                continue
            emit(f"{prefix}{stripped}")
        # Child closed stdout: the process has probably exited.

    def stop(self, timeout_s: float = 8.0) -> None:
        if self.proc is None:
            return
        if self.proc.poll() is not None:
            return
        info(f"stopping {self.name} (pid={self.proc.pid})")
        try:
            # A hard stop on Windows: TerminateProcess runs no cleanup at all. On
            # Unix it is SIGTERM. After Ctrl+C, run() first lets services exit on
            # their own (let_services_exit).
            self.proc.terminate()
        except OSError as exc:
            warn(f"{self.name}: terminate failed: {exc}")
        try:
            self.proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            warn(f"{self.name}: did not exit within {timeout_s}s; SIGKILL")
            try:
                self.proc.kill()
            except OSError as exc:
                warn(f"{self.name}: kill failed: {exc}")

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def load_services(config_path: Path) -> dict[str, dict[str, Any]]:
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    services = raw.get("services") or {}
    if not isinstance(services, dict):
        raise ValueError(f"{config_path}: `services:` must be a mapping")
    return services


# ---------------------------------------------------------------------------
# Daily log file (top-level `logging:` block)
# ---------------------------------------------------------------------------

_LOGGING_KEYS = ("dir", "file_prefix", "retention_days", "max_file_mb", "console_timestamps")
_VAR_RE = re.compile(r"\$\{([^}]*)\}")
_PREFIX_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


@dataclass(frozen=True)
class LoggingConfig:
    dir: str = ""  # empty = no file log unless --log-dir is given
    file_prefix: str = "run-all"
    retention_days: int = 10  # today + 9 earlier days; 0 = never prune
    max_file_mb: int = 200  # per day, then a .N part; 0 = no limit
    console_timestamps: bool = False


def parse_logging_config(raw: object, source: str) -> LoggingConfig:
    """Validate a `logging:` block; absent keys keep their defaults."""
    if raw is None:
        return LoggingConfig()
    if not isinstance(raw, dict):
        raise ValueError(f"{source}: `logging:` must be a mapping")
    unknown = sorted(set(raw) - set(_LOGGING_KEYS))
    if unknown:
        raise ValueError(f"{source}: unknown key(s) in `logging:`: {', '.join(map(str, unknown))}")
    defaults = LoggingConfig()
    log_dir = raw.get("dir", defaults.dir)
    if log_dir is None:
        log_dir = ""
    if not isinstance(log_dir, str):
        raise ValueError(f"{source}: logging.dir must be a string, not {log_dir!r}")
    prefix = raw.get("file_prefix", defaults.file_prefix)
    if not isinstance(prefix, str) or not _PREFIX_RE.fullmatch(prefix):
        raise ValueError(
            f"{source}: logging.file_prefix may only contain letters, digits, '.', '_' and "
            f"'-' (no path), not {prefix!r}"
        )
    console = raw.get("console_timestamps", defaults.console_timestamps)
    if not isinstance(console, bool):
        raise ValueError(
            f"{source}: logging.console_timestamps must be true or false, not {console!r}"
        )
    return LoggingConfig(
        dir=log_dir,
        file_prefix=prefix,
        retention_days=_whole_number(
            source,
            "logging.retention_days",
            raw.get("retention_days", defaults.retention_days),
            0,
        ),
        max_file_mb=_whole_number(
            source,
            "logging.max_file_mb",
            raw.get("max_file_mb", defaults.max_file_mb),
            0,
        ),
        console_timestamps=console,
    )


def load_logging_config(config_path: Path, fallback: Path | None = None) -> LoggingConfig:
    """`logging:` of the inventory in use, else of the shared run-all.yaml.

    Per-profile inventories (run-all.<profile>.yaml) usually carry no block of their
    own; they should still get the same log policy.
    """
    for path in (config_path, fallback):
        if path is None or not path.is_file():
            continue
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if isinstance(raw, dict) and "logging" in raw:
            return parse_logging_config(raw["logging"], path.name)
    return LoggingConfig()


def expand_vars(text: str) -> tuple[str, list[str]]:
    """Expand ${VAR}; returns the text and the names that are unset or empty."""
    missing: list[str] = []

    def lookup(match: re.Match[str]) -> str:
        value = os.environ.get(match.group(1), "")
        if not value:
            missing.append(match.group(1))
            return match.group(0)
        return value

    return _VAR_RE.sub(lookup, text), missing


def resolve_log_dir(
    cli_value: str, config_value: str, fallback: Path | None = None
) -> tuple[Path | None, str | None]:
    """Pick the log directory: --log-dir wins over logging.dir, which wins over `fallback`.

    `fallback` is <data>/logs/run-all with POLDER_DATA_DIR set, else None. Returns
    (directory, None), (None, None) when file logging is simply off, or (None, problem)
    when a ${VAR} could not be resolved.
    """
    raw = (cli_value or "").strip() or (config_value or "").strip()
    if not raw:
        return fallback, None
    expanded, missing = expand_vars(raw)
    if missing:
        return None, (
            f"log directory {raw!r}: environment variable(s) {', '.join(missing)} not set; "
            "no file log"
        )
    return Path(expanded).expanduser(), None


def start_file_log(
    cli_dir: str,
    config: LoggingConfig,
    banner: str,
    fallback: Path | None = None,
) -> DailyFileSink | None:
    """Open the daily log (if configured), write the banner and replay early lines.

    Never fatal: a problem is a WARN and run-all carries on on the console.
    """
    directory, problem = resolve_log_dir(cli_dir, config.dir, fallback)
    if problem:
        warn(problem)
    sink: DailyFileSink | None = None
    if directory is not None:
        sink = DailyFileSink(
            SinkConfig(
                directory=directory,
                file_prefix=config.file_prefix,
                retention_days=config.retention_days,
                max_file_mb=config.max_file_mb,
            ),
            warn=_sink_warning,
        )
        set_log_sink(sink, config.console_timestamps)
        info(f"{banner}, log={directory}")
        if not sink.active:
            warn("file log disabled; run-all carries on on the console")
            set_log_sink(None)
            sink = None
    flush_early_lines()
    return sink


def _sink_warning(message: str) -> None:
    # Called with _print_lock held (from emit), so no emit() here.
    print(f"[run-all] WARN: {message}", file=sys.stderr, flush=True)


# Why run-all stopped; reported on the closing line of the daily log.
_stop_reason = ""


def note_stop_reason(reason: str) -> None:
    global _stop_reason
    if not _stop_reason:
        _stop_reason = reason


def log_exception(exc_type: type[BaseException], exc: BaseException, tb: Any) -> None:
    """Write a traceback through emit(), so into the daily log as well."""
    err(f"unexpected error: {exc_type.__name__}: {exc}")
    text = "".join(traceback.format_exception(exc_type, exc, tb)).rstrip()
    for line in text.splitlines():
        emit(line, is_error=True)


def _excepthook(exc_type: type[BaseException], exc: BaseException, tb: Any) -> None:
    if _log_sink is None or issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc, tb)
        return
    note_stop_reason(f"crash ({exc_type.__name__})")
    log_exception(exc_type, exc, tb)


def _thread_excepthook(args: threading.ExceptHookArgs) -> None:
    if _log_sink is None or args.exc_value is None:
        threading.__excepthook__(args)
        return
    err(f"thread {getattr(args.thread, 'name', '?')} crashed")
    log_exception(args.exc_type, args.exc_value, args.exc_traceback)


# Fatal Python errors (faulthandler) land next to the daily logs. The name does not
# match the daily-log pattern, so retention never prunes it.
FAULT_LOG_NAME = "run-all.fault.log"
_fault_file: Any = None


def _report_console_event(event_name: str) -> None:
    # Ctrl+C has its own, clean shutdown path that records the reason; every other
    # event may end run-all without any further trace, so record it.
    if event_name != "CTRL_C":
        note_stop_reason(f"console event {event_name}")
    info(f"console event received: {event_name}")


def enable_crash_diagnostics(sink: DailyFileSink | None) -> None:
    """Leave a trace when run-all dies without its own closing line.

    * faulthandler writes fatal errors (access violations, aborts) of run-all itself
      to ``run-all.fault.log`` in the log directory;
    * on Windows every console control event (CTRL_BREAK, CTRL_CLOSE, LOGOFF,
      SHUTDOWN) is logged before the normal handling takes over.

    Never fatal.
    """
    global _fault_file
    if sink is not None:
        try:
            _fault_file = open(  # noqa: SIM115 - must stay open for faulthandler
                sink.config.directory / FAULT_LOG_NAME,
                "a",
                encoding="utf-8",
            )
            faulthandler.enable(file=_fault_file, all_threads=True)
        except OSError as exc:
            warn(f"faulthandler not active: {exc}")
    if IS_WINDOWS:
        ok, reason = install_console_event_logger(_report_console_event)
        if not ok:
            warn(f"console events are not logged: {reason}")


def service_port(spec: dict[str, Any]) -> int | None:
    """The TCP port a service will bind, when the spec makes it visible.

    ``port:`` or a ``--port N`` pair in ``args``.
    """
    port = spec.get("port")
    if port is None:
        args = spec.get("args") or []
        if isinstance(args, list):
            for flag, value in itertools.pairwise(args):
                if flag == "--port":
                    port = value
                    break
    try:
        return int(port) if port is not None else None
    except (TypeError, ValueError):
        return None


def warn_busy_ports(services_to_run: list[tuple[str, dict[str, Any]]]) -> list[str]:
    """Warn for every service whose port already answers before it starts.

    Usually a leftover of an earlier run-all that did not stop cleanly; the service
    would then fail to bind and burn its restart budget.
    """
    busy: list[str] = []
    for name, spec in services_to_run:
        if spec.get("skip_if_listening"):
            continue  # handled explicitly by skip_if_listening
        port = service_port(spec)
        if port is not None and is_listening(f"127.0.0.1:{port}"):
            busy.append(name)
            warn(
                f"{name}: port {port} is already in use. Is an earlier instance still "
                "running? See docs/operations/run-all.md (leftover processes)"
            )
    return busy


# Run modes besides the default. Each is a flag (--dev, --prod) and a per-service block of
# the same name in the inventory.
RUN_MODES = ("dev", "prod")


def apply_mode_overrides(
    services: dict[str, dict[str, Any]],
    mode: str,
) -> dict[str, dict[str, Any]]:
    """Resolve each service's optional `dev:` or `prod:` block for this run.

    Without a mode ("", the default) the inventory is returned untouched: no mode block
    is read by anything that starts a service. With a mode, every key of that block
    overrides the same key of the service (shallow merge, `enabled` included), and the
    mode blocks themselves are dropped from the result.
    """
    if not mode:
        return services
    if mode not in RUN_MODES:
        raise ValueError(f"unknown run mode {mode!r} (known: {', '.join(RUN_MODES)})")
    merged: dict[str, dict[str, Any]] = {}
    for name, spec in services.items():
        overrides = spec.get(mode)
        if overrides is None:
            overrides = {}
        if not isinstance(overrides, dict):
            raise ValueError(f"{name}: `{mode}:` must be a mapping")
        base = {k: v for k, v in spec.items() if k not in RUN_MODES}
        merged[name] = {**base, **overrides}
    return merged


def filter_services(
    services: dict[str, dict[str, Any]],
    only: set[str] | None,
    skip: set[str],
) -> list[tuple[str, dict[str, Any]]]:
    """Return (name, spec) pairs after applying enabled/only/skip filters."""
    out: list[tuple[str, dict[str, Any]]] = []
    for name, spec in services.items():
        if not spec.get("enabled", True):
            continue
        if only is not None and name not in only:
            continue
        if name in skip:
            continue
        out.append((name, spec))
    return out


def missing_config_file(
    spec: dict[str, Any],
    root: Path | None = None,
    environ: Any = None,
) -> str | None:
    """The `requires_config` file a service still needs, or None when it can start.

    An agent must not start on its `config.example.yaml`: its paths and sources are
    placeholders, and the first start would fail or index nothing. A service with a
    `requires_config` path (relative to the repository root) starts only when that file
    exists, or its counterpart under <data>/config/ with POLDER_DATA_DIR set (where setup
    writes it), or when its `config_env` variable names a configuration of its own, as it
    does for the agent itself. Services without the key are never held back.
    """
    required = str(spec.get("requires_config") or "").strip()
    if not required:
        return None
    if (root or REPO_ROOT).joinpath(required).is_file():
        return None
    env = os.environ if environ is None else environ
    in_data_dir = config_file_for(required, env)
    if in_data_dir is not None and in_data_dir.is_file():
        return None
    env_name = str(spec.get("config_env") or "").strip()
    if env_name and str(env.get(env_name, "")).strip():
        return None
    return required


def service_roles(name: str, spec: dict[str, Any]) -> tuple[str, ...]:
    """The machine roles a service runs on: its `roles:` list, or every role without one.

    Raises ValueError for a value that is not a non-empty list of known roles.
    """
    raw = spec.get("roles")
    if raw is None:
        return VALID_ROLES
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"{name}: `roles` must be a non-empty list of {', '.join(VALID_ROLES)}")
    roles = tuple(str(role).strip() for role in raw)
    unknown = [role for role in roles if role not in VALID_ROLES]
    if unknown:
        raise ValueError(
            f"{name}: unknown role(s) in `roles`: {', '.join(unknown)} "
            f"(known: {', '.join(VALID_ROLES)})"
        )
    return roles


def role_skip_notice(name: str, spec: dict[str, Any], profile: Profile | None) -> str | None:
    """Why a service does not start on this machine's role, or None when it starts.

    The decision is data: the service's `roles:` against the active profile's `role`.
    Without a profile nothing is held back, as before roles existed.
    """
    if profile is None:
        return None
    roles = service_roles(name, spec)
    if profile.role in roles:
        return None
    return (
        f"{name} skipped: profile '{profile.id}' has role {profile.role}, and this service "
        f"runs on {' and '.join(roles)} machines only (`roles:` in the service inventory)"
    )


def skip_for_role(
    selected: list[tuple[str, dict[str, Any]]],
    profile: Profile | None,
) -> list[tuple[str, dict[str, Any]]]:
    """Drop the services the active profile's role does not run, with one notice each."""
    kept: list[tuple[str, dict[str, Any]]] = []
    for name, spec in selected:
        notice = role_skip_notice(name, spec, profile)
        if notice:
            info(notice)
            continue
        kept.append((name, spec))
    return kept


def let_services_exit(
    runners: list[Service],
    grace_s: float,
    force: threading.Event,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> list[Service]:
    """Let services finish the shutdown that a Ctrl+C already started in them.

    The services share run-all's console (Windows) or process group (Unix), so the
    interrupt that stopped run-all reached them too. Stopping them at once would cut
    that shutdown short: terminate() is TerminateProcess on Windows, and on Unix a
    second signal makes uvicorn force-exit. The exception is a cmd.exe wrapper (pnpm
    on Windows): it stops at "Terminate batch job (Y/N)?" and is stopped right away;
    the node process under it received the interrupt itself.

    A second Ctrl+C sets ``force`` and ends the grace period. It reached the services
    too, so they get ``FORCED_EXIT_WINDOW_S`` to finish exiting.

    Returns the services still running after that; the caller stops those.
    """
    for r in runners:
        if r.shell_wrapped:
            r.stop()
    waiting = [r for r in runners if r.running]
    if not waiting:
        return []
    info(
        f"waiting up to {grace_s:.0f}s for {len(waiting)} service(s) to shut down "
        "cleanly; Ctrl+C again forces a hard stop (skips their clean shutdown)"
    )
    waiting = _wait_for_exit(waiting, grace_s, clock, sleep, until=force.is_set)
    if waiting and force.is_set():
        waiting = _wait_for_exit(waiting, FORCED_EXIT_WINDOW_S, clock, sleep)
    if waiting:
        warn(f"still running, stopping now: {', '.join(r.name for r in waiting)}")
    return waiting


def _wait_for_exit(
    waiting: list[Service],
    seconds: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    until: Callable[[], bool] = lambda: False,
) -> list[Service]:
    """Poll until all have exited, ``seconds`` have passed or ``until()`` holds."""
    deadline = clock() + seconds
    while waiting and clock() < deadline and not until():
        sleep(0.2)
        waiting = [r for r in waiting if r.running]
    return waiting


def _on_exit(r: Service, rc: int | None, clock: Callable[[], float]) -> None:
    """React to a child that stopped: report it and schedule a restart if due."""
    if not r.policy.on_failure or rc == 0:
        # rc 0 is a deliberate exit; policy "no" means no supervision.
        warn(f"{r.name}: exited early with rc={rc}")
        return
    granted = r.budget.request()
    if granted is None:
        window_min = r.policy.window_s / 60
        err(f"{r.name} stays down after {r.policy.max_restarts} restarts in {window_min:g} min")
        r.gave_up = True
        return
    n, delay = granted
    warn(f"{r.name} stopped (rc={rc}); restart {n}/{r.policy.max_restarts} in {delay:.0f} s")
    r.restart_at = clock() + delay


def supervise_tick(
    runners: list[Service],
    shutting_down: Callable[[], bool],
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """One pass of the supervisor loop: notice exits, do the restarts that are due.

    Nothing is restarted once a shutdown was requested, and a clean exit (rc 0)
    never is.
    """
    if shutting_down():
        return
    for r in runners:
        if r.proc is not None and r.proc.poll() is not None:
            rc = r.proc.poll()
            # Drop from the active set so we do not keep nagging about it.
            r.proc = None
            _on_exit(r, rc, clock)
        if r.restart_at is not None and clock() >= r.restart_at:
            r.restart_at = None
            if not r.start():
                _on_exit(r, -1, clock)


def any_alive(runners: list[Service]) -> bool:
    """True while a service runs or one is waiting for its restart."""
    return any(r.running or r.restart_pending for r in runners)


def run(
    services_to_run: list[tuple[str, dict[str, Any]]],
    shutdown_grace_s: float = DEFAULT_SHUTDOWN_GRACE_S,
    use_job: bool = True,
) -> int:
    if not services_to_run:
        warn("no services to start (filters left the set empty)")
        return 0

    runners: list[Service] = []
    skipped: list[str] = []
    for name, spec in services_to_run:
        try:
            policy = parse_restart_policy(name, spec)
        except ValueError as exc:
            err(f"configuration problem: {exc}")
            return 1
        # An agent without a configuration of its own would start on the example
        # placeholders. Say which file to create and move on.
        needed = missing_config_file(spec, environ={**os.environ, **(spec.get("env") or {})})
        if needed:
            info(
                f"{name} skipped: {needed} does not exist; copy "
                f"{Path(needed).with_name('config.example.yaml').as_posix()} to it, "
                "edit it, and restart run-all to start this agent"
            )
            skipped.append(name)
            continue
        # Something else already serves this port (for example the Ollama tray app):
        # leave it alone and do not supervise it either.
        if policy.skip_if_listening and is_listening(policy.skip_if_listening):
            info(
                f"{name} skipped: {policy.skip_if_listening} is already listening "
                "(is another instance or the tray app running?)"
            )
            skipped.append(name)
            continue
        try:
            resolved = resolve_command(name, spec)
        except (FileNotFoundError, ValueError, KeyError) as exc:
            err(f"{name}: configuration problem: {exc}")
            continue
        runners.append(Service(name, resolved, policy))

    if not runners:
        if skipped:
            info("every selected service was skipped; nothing to start")
            return 0
        err("no service could be resolved; aborting")
        return 1

    shutdown_requested = threading.Event()
    # Set when Ctrl+C (SIGINT) asked for the shutdown: the services got it too.
    interrupted = threading.Event()
    # A second Ctrl+C: stop waiting for the services' own shutdown.
    force_stop = threading.Event()

    def _request_shutdown(signum: int, frame: object) -> None:
        if force_stop.is_set():
            return  # already stopping hard; more presses change nothing
        if shutdown_requested.is_set():
            info("second interrupt: hard stop, the services skip their clean shutdown")
            force_stop.set()
            return
        if signum == signal.SIGINT:
            interrupted.set()
            note_stop_reason("Ctrl+C")
            info("shutdown requested (Ctrl+C); the services received it too")
        else:
            note_stop_reason("stop signal (SIGTERM)")
            info("shutdown requested; signaling all children")
        shutdown_requested.set()

    # SIGINT works on both Windows and Unix; SIGTERM is Unix-only.
    signal.signal(signal.SIGINT, _request_shutdown)
    if not IS_WINDOWS:
        signal.signal(signal.SIGTERM, _request_shutdown)

    specs = dict(services_to_run)
    warn_busy_ports([(r.name, specs[r.name]) for r in runners])

    if use_job and IS_WINDOWS:
        # Before the first start: only processes created afterwards inherit it.
        ok, reason = enable_kill_on_close_job()
        if ok:
            info("services run in a job object: when run-all stops, they stop too")
        else:
            warn(
                f"job object not active ({reason}); if run-all is killed, services may keep running"
            )

    for r in runners:
        r.start()

    info(f"all {len(runners)} services launched; Ctrl+C to stop (a second Ctrl+C is a hard stop)")

    # Supervisor loop: poll for early exits and the shutdown flag.
    try:
        while not shutdown_requested.is_set():
            time.sleep(0.5)
            supervise_tick(runners, shutdown_requested.is_set)
            if not any_alive(runners):
                note_stop_reason("all services stopped")
                err("all services exited; nothing left to supervise")
                return 1
    finally:
        if interrupted.is_set():
            let_services_exit(runners, shutdown_grace_s, force_stop)
        for r in runners:
            r.stop()
        info("shutdown complete")

    return 0


def describe_service(spec: dict[str, Any]) -> str:
    """The binding/command column of --list (never raises)."""
    handler = SERVICE_TYPES.get(str(spec.get("type")))
    text = handler.describe(spec) if handler is not None else "?"
    port = service_port(spec)
    if port is not None:
        text = f"127.0.0.1:{port}  {text}"
    return text


def cmd_list(
    services: dict[str, dict[str, Any]],
    mode: str = "",
    profile: Profile | None = None,
) -> int:
    """Print the inventory without starting anything.

    With --dev or --prod the list shows the merged view of that mode (see
    apply_mode_overrides); in the default mode, a service's `dev:` and `prod:` blocks
    are shown as trailing notes so the difference is visible there too. A service that
    serves the web build says so. With a profile, a service its role does not run is
    marked as such.
    """
    if mode:
        print(f"(--{mode}: {mode} overrides applied)", flush=True)
    print(
        f"{'service':<22}  {'enabled':<8}  {'restart':<10}  {'type':<13}  binding/command",
        flush=True,
    )
    print("-" * 90, flush=True)
    for name, spec in services.items():
        enabled = "yes" if spec.get("enabled", True) else "no"
        spec_type = spec.get("type", "?")
        bind = describe_service(spec)
        if spec.get("web_build"):
            bind += f"  [serves the web build: {WEB_BUILD_ROOT.as_posix()}]"
        for block in RUN_MODES:
            overrides = spec.get(block)
            if isinstance(overrides, dict) and overrides:
                shown = ", ".join(
                    f"{k}={str(v).lower() if isinstance(v, bool) else v}"
                    for k, v in overrides.items()
                )
                bind += f"  [{block}: {shown}]"
        listening = spec.get("skip_if_listening")
        if listening:
            bind += f"  [skip if listening: {listening}]"
        if profile is not None:
            try:
                roles = service_roles(name, spec)
            except ValueError:
                bind += "  [roles invalid]"
            else:
                if profile.role not in roles:
                    bind += f"  [not on {profile.role}: runs on {', '.join(roles)} only]"
        print(
            f"{name:<22}  {enabled:<8}  {restart_label(spec):<10}  {spec_type:<13}  {bind}",
            flush=True,
        )
    return 0


def _missing_prereqs(
    selected: list[tuple[str, dict[str, Any]]],
) -> list[str]:
    """Cheap pre-flight for the selected services.

    Gives the operator ONE consolidated hint list instead of N scattered resolve-time
    errors. Starts nothing; each type's prereqs() only stats the filesystem and PATH.
    Identical hints (for example "uv not found" for every agent) are reported once.
    """
    missing: list[str] = []
    seen: set[str] = set()
    for name, spec in selected:
        handler = SERVICE_TYPES.get(str(spec.get("type")))
        if handler is None:
            continue  # resolve_command reports the unknown type
        try:
            hints = handler.prereqs(name, spec)
        except KeyError as exc:
            hints = [f"{name}: missing key {exc}"]
        for hint in hints:
            if hint not in seen:
                seen.add(hint)
                missing.append(hint)
    return missing


def is_pnpm_service(spec: dict[str, Any]) -> bool:
    """True for a service of the pnpm workspace (it needs `pnpm build` under --prod)."""
    return spec.get("type") == "pnpm"


def check_prod_proxy_config(selected: list[tuple[str, dict[str, Any]]]) -> str | None:
    """Validate the proxy's polder.yaml-derived settings before anything runs.

    Returns an error message, or None when every selected proxy service can derive
    its environment and its binary is present. Done up front so a missing
    api.publicUrl or caddy stops --prod before a minute-long build instead of after
    it: without the proxy nothing listens on the public URL.
    """
    for name, spec in selected:
        if spec.get("type") != "caddy":
            continue
        if resolve_caddy() is None:
            return f"{name}: {_caddy_missing_hint()}"
        try:
            proxy_env(_platform_config())
        except (OSError, ValueError, KeyError) as exc:
            return f"{name}: {exc}"
    return None


def missing_build_outputs(workspace: Path | None = None) -> list[Path]:
    """Build artifacts the prod services need that are not on disk.

    Only apps that exist in the checkout count: a build output under a missing
    apps/<name>/ directory is not expected.
    """
    root = workspace if workspace is not None else REPO_ROOT
    return [
        root / rel
        for rel in PROD_BUILD_OUTPUTS
        if (root / rel.parts[0] / rel.parts[1]).is_dir() and not (root / rel).is_file()
    ]


def prepare_prod_build(
    selected: list[tuple[str, dict[str, Any]]],
    skip_build: bool,
) -> int:
    """Run `pnpm build` once at the repository root before --prod starts services.

    Skipped when no pnpm service is selected. With --skip-build the existing build
    output is used as is; missing artifacts only warn, so an operator can still
    start, for example, just the proxy. Returns the exit code to abort with
    (0 = go on).
    """
    if not any(is_pnpm_service(spec) for _name, spec in selected):
        info("--prod: no pnpm service selected; build skipped")
        return 0

    if skip_build:
        info("--skip-build: using the existing build output")
        for path in missing_build_outputs():
            warn(f"--skip-build: {path} is missing; run `pnpm build` first (or drop --skip-build)")
        return 0

    pnpm = resolve_pnpm()
    if pnpm is None:
        err(f"--prod: cannot build: {_PNPM_MISSING_HINT}")
        return 1
    info(f"--prod: building: {' '.join([*pnpm, 'build'])}")
    # Inherited stdio: the build streams its own progress to this console.
    rc = stream_run([*pnpm, "build"], cwd=REPO_ROOT)
    if rc != 0:
        err(f"--prod: `pnpm build` failed (rc={rc}); nothing is started")
        return rc
    info("--prod: build done")
    return 0


def _source_files(path: Path) -> list[Path]:
    """The files under a web build source (a file or a directory), spec files excluded."""
    if path.is_file():
        return [path]
    files: list[Path] = []
    for folder, _dirs, names in os.walk(path):
        files.extend(Path(folder) / name for name in names if not name.endswith(".spec.ts"))
    return files


def web_build_problem(workspace: Path | None = None) -> str | None:
    """Why the web build cannot be served as it is, or None when it is current.

    The build is missing when its index.html is, and out of date when a source file
    (WEB_BUILD_SOURCES) changed after it was written: after a `git pull`, or an edit.
    Without apps/web in the checkout there is nothing to build.
    """
    root = workspace if workspace is not None else REPO_ROOT
    if not (root / "apps" / "web").is_dir():
        return None
    index = root / WEB_BUILD_ROOT / "index.html"
    if not index.is_file():
        return f"{index.relative_to(root).as_posix()} is missing"
    built = index.stat().st_mtime
    for source in WEB_BUILD_SOURCES:
        for file in _source_files(root / source):
            if file.stat().st_mtime > built:
                return f"the web build is older than {file.relative_to(root).as_posix()}"
    return None


def prepare_web_build(
    selected: list[tuple[str, dict[str, Any]]],
    skip_build: bool,
) -> int:
    """Build the web app once when a selected service serves it (`web_build: true`).

    The gateway serves the build in the default mode, so a non-developer gets the app at
    http://127.0.0.1:3000/ without a separate step. The build runs only when it is
    missing or older than its sources; with --skip-build a stale or missing build only
    warns (the gateway then serves what is there, or the API only). Returns the exit
    code to abort with (0 = go on).
    """
    if not any(spec.get("web_build") for _name, spec in selected):
        return 0
    problem = web_build_problem()
    if problem is None:
        info(f"web app: the build in {WEB_BUILD_ROOT.as_posix()} is up to date")
        return 0
    if skip_build:
        warn(f"--skip-build: {problem}; the gateway serves what is there, or the API only")
        return 0

    pnpm = resolve_pnpm()
    if pnpm is None:
        err(f"web app: cannot build: {_PNPM_MISSING_HINT}")
        return 1
    cmd = [*pnpm, "--filter", WEB_PACKAGE, "run", "build"]
    info(f"web app: {problem}; building: {' '.join(cmd)}")
    # Inherited stdio: the build streams its own progress to this console.
    rc = stream_run(cmd, cwd=REPO_ROOT)
    if rc != 0:
        err(f"web app: the build failed (rc={rc}); nothing is started")
        return rc
    info("web app: build done")
    return 0


def _resolve_config_path(explicit: str | None, profile_id: str) -> Path:
    """Pick the service inventory: explicit --config, else per-profile, else shared.

    A machine's inventory differs wholesale rather than by a few values (a serving
    machine runs every service, an ingest machine one or two), so profiles get their
    own file instead of an overlay.
    """
    if explicit:
        return Path(explicit)
    if profile_id:
        per_profile = REPO_ROOT / "tools" / f"run-all.{profile_id}.yaml"
        if per_profile.is_file():
            return per_profile
        info(f"no tools/run-all.{profile_id}.yaml; using {DEFAULT_CONFIG.name}")
    return DEFAULT_CONFIG


def apply_data_layout() -> list[str]:
    """Read POLDER_DATA_DIR and paths.modelsDir; point HF_HOME at the models; say what changed.

    Sets MODELS_DIR. Every child inherits os.environ, so POLDER_DATA_DIR reaches each service
    as it is, and HF_HOME (unless the environment already names one) sends the Hugging Face
    cache to <models>/huggingface, where download-models.py put the snapshots. In a checkout
    without paths.modelsDir this changes nothing and returns no lines. With POLDER_DATA_DIR
    the data directory and its folders are created owner-only; a config or models folder
    other users could write to is warned about (never refused).

    Raises:
        ValueError: POLDER_DATA_DIR is relative, or paths.modelsDir is not usable.
    """
    global MODELS_DIR
    data = data_dir()
    MODELS_DIR = configured_models_dir()
    lines: list[str] = []
    if data is not None:
        ensure_data_dir()
        lines.append(f"data directory: {data} (POLDER_DATA_DIR)")
    if MODELS_DIR is not None:
        os.environ.setdefault("HF_HOME", str(MODELS_DIR / "huggingface"))
        lines.append(f"models: {MODELS_DIR} (HF_HOME={os.environ['HF_HOME']})")
    for folder in (config_dir(), MODELS_DIR):
        for problem in private_dir_problems(folder) if folder is not None else []:
            warn(problem)
    return lines


def recorded_profile_id(detect: Callable[[], Any] | None = None) -> str:
    """`--profile auto`: the profile tools/setup.py recorded in state.json for this computer.

    The recorded profile always applies: when the hardware changed since it was chosen,
    run-all says so and keeps it (it never switches on its own). Raises ProfileError when
    nothing is recorded yet.
    """
    path = state_file()
    state = read_profile_state(path)
    if state is None:
        raise ProfileError(
            f"--profile auto: no profile recorded in {path}. Run "
            "`python3 tools/setup.py --profile auto` once, or pass --profile <id>."
        )
    if detect is None:
        from polder_sdk.hardware import detect_hardware

        detect = detect_hardware
    warning = check_recorded_profile(state.profile_id, detect(), state)
    if warning:
        warn(warning)
    info(f"profile {state.profile_id} from {path} (--profile auto)")
    return state.profile_id


def profile_mismatch_warning(cli_profile: str, machine_profile: str) -> str | None:
    """Warning text when --profile differs from the machine's POLDER_PROFILE."""
    if cli_profile and machine_profile and cli_profile != machine_profile:
        return (
            f"--profile {cli_profile} differs from the machine profile {machine_profile} "
            f"({ENV_PROFILE}); --profile wins for this run"
        )
    return None


def main() -> int:
    global ACTIVE_PROFILE

    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument(
        "--profile",
        default="",
        help=(
            "machine profile ("
            + ", ".join(available_profiles() or ["none found"])
            + "). Selects tools/run-all.<profile>.yaml when it exists and sets "
            f"{ENV_PROFILE} for every child, so each component applies its overlay from "
            f"profiles/<profile>.yaml. Without this flag an already set {ENV_PROFILE} applies. "
            f"`{AUTO_PROFILE}` uses the profile tools/setup.py recorded for this computer in "
            "state.json."
        ),
    )
    parser.add_argument(
        "--config",
        default="",
        help=f"explicit service inventory (default: {DEFAULT_CONFIG} or the per-profile file)",
    )
    parser.add_argument(
        "--only",
        default="",
        help="comma-separated allowlist of service names to start",
    )
    parser.add_argument(
        "--skip",
        default="",
        help="comma-separated denylist of service names to suppress",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="print the inventory and exit; does not start anything",
    )
    parser.add_argument(
        "--env-file",
        default=str(DEFAULT_ENV_FILE),
        help=(
            "KEY=VALUE file loaded into the environment before services start "
            f"(default: {DEFAULT_ENV_FILE}, gitignored). Variables already set in the "
            "shell are never overwritten."
        ),
    )
    parser.add_argument(
        "--no-env-file",
        action="store_true",
        help="do not load the .env file; rely on the shell environment only",
    )
    parser.add_argument(
        "--allow-network-bootstrap",
        action="store_true",
        help=(
            "set HF_HUB_OFFLINE=0 for every service for THIS run only, so a service may "
            "fetch a missing Hugging Face model once. Re-run without the flag afterwards "
            "for the offline default."
        ),
    )
    parser.add_argument(
        "--bootstrap",
        action="store_true",
        help=(
            "run `python tools/setup.py` first (workspace dependencies, llama.cpp, models) "
            "before launching services. Without this flag, missing prerequisites are only "
            "reported as a hint."
        ),
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--dev",
        action="store_true",
        help=(
            "development mode: apply each service's `dev:` overrides (the `ng serve` dev "
            "server with live reload on :4200; no web build)"
        ),
    )
    modes.add_argument(
        "--prod",
        action="store_true",
        help=(
            "production mode: apply each service's `prod:` overrides (the built API with "
            "POLDER_MODE=prod) after one `pnpm build` at the repository root"
        ),
    )
    parser.add_argument(
        "--skip-build",
        action="store_true",
        help=(
            "use the existing build output: no web build in the default mode, no "
            "`pnpm build` with --prod"
        ),
    )
    parser.add_argument(
        "--shutdown-grace",
        type=float,
        default=DEFAULT_SHUTDOWN_GRACE_S,
        metavar="SECONDS",
        help=(
            "after Ctrl+C, how long services may take to shut down on their own "
            f"before they are killed (default: {DEFAULT_SHUTDOWN_GRACE_S:.0f})"
        ),
    )
    parser.add_argument(
        "--log-dir",
        default="",
        metavar="DIR",
        help=(
            "also write all output to a daily file <dir>/<prefix>-YYYY-MM-DD.log with an "
            "ISO timestamp per line (prefix, retention and maximum size from the "
            "`logging:` block). Wins over logging.dir; ${VAR} is expanded. With a log "
            "file, warnings and errors go to stdout instead of stderr."
        ),
    )
    args = parser.parse_args()

    machine_profile = os.environ.get(ENV_PROFILE, "").strip()
    profile_id = (args.profile or machine_profile).strip()
    if profile_id == AUTO_PROFILE:
        try:
            profile_id = recorded_profile_id()
        except (ProfileError, ValueError) as exc:
            err(str(exc))
            return 1
    cli_profile = profile_id if (args.profile or "").strip() else ""
    mismatch = profile_mismatch_warning(
        cli_profile, "" if machine_profile == AUTO_PROFILE else machine_profile
    )
    if mismatch:
        warn(mismatch)

    if profile_id:
        try:
            ACTIVE_PROFILE = load_profile(profile_id)
        except ProfileError as exc:
            err(str(exc))
            return 1
        # Exported so every child inherits it: this single assignment is how one
        # flag reaches every component's config loader.
        os.environ[ENV_PROFILE] = profile_id
        try:
            profile_gpu_layers(ACTIVE_PROFILE)
        except ValueError as exc:
            err(str(exc))
            return 1
    for line in summary_lines(ACTIVE_PROFILE):
        info(line)

    config_path = _resolve_config_path(args.config, profile_id)
    if not config_path.is_file():
        err(f"{config_path} not found")
        return 1
    info(f"service inventory: {config_path.name}")

    if not args.no_env_file:
        env_file = Path(args.env_file)
        if env_file.is_file():
            load_env_file(env_file)

    # After the .env file, which may set POLDER_DATA_DIR itself.
    try:
        for line in apply_data_layout():
            info(line)
    except ValueError as exc:
        err(str(exc))
        return 1

    mode = "prod" if args.prod else "dev" if args.dev else ""
    if args.skip_build and args.dev:
        warn("--skip-build has no effect together with --dev; ignored")

    try:
        services = apply_mode_overrides(load_services(config_path), mode)
    except ValueError as exc:
        err(str(exc))
        return 1

    if args.list:
        return cmd_list(services, mode=mode, profile=ACTIVE_PROFILE)

    try:
        logging_config = load_logging_config(config_path, DEFAULT_CONFIG)
    except ValueError as exc:
        err(str(exc))
        return 1
    sink = start_file_log(
        args.log_dir,
        logging_config,
        f"run-all started (pid={os.getpid()}, profile={profile_id or '-'}, "
        f"mode={mode or 'default'}, inventory={config_path.name})",
        fallback=logs_dir("run-all"),
    )
    enable_crash_diagnostics(sink)

    only_set = {s.strip() for s in args.only.split(",") if s.strip()} or None
    skip_set = {s.strip() for s in args.skip.split(",") if s.strip()}

    if only_set is not None:
        unknown = only_set - set(services)
        if unknown:
            err(f"unknown service(s) in --only: {', '.join(sorted(unknown))}")
            return 1
    unknown_skip = skip_set - set(services)
    if unknown_skip:
        warn(f"unknown service(s) in --skip ignored: {', '.join(sorted(unknown_skip))}")

    selected = filter_services(services, only_set, skip_set)

    try:
        for _name, _spec in selected:
            parse_restart_policy(_name, _spec)
            service_roles(_name, _spec)
            if _spec.get("type") == "llama-server":
                try:
                    llama_settings(_spec, ACTIVE_PROFILE)
                except ValueError as exc:
                    raise ValueError(f"{_name}: {exc}") from exc
    except ValueError as exc:
        err(f"{config_path.name}: {exc}")
        return 1

    # Before the prerequisite check: a service this machine's role does not run needs
    # no binary or model here, so its absence is no hint worth printing.
    if selected:
        selected = skip_for_role(selected, ACTIVE_PROFILE)
        if not selected:
            info("every selected service was skipped; nothing to start")
            return 0

    if args.allow_network_bootstrap:
        # One-shot escape hatch for the offline default. Only the in-memory spec
        # changes; the YAML stays canonical. An explicit "0" instead of removing the
        # variable: the entry points pin the offline default with
        # os.environ.setdefault("HF_HUB_OFFLINE", "1"), which an absent variable
        # cannot override and an explicit "0" can.
        warn(
            "--allow-network-bootstrap: setting HF_HUB_OFFLINE=0 for this run. "
            "Re-run without the flag once the model caches are warm."
        )
        for _name, _spec in selected:
            env_block = _spec.get("env")
            if not isinstance(env_block, dict):
                env_block = {}
                _spec["env"] = env_block
            env_block["HF_HUB_OFFLINE"] = "0"

    if args.bootstrap:
        info("--bootstrap: running tools/setup.py before launching services")
        rc = subprocess.run([sys.executable, str(REPO_ROOT / "tools" / "setup.py")]).returncode
        if rc != 0:
            err(f"bootstrap failed (rc={rc}); not starting services")
            return rc
    else:
        missing = _missing_prereqs(selected)
        if missing:
            warn("missing prerequisites detected:")
            for item in missing:
                warn(f"  - {item}")
            warn(
                "run `python tools/setup.py` once, or re-run this command with "
                "--bootstrap to provision automatically."
            )

    if args.prod:
        problem = check_prod_proxy_config(selected)
        if problem:
            err(f"--prod: {problem}")
            return 1
        rc = prepare_prod_build(selected, skip_build=args.skip_build)
        if rc != 0:
            return rc
    else:
        # The full `pnpm build` of --prod includes the web app; otherwise build it alone.
        rc = prepare_web_build(selected, skip_build=args.skip_build)
        if rc != 0:
            return rc

    return run(selected, shutdown_grace_s=args.shutdown_grace)


def entrypoint() -> int:
    """main() with crash capture and the closing line of the daily log."""
    sys.excepthook = _excepthook
    threading.excepthook = _thread_excepthook
    rc = 1
    try:
        rc = main()
        return rc
    except Exception as exc:
        if _log_sink is None:
            raise  # console only: Python's own traceback
        note_stop_reason(f"crash ({type(exc).__name__})")
        log_exception(type(exc), exc, exc.__traceback__)
        return 1
    finally:
        if _log_sink is not None:
            info(f"run-all stopped ({_stop_reason or f'done, rc={rc}'})")


if __name__ == "__main__":
    raise SystemExit(entrypoint())
