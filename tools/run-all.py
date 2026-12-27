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

Without a console, stop through the control channel (ADR 0015): run-all listens on a
free loopback port and writes the port and a random token to run.json next to
state.json (owner-only). `polder stop` (packages/launcher) uses it; so do
`polder status` and `polder index`. Such a stop asks the services to shut down one by
one, the last of the inventory first, and kills what still runs after the grace
period. `polder start` runs run-all with --detached, without a console.

Setup mode (#48): with `--profile auto` and no profile recorded yet, run-all starts only
the services with `setup: true` (the gateway, which serves the setup wizard). The wizard
reaches run-all through the gateway, the only service that gets the channel's address and
token (POLDER_CONTROL_URL, POLDER_CONTROL_TOKEN): allow-listed setup jobs (/jobs, see
tools/setup_jobs.py) record the profile, and /reload then stops every service but the
gateway and starts the whole selection for the recorded profile. Once set up, a model job is
taken only for the recorded profile while its models are missing (an update gave it another
model, #422); run-all then reloads by itself once the job succeeded.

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

    # Check ports, prerequisites and configuration of what would start, as JSON
    # (what `polder start` and `polder doctor` read); starts nothing:
    python tools/run-all.py --preflight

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
import http.client
import importlib.util
import itertools
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlparse

# Shared bootstrap plumbing lives in stdlib-only sibling modules, so these imports
# never fail on a missing third-party package. `tools/` is always sys.path[0] when
# this script runs as `python tools/run-all.py`.
import diagnostics
import llama_install
import model_pin
from bootstrap_helpers import (
    ENV_UV_BIN,
    needs_shell,
    node_lts_major,
    parse_env_file,
    pinned_pnpm,
    resolve_pnpm,
    resolve_uv,
    stream_run,
    venv_python,
)
from log_sink import DailyFileSink, SinkConfig
from win_supervision import (
    enable_kill_on_close_job,
    install_console_event_logger,
    send_console_ctrl_c,
)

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

import agent_discovery  # noqa: E402 - imports PyYAML, importable only from here
import setup_jobs  # noqa: E402 - imports polder_sdk, importable only from here
from control_channel import (  # noqa: E402 - imports polder_sdk, importable only from here
    ENV_CONTROL_TOKEN,
    ENV_CONTROL_URL,
    ControlChannel,
    ParentWatch,
    StopReport,
    parent_alive_check,
    stop_in_order,
)
from polder_sdk.bundle import console_script, detect_bundle, runner_args  # noqa: E402
from polder_sdk.env import resolve_env_refs  # noqa: E402
from polder_sdk.leftovers import current_boot, find_leftovers  # noqa: E402
from polder_sdk.llama_key import KeyFileError, key_file, read_key  # noqa: E402
from polder_sdk.net import ENV_LLAMA_API_KEY, without_llama_arg_env  # noqa: E402
from polder_sdk.paths import (  # noqa: E402
    DataDirError,
    config_dir,
    config_file_for,
    data_dir,
    ensure_data_dir,
    ensure_private_dir,
    index_state_file,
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
    ENV_ROOT,
    VALID_ROLES,
    Profile,
    ProfileError,
    available_profiles,
    check_recorded_profile,
    load_profile,
    read_profile_state,
    setup_command,
    setup_invocation,
    state_file,
    summary_lines,
)
from polder_sdk.runfile import (  # noqa: E402
    RunFileError,
    RunGroup,
    RunInfo,
    read_run_file,
    remove_run_file,
    run_file,
    supervisor_reachable,
    valid_nonce,
    write_run_file,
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

# Appended to NO_PROXY/no_proxy in every child's environment. Traffic between the services
# carries document text and must never go to a proxy from the environment. The platform's own
# clients already ignore proxies (httpx trust_env=False, urllib ProxyHandler({})); this covers
# any other client a service or tool uses.
LOOPBACK_NO_PROXY = ("127.0.0.1", "localhost", "::1")

# The API key of this run's llama-servers (#53). Without one, llama-server answers every web page
# in the browser (it reflects any Origin with credentials and does not check the Host header), so
# a page could use the local models and read their paths from /props. run-all creates one random
# key per run (llama_api_key()), or takes the key of the installed inference tiers when there is
# one: a child has one key variable for every llama-server on this computer (ADR 0026). It hands
# the key to the children through their environment only:
# argv is in run-all's log and in every process list. It is never logged. The llama-server
# children get it as LLAMA_SERVER_KEY_ENV, the `uv` children (agents, Python services, index
# runs) as ENV_LLAMA_API_KEY, which the SDK's inference and embedding clients send to a loopback
# server only. The owner-only run.json holds it next to the control token, so a program started
# outside run-all (a pipeline in a second terminal) finds it there. A restart or a reload keeps
# the key of the run.
LLAMA_SERVER_KEY_ENV = "LLAMA_API_KEY"
# Added to every llama-server's argv before `extra_args` (so an operator can turn them back on
# there): no /slots monitoring endpoint (it shows the prompts being processed), no web UI, and
# no CORS credentials (llama-server then stops reflecting the request's Origin).
LLAMA_SERVER_HARDENING_ARGS = ("--no-slots", "--no-ui", "--no-cors-credentials")
# llama-server flags whose value is a secret; run-all's "starting" line shows `<redacted>`.
_SECRET_ARG_FLAGS = ("--api-key",)
# The bearer token of the document-tools service (#120). Without one, any local process could
# upload files to it and read the results. run-all creates one random token per run
# (document_tools_token()) and hands it, through the environment only, to the services whose
# spec has `document_tools_token: true` (in the shipped inventory: document-tools itself and the
# API gateway, which sends it). It is never logged, never on argv, and not in run.json: no program
# outside the run needs it. A restart or a reload keeps the token of the run.
ENV_DOCUMENT_TOOLS_TOKEN = "POLDER_DOCUMENT_TOOLS_TOKEN"
# The bearer token of the filesystem agent's /projects routes. Without one, any local process
# could create and change projects there. Handled like the document-tools token: one random
# token per run (projects_token()), through the environment only, to the services whose spec has
# `projects_token: true` (in the shipped inventory: the filesystem agent and the API gateway,
# which sends it). Never logged, never on argv, not in run.json; a restart or a reload keeps it.
ENV_FILESYSTEM_PROJECTS_TOKEN = "POLDER_FILESYSTEM_PROJECTS_TOKEN"
# The gateway (`gateway: true`) gets the absolute path of this run's own Python here: on
# Windows it runs `<python> -I -m polder_sdk.winacl read|write|replace <file>` to check and write
# its admin token file in-process, instead of starting PowerShell (#453). Not a secret, but
# run-owned: Polder.cmd sets it for the launcher, and an inherited value would reach every child.
ENV_POLDER_PYTHON = "POLDER_PYTHON"
# Variables run-all sets for each run itself; main() drops inherited ones and the .env file
# cannot set them.
RUN_OWNED_ENV = frozenset(
    {
        ENV_CONTROL_URL,
        ENV_CONTROL_TOKEN,
        ENV_LLAMA_API_KEY,
        ENV_DOCUMENT_TOOLS_TOKEN,
        ENV_FILESYSTEM_PROJECTS_TOKEN,
        ENV_POLDER_PYTHON,
    }
)
_llama_key_lock = threading.Lock()
_llama_key = ""
_document_tools_token_lock = threading.Lock()
_document_tools_token = ""
_projects_token_lock = threading.Lock()
_projects_token = ""

# After Ctrl+C a service gets this long to finish its own shutdown before it is
# killed: uvicorn drains requests and runs its lifespan shutdown, and SQLite
# checkpoints and removes its -wal/-shm files only when the last connection closes.
# A kill skips all of that and leaves the WAL next to the database.
DEFAULT_SHUTDOWN_GRACE_S = 20.0

# A stop without a console (control channel, parent exit, SIGTERM) asks the services one
# by one, the last of the inventory first; each gets this long to exit before the next one
# is asked. Every service is asked within the grace period.
DEFAULT_STOP_STEP_S = 5.0

# Exit code of run-all when a port a service needs is already taken (--detached).
EXIT_PORTS_BUSY = 3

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
# --detached: nobody reads the console (polder start sends it to run-all.console.log). Once the
# daily log is open nothing more goes there, and before that, or while the log is paused, at most
# CONSOLE_CAP_BYTES, so the console file stays small and holds no service output.
CONSOLE_CAP_BYTES = 1_000_000
_console_detached = False
_console_bytes = 0


def set_detached_console(detached: bool) -> None:
    """Quiet, capped console output for --detached (see CONSOLE_CAP_BYTES)."""
    global _console_detached, _console_bytes
    with _print_lock:
        _console_detached, _console_bytes = detached, 0


def emit(text: str, *, is_error: bool = False) -> None:
    """The single output path of run-all: console, plus the daily log if any.

    Without a sink, warnings and errors go to stderr as usual. With an active sink
    everything goes to stdout and the file, so the caller's stderr redirect only
    catches real start-up crashes; a sink that paused after an I/O error hands
    errors back to stderr.
    """
    global _console_bytes
    with _print_lock:
        sink = _log_sink
        if sink is not None and sink.active:
            stream = sys.stdout
        else:
            stream = sys.stderr if is_error else sys.stdout
        shown = text
        if _console_timestamps:
            shown = f"{datetime.now().astimezone().isoformat(timespec='seconds')} {text}"
        if not _console_detached:
            print(shown, file=stream, flush=True)
        elif not (sink is not None and sink.active) and _console_bytes < CONSOLE_CAP_BYTES:
            _console_bytes += len(shown.encode("utf-8", "replace")) + 1
            print(shown, file=stream, flush=True)
            if _console_bytes >= CONSOLE_CAP_BYTES:
                print("[run-all] console output capped; see the daily log", file=stream, flush=True)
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

    The variables run-all hands out itself for this run (RUN_OWNED_ENV: the control
    channel's address and token, the llama-server key, the document-tools and projects tokens,
    and the gateway's POLDER_PYTHON)
    are never taken from the file: a stale value there would otherwise reach every child.

    NO_PROXY, in any spelling, is the exception to "the shell wins" (#103): run-all has
    already set NO_PROXY and no_proxy (the shell's entries, then the loopback names), so the
    file's entries are merged in instead, in order and without duplicates.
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
    no_proxy_keys: list[str] = []
    ignored = sorted(key for key in pairs if key in RUN_OWNED_ENV)
    if ignored:
        warn(f"{path.name}: ignoring {', '.join(ignored)}: run-all sets it for each run")
    for key, value in pairs.items():
        if key in RUN_OWNED_ENV:
            continue
        if key.upper() == "NO_PROXY":  # any spelling: urllib reads them case-insensitively
            no_proxy_keys.append(key)
            continue
        if key in os.environ:
            skipped_keys.append(key)
            continue
        os.environ[key] = value
        added_keys.append(key)
    if no_proxy_keys:
        merge_no_proxy([pairs[key] for key in no_proxy_keys])
    info(
        f"loaded {len(added_keys)} env var(s) from {path} "
        f"({len(skipped_keys)} already set in shell)"
    )
    if added_keys:
        info(f"  added keys: {', '.join(sorted(added_keys))}")
    if no_proxy_keys:
        info(f"  merged with the loopback entries: {', '.join(no_proxy_keys)}")
    if skipped_keys:
        info(f"  shell-already-set: {', '.join(sorted(skipped_keys))}")
    return len(added_keys)


def merge_no_proxy(values: list[str]) -> None:
    """Add the comma-separated entries in ``values`` to NO_PROXY/no_proxy in ``os.environ``.

    The existing entries come first and keep their order; new entries follow without
    duplicates, and the loopback names stay (with_loopback_no_proxy). Only the spellings
    with_loopback_no_proxy returns are written: on Windows, where the names are one variable,
    that is NO_PROXY alone.
    """
    env = dict(os.environ)
    upper = env.get("NO_PROXY") or ""
    lower = env.pop("no_proxy", None) or ""
    env["NO_PROXY"] = ",".join([upper, lower, *values])
    merged = with_loopback_no_proxy(env)
    for name in ("NO_PROXY", "no_proxy"):
        if name in merged:
            os.environ[name] = merged[name]


# ---------------------------------------------------------------------------
# Binary resolution
# ---------------------------------------------------------------------------


@dataclass
class ResolvedCommand:
    cmd: list[str]
    cwd: Path
    env: dict[str, str]
    # The variable under which the child gets this run's llama-server API key (see
    # llama_api_key()); "" = none. Added when the child starts, so the key stays out of `env`.
    llama_key_env: str = ""
    # The variable under which the child gets this run's document-tools token (see
    # document_tools_token()); "" = none. Set by resolve_command() for a spec with
    # `document_tools_token: true`, and likewise added only when the child starts.
    document_tools_token_env: str = ""
    # Likewise for this run's projects token (see projects_token()), for a spec with
    # `projects_token: true`.
    projects_token_env: str = ""
    # The variable under which the child gets this Python's absolute path (ENV_POLDER_PYTHON);
    # "" = none. Set by resolve_command() for the gateway (`gateway: true`), added at the start.
    python_env: str = ""
    # The id of an agent that is not built in: the child then gets only the variables
    # agent_env_allowed lets through, plus `env` (child_env). "" = run-all's whole environment.
    agent_env: str = ""
    # Run by Service.start() before every start after the first: the first follows the
    # resolution that already did the same check. llama-server uses it to check its model against
    # the pin again at a crash restart (#382). Raises ValueError or OSError to refuse the start.
    before_restart: Callable[[], None] | None = field(default=None, compare=False, repr=False)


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


def _active_llama_server(install_root: Path) -> tuple[Path, str] | None:
    """The server recorded in <install_root>/active.json and its backend; None without a record.

    A record that exists but cannot be used is an error, not a reason to fall back:
    a stale record must not silently start another binary. The record is untrusted
    (#69): `dir` and `server` must stay inside the install root and name llama-server,
    checked by tools/llama_install.py as setup-llama.py does.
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
    try:
        path = llama_install.checked_server(install_root, directory, server, str(record_path))
    except llama_install.ActiveRecordError as exc:
        raise FileNotFoundError(f"{exc}; {hint}") from exc
    backend = record.get("backend")
    return path, backend if isinstance(backend, str) else ""


def _llama_builds() -> tuple[str, list[tuple[str, str, str]]]:
    """`version` and the (os, arch, backend) of each asset in tools/llama.yaml, in file order.

    ("", []) when llama.yaml is missing or unreadable.
    """
    try:
        raw = yaml.safe_load((REPO_ROOT / "tools" / "llama.yaml").read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return "", []
    if not isinstance(raw, dict):
        return "", []
    assets: list[tuple[str, str, str]] = []
    for item in raw.get("assets") or []:
        if isinstance(item, dict):
            os_name, arch, backend = (
                str(item.get(key, "")).strip().lower() for key in ("os", "arch", "backend")
            )
            assets.append((os_name, arch, backend))
    return str(raw.get("version") or "").strip(), assets


# Warnings find_llama_server gave already: it runs for the preflight and for every llama-server.
_LLAMA_WARNED: set[str] = set()


def _warn_once(message: str) -> None:
    if message not in _LLAMA_WARNED:
        _LLAMA_WARNED.add(message)
        warn(message)


def _profile_llama_build(
    install_root: Path, profile: Profile, backend: str
) -> tuple[Path | None, str]:
    """The install for the profile's `llama.backend`, else None and why it is missing.

    The reason is "" when nothing is missing: the platform has no separate build for `cpu`
    (macOS on Apple Silicon only ships Metal, which also runs on the CPU), or the platform
    is unknown. A damaged install of that backend, or a folder setup-llama.py did not make
    (no marker, or one for another version or backend), raises FileNotFoundError. A build
    installed with --allow-unpinned is used with a warning, as tools/setup.py does.
    """
    version, assets = _llama_builds()
    try:
        os_name, arch = llama_install.detect_platform()
    except llama_install.LlamaInstallError:
        return None, ""
    listed = {b for o, a, b in assets if (o, a) == (os_name, arch)}
    install = f"`python tools/setup-llama.py --backend {backend}`"
    if backend not in listed:
        if backend == llama_install.CPU_BACKEND:
            return None, ""
        return None, (
            f"profile '{profile.id}' asks for the llama.cpp backend '{backend}', which "
            f"tools/llama.yaml lists no build of for {os_name}/{arch}"
        )
    try:
        build = llama_install.install_for_backend(install_root, version, os_name, arch, backend)
    except llama_install.LlamaInstallError as exc:
        raise FileNotFoundError(f"{exc}; re-run {install}") from exc
    if build is not None:
        if not build.pinned:
            _warn_once(
                f"the '{backend}' build of llama.cpp in {build.server.parent} was installed "
                "with --allow-unpinned: its SHA256 was never checked against a pin"
            )
        return build.server, ""
    return None, (
        f"profile '{profile.id}' asks for the '{backend}' build of llama.cpp {version}, which "
        f"is not installed in {install_root}; run {install}"
    )


def find_llama_server() -> Path:
    """Locate the llama.cpp server binary.

    Order (first hit wins):

    1. the active profile's `llama.dir`: a build OUTSIDE the repository, for example
       a GPU build installed elsewhere;
    2. the install for the active profile's `llama.backend` in
       `<install_dir>/<version>-<os>-<arch>-<backend>/` (a bundle ships cpu and vulkan
       side by side; #78);
    3. the install recorded in `<install_dir>/active.json` by tools/setup-llama.py;
    4. `<install_dir>/current/llama-server[.exe]` (the symlink setup-llama.py keeps on
       Linux and macOS);
    5. `llama-server` on PATH.

    Steps 3 to 5 warn when the profile asked for a backend that is not installed.

    A damaged or foreign install or an unsafe active.json is an error, never a reason to
    go on.
    """
    binary_name = "llama-server.exe" if IS_WINDOWS else "llama-server"

    wanted = ""
    if ACTIVE_PROFILE is not None:
        llama_block = ACTIVE_PROFILE.runtime.get("llama") or {}
        configured = llama_block.get("dir", "")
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
        wanted = str(llama_block.get("backend") or "").strip().lower()

    install_root = llama_install_root()
    missing = ""
    if ACTIVE_PROFILE is not None and wanted:
        build, missing = _profile_llama_build(install_root, ACTIVE_PROFILE, wanted)
        if build is not None:
            return build
    active = _active_llama_server(install_root)
    if active is not None:
        path, backend = active
        if missing and backend != wanted:
            _warn_once(
                f"{missing}. Using the {backend or 'unnamed'} build active.json records: {path}"
            )
        return path
    current = install_root / "current" / binary_name
    if current.is_file():
        if missing:
            _warn_once(f"{missing}. Using {current}")
        return current
    on_path = shutil.which("llama-server")
    if on_path:
        if missing:
            _warn_once(f"{missing}. Using llama-server on PATH: {on_path}")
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
    block is required, and with it set the gateway itself speaks HTTPS. Sign-in
    (identity.keycloak.enabled) is required too: the anonymous single-user
    identity must never be reachable from the network.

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

    tls_section = api.get("tls")
    tls = tls_section if isinstance(tls_section, dict) else {}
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

    # The proxy puts the gateway on the network. Without sign-in the gateway runs the
    # anonymous single-user identity, where every visitor could act as any user.
    keycloak = load_section("identity", config_path).get("keycloak")
    enabled = keycloak.get("enabled") if isinstance(keycloak, dict) else None
    if not (enabled is True or str(enabled).strip().lower() == "true"):
        raise ValueError(
            f"{config_path}: identity.keycloak.enabled is not true; the proxy puts the gateway "
            "on the network, and without sign-in anyone who reaches api.publicUrl could act as "
            "any user. Enable Keycloak sign-in (identity.keycloak) or run without the proxy"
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


def _pnpm_missing_hint() -> str:
    major = node_lts_major(REPO_ROOT)
    fnm_use = f"fnm use {major}" if major else "fnm use"
    return (
        "pnpm not found on PATH. If Node is managed by fnm or nvm, activate it first (for "
        f"example `{fnm_use}`); then `npm install -g {pinned_pnpm()}`, or on Node.js 22 and 24 "
        f"`corepack enable`; or run `{setup_invocation(IS_WINDOWS)} --only node`"
    )


# ---------------------------------------------------------------------------
# Service types: one handler per `type:` in run-all.yaml
# ---------------------------------------------------------------------------
#
# Each type supplies three functions: resolve (spec -> argv, cwd, env), describe (the
# --list column) and prereqs (a cheap pre-flight that only stats files and PATH). A new
# type is one more entry in SERVICE_TYPES. Agents: see add_agent_services, which applies their
# manifests (agents/*/agent.yaml) to this inventory.


def _service_cwd(spec: dict[str, Any]) -> Path:
    return REPO_ROOT / spec["cwd"] if spec.get("cwd") else REPO_ROOT


def _str_args(spec: dict[str, Any], key: str = "args") -> list[str]:
    return [str(arg) for arg in (spec.get(key) or [])]


def _resolve_uv(name: str, spec: dict[str, Any]) -> ResolvedCommand:
    command = str(spec.get("command") or "").strip()
    if not command:
        raise ValueError(f"{name}: type 'uv' needs a `command` (a workspace entry point)")
    target = str(spec.get(SCRIPT_TARGET) or "").strip()
    detection = detect_bundle(REPO_ROOT)
    if detection.bundle is not None:
        # A bundle (bundle.json) has no uv: its packages are installed into the bundled
        # Python, which runs this script, and the runner calls the entry point there. For a
        # command taken from an agent's manifest the runner also checks its target.
        cmd = [sys.executable, *runner_args(command, _str_args(spec), target=target or None)]
        return ResolvedCommand(
            cmd=cmd,
            cwd=_service_cwd(spec),
            env=spec.get("env") or {},
            llama_key_env=ENV_LLAMA_API_KEY,
        )
    if target:
        # A command taken from an agent's manifest: the script add_agent_services found in the
        # workspace venv, by its absolute path, never a name `uv run` looks up elsewhere.
        return ResolvedCommand(
            cmd=[str(venv_script(command)), *_str_args(spec)],
            cwd=_service_cwd(spec),
            env=spec.get("env") or {},
            llama_key_env=ENV_LLAMA_API_KEY,
        )
    uv = resolve_uv()
    if uv is None:
        problem = f"; {detection.problem}" if detection.problem else ""
        raise FileNotFoundError(f"{name}: {_uv_missing_hint()}{problem}")
    # --no-sync: run in the existing workspace venv; never install or download at runtime.
    cmd = [*uv, "run", "--no-sync", command, *_str_args(spec)]
    return ResolvedCommand(
        cmd=cmd, cwd=_service_cwd(spec), env=spec.get("env") or {}, llama_key_env=ENV_LLAMA_API_KEY
    )


def _describe_uv(spec: dict[str, Any]) -> str:
    target = str(spec.get(SCRIPT_TARGET) or "")
    if target:
        return " ".join([str(spec.get("command", "?")), *_str_args(spec), f"({target})"])
    return " ".join(["uv run", str(spec.get("command", "?")), *_str_args(spec)])


def _uv_prereqs(name: str, spec: dict[str, Any]) -> list[str]:
    detection = detect_bundle(REPO_ROOT)
    if detection.bundle is not None:
        command = str(spec.get("command") or "").strip()
        if command and console_script(command) is None:
            return [
                f"{command} is not installed in the bundled Python ({sys.executable}); "
                "the bundle is incomplete: install Polder again"
            ]
        return []
    if spec.get(SCRIPT_TARGET):
        script = venv_script(str(spec.get("command") or "").strip())
        if not script.is_file():
            return [f"{script} missing: run `uv sync --all-packages` at the repository root"]
        return []
    if resolve_uv() is None:
        return [_uv_missing_hint(), *([detection.problem] if detection.problem else [])]
    if not venv_python(REPO_ROOT).is_file():
        return [f"{WORKSPACE_VENV} missing: run `uv sync --all-packages` at the repository root"]
    return []


def _resolve_pnpm(name: str, spec: dict[str, Any]) -> ResolvedCommand:
    script = str(spec.get("script") or "").strip()
    if not script:
        raise ValueError(f"{name}: type 'pnpm' needs a `script`")
    detection = detect_bundle(REPO_ROOT)
    if detection.bundle is not None:
        # A bundle has no pnpm and no sources: whatever the script, the bundled node runs the
        # app's build (`node dist/main.js` from its folder, as `pnpm start` would).
        package = str(spec.get("filter") or "")
        app = detection.bundle.node_app(package) if package else None
        node = detection.bundle.node
        if node is None:
            raise FileNotFoundError(f"{name}: the bundle has no Node.js runtime")
        if app is None:
            raise FileNotFoundError(
                f"{name}: the bundle has no built {package or 'root script'} to run"
            )
        return ResolvedCommand(
            cmd=[str(node), str(app.main)], cwd=app.dir, env=spec.get("env") or {}
        )
    pnpm = resolve_pnpm()
    if pnpm is None:
        problem = f"; {detection.problem}" if detection.problem else ""
        raise FileNotFoundError(f"{name}: {_pnpm_missing_hint()}{problem}")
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
    detection = detect_bundle(REPO_ROOT)
    if detection.bundle is not None:
        package = str(spec.get("filter") or "")
        app = detection.bundle.node_app(package) if package else None
        node = detection.bundle.node
        missing: list[str] = []
        if node is None or not node.is_file():
            where = f" ({node} is missing)" if node is not None else ""
            missing.append(f"the bundle has no Node.js runtime{where}: install Polder again")
        if app is None:
            missing.append(f"{name}: the bundle has no built {package or 'root script'} to run")
        elif not app.main.is_file():
            missing.append(f"{app.main} is missing: install Polder again")
        return missing
    if resolve_pnpm() is None:
        return [_pnpm_missing_hint(), *([detection.problem] if detection.problem else [])]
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


# The spellings llama-server (b13581) accepts for the slot count and the unified KV cache.
_PARALLEL_FLAGS = ("-np", "--parallel")
_KV_UNIFIED_ON = ("-kvu", "--kv-unified")
_KV_UNIFIED_OFF = ("-no-kvu", "--no-kv-unified")
_KV_PER_SLOT_FLAG = "--kv-unified-per-slot"
#: What llama-server (b13581) does without `--parallel`: 4 slots over one unified KV cache.
LLAMA_AUTO_SLOTS = 4
#: llama.cpp rounds the context of one slot up to a multiple of this when the cache is split.
_LLAMA_CTX_PAD = 256


def profile_parallel(profile: Profile | None) -> int | None:
    """The profile's `llama.parallel` (slots of the inference server), or None when unset.

    Raises ValueError for anything other than a whole number >= 1.
    """
    if profile is None:
        return None
    block = profile.runtime.get("llama") or {}
    value = block.get("parallel") if isinstance(block, dict) else None
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(
            f"profile '{profile.id}': llama.parallel must be a whole number >= 1, not {value!r}"
        )
    return value


def parallel_args(spec: dict[str, Any], profile: Profile | None) -> list[str]:
    """`--parallel <n>` from the profile's `llama.parallel`, for the inference server only.

    Only a service that takes its model from the profile (`from_profile`, the inference server)
    gets it: the embedding server keeps llama.cpp's own slots. Empty when the profile sets no
    value, or when the service's `extra_args` already pass -np or --parallel.
    """
    slots = profile_parallel(profile)
    if slots is None or not spec.get("from_profile"):
        return []
    with_value = tuple(f"{flag}=" for flag in _PARALLEL_FLAGS)
    for arg in _str_args(spec, "extra_args"):
        if arg in _PARALLEL_FLAGS or arg.startswith(with_value):
            return []
    return ["--parallel", str(slots)]


@dataclass(frozen=True)
class SlotLayout:
    """How llama-server splits its context over its slots, read from its argv (#464).

    Mirrors llama.cpp b13581: without `--parallel` the server runs 4 slots over one unified KV
    cache, so one answer may use the whole context but concurrent answers share it. When the
    cache runs full the server pauses the newest request and recomputes it later
    (`--kv-unified-preempt`, on by default) instead of failing the running answers. With
    `--parallel N` the cache is split (unless `--kv-unified`): every slot gets its own ctx/N
    tokens, rounded up to a multiple of 256.
    """

    slots: int
    unified: bool
    auto: bool  # no --parallel: llama.cpp's default
    ctx_size: int | None  # None: from the model (no -c)
    per_slot: int | None  # the most one answer (prompt + output) can use; None when unknown

    def describe(self) -> str:
        if self.ctx_size is None:
            return f"{self.slots} slots, context from the model"
        if self.unified and self.slots > 1:
            return (
                f"{self.slots} slots share one {self.ctx_size}-token context "
                f"(up to {self.per_slot} per answer)"
            )
        return f"{self.slots} slot{'s' if self.slots != 1 else ''} x {self.per_slot} tokens"


def _flag_value(argv: Sequence[str], flags: Sequence[str]) -> str | None:
    """The value of the last of ``flags`` in ``argv`` (`-c 8192` or `-c=8192`), or None."""
    found: str | None = None
    for i, arg in enumerate(argv):
        if arg in flags and i + 1 < len(argv):
            found = argv[i + 1]
        else:
            for flag in flags:
                if arg.startswith(f"{flag}="):
                    found = arg[len(flag) + 1 :]
    return found


def _int_or_none(text: str | None) -> int | None:
    try:
        return int(text) if text is not None else None
    except ValueError:
        return None


def slot_layout(argv: Sequence[str]) -> SlotLayout:
    """The slots and the context per slot a llama-server with ``argv`` runs with."""
    ctx = _int_or_none(_flag_value(argv, _CTX_FLAGS))
    if ctx is not None and ctx <= 0:  # -c 0: from the model
        ctx = None
    parallel = _int_or_none(_flag_value(argv, _PARALLEL_FLAGS))
    auto = parallel is None or parallel < 0
    if auto:
        slots, unified = LLAMA_AUTO_SLOTS, True
    else:
        assert parallel is not None
        slots = max(1, parallel)
        unified = False
        for arg in argv:  # the last of the two spellings wins, as in llama.cpp's parser
            if arg in _KV_UNIFIED_ON:
                unified = True
            elif arg in _KV_UNIFIED_OFF:
                unified = False
    per_slot: int | None = None
    if ctx is not None:
        per_slot = ctx if unified else -(-(ctx // slots) // _LLAMA_CTX_PAD) * _LLAMA_CTX_PAD
        cap = _int_or_none(_flag_value(argv, (_KV_PER_SLOT_FLAG,)))
        if cap is not None and cap > 0:
            per_slot = min(per_slot, cap)
    return SlotLayout(slots=slots, unified=unified, auto=auto, ctx_size=ctx, per_slot=per_slot)


def slot_budget_warning(name: str, layout: SlotLayout, profile: Profile | None) -> str:
    """A warning when one answer of fusion's budget does not fit one slot, else ``""``.

    Fusion budgets a prompt of `fusion.context_budget_tokens` plus an answer of
    `fusion.max_tokens` (both from the profile); one slot must hold both. Only checked when
    the profile sets both values.
    """
    if profile is None or layout.per_slot is None:
        return ""
    block = profile.runtime.get("fusion") or {}
    budget = block.get("context_budget_tokens") if isinstance(block, dict) else None
    answer = block.get("max_tokens") if isinstance(block, dict) else None
    if not isinstance(budget, int) or not isinstance(answer, int):
        return ""
    if budget + answer <= layout.per_slot:
        return ""
    return (
        f"{name}: one slot holds {layout.per_slot} tokens ({layout.describe()}), less than "
        f"fusion's prompt budget plus answer ({budget} + {answer}); long answers will fail. "
        "Raise inference.ctx_size or lower llama.parallel"
    )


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

    Raises ValueError when the inventory cannot be read, there is no such entry, or it is not
    a single GGUF file.
    """
    inventory = inventory or MODELS_INVENTORY
    try:
        raw = yaml.safe_load(inventory.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"cannot read {inventory.name} to find model {name!r}: {exc}") from exc
    models = raw.get("models") if isinstance(raw, dict) else None
    if not isinstance(models, list):
        raise ValueError(
            f"cannot read {inventory.name} to find model {name!r}: it has no `models:` list"
        )
    for entry in models:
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
        raise FileNotFoundError(f"{name}: model not found at {model}: {_models_missing_hint()}")
    verify_model_pin(name, settings.model, model)
    cmd = [
        str(bin_path),
        "--model",
        str(model),
        "--host",
        "127.0.0.1",
        "--port",
        str(spec["port"]),
        *LLAMA_SERVER_HARDENING_ARGS,
        *ctx_size_args(spec, settings.ctx_size),
        *parallel_args(spec, ACTIVE_PROFILE),
        *_str_args(spec, "extra_args"),
        *gpu_layer_args(spec, ACTIVE_PROFILE),
    ]
    if spec.get("from_profile"):
        layout = slot_layout(cmd)
        info(f"{name}: {layout.describe()}")
        problem = slot_budget_warning(name, layout, ACTIVE_PROFILE)
        if problem:
            _warn_once(problem)
    # The API key goes through the environment (LLAMA_API_KEY), never argv. An `--api-key` or
    # `--api-key-file` in extra_args adds keys of the operator's own: llama-server accepts those
    # and this one (b13581), so they cannot lock the platform's own services out.
    return ResolvedCommand(
        cmd=cmd,
        cwd=REPO_ROOT,
        env=spec.get("env") or {},
        llama_key_env=LLAMA_SERVER_KEY_ENV,
        before_restart=lambda: verify_model_pin(name, settings.model, model),
    )


def verify_model_pin(name: str, model: str, path: Path, inventory: Path | None = None) -> None:
    """Refuse a model that does not match its tools/models.yaml pin (#311).

    Refused (ValueError): the file does not match, cannot be read, the inventory cannot be read,
    or its entry has no `sha256` (like `download-models.py verify`). A model no entry covers (an
    operator's own file) starts with a warning. A full hash runs only when the stamp beside the
    model is missing or differs (see tools/model_pin.py).
    """
    inventory = inventory or MODELS_INVENTORY
    try:
        raw = yaml.safe_load(inventory.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise model_pin.ModelPinError(
            f"{name}: cannot read {inventory.name} to verify {model}: {exc}"
        ) from exc
    found, pin = model_pin.find_pin(raw, path, model_file)
    if not found:
        _warn_once(f"{name}: {model} is not in tools/models.yaml; it is not verified")
        return
    if pin is None:
        raise model_pin.ModelPinError(
            f"{name}: {model} has no sha256 pin in tools/models.yaml; "
            "pin it (download-models.py pin) or remove the entry"
        )
    if not model_pin.stamp_path(path).is_file():
        info(f"{name}: verifying {path.name} against its pin (this can take a while)")
    try:
        outcome = model_pin.verify_model(path, pin)
    except model_pin.ModelPinError as exc:
        # The same class: a mismatch stays recognizable for Service.start.
        raise type(exc)(f"{name}: {exc}") from exc
    if outcome == "hashed-unstamped":
        warn(
            f"{name}: could not write the verification stamp beside {path.name}; "
            "the model is hashed again at every start"
        )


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
    if spec.get("from_profile"):
        try:
            slots = parallel_args(spec, ACTIVE_PROFILE)
        except ValueError:
            return f"{text}  [llama.parallel invalid]"
        layout = slot_layout([*ctx, *slots, *_str_args(spec, "extra_args")])
        text += f"  [{layout.describe()}]"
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
        missing.append(f"model missing ({model}): {_models_missing_hint()}")
    return missing


def _models_missing_hint() -> str:
    """How to get a missing model: the setup wizard in a bundle, the download tool otherwise.

    A bundle ships no uv and no ``tools/download-models.py`` command line for users; its setup
    wizard installs the models (a download or a model pack).
    """
    if detect_bundle(REPO_ROOT).bundle is not None:
        return "finish the setup in the browser; it installs the models"
    return "run `python tools/download-models.py download`"


def _resolve_ollama(name: str, spec: dict[str, Any]) -> ResolvedCommand:
    # Binary resolution lives here so the YAML only says what to run: `ollama <args>`,
    # default `serve`. Bind it to loopback with OLLAMA_HOST in the spec's env.
    ollama = resolve_ollama()
    if ollama is None:
        raise FileNotFoundError(f"{name}: {_ollama_missing_hint()}")
    cmd = [ollama, *(_str_args(spec) or ["serve"])]
    # OLLAMA_NO_CLOUD by default, so an inventory or a dev:/prod: block whose env: replaces the
    # shipped one still keeps Ollama from contacting ollama.com; an explicit value wins.
    env = {"OLLAMA_NO_CLOUD": "1", **(spec.get("env") or {})}
    return ResolvedCommand(cmd=cmd, cwd=REPO_ROOT, env=env)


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
    """Translate a YAML spec into a concrete subprocess argv + cwd + env.

    A spec with `document_tools_token: true` gets this run's document-tools token when it starts
    (ResolvedCommand.document_tools_token_env), and one with `projects_token: true` this run's
    projects token (ResolvedCommand.projects_token_env), whatever its type. The gateway
    (`gateway: true`) gets this Python's absolute path as POLDER_PYTHON (#453). A service of an
    agent that is not built in (`agent:`) gets an allowlisted environment and no llama-server
    key, and may not ask for either token.
    """
    spec_type = spec.get("type")
    handler = SERVICE_TYPES.get(str(spec_type))
    if handler is None:
        known = ", ".join(SERVICE_TYPES)
        raise ValueError(f"{name}: unknown service type {spec_type!r} (known: {known})")
    wants_token = spec.get("document_tools_token", False)
    if not isinstance(wants_token, bool):
        raise ValueError(f"{name}: document_tools_token must be true or false, not {wants_token!r}")
    wants_projects_token = spec.get("projects_token", False)
    if not isinstance(wants_projects_token, bool):
        raise ValueError(
            f"{name}: projects_token must be true or false, not {wants_projects_token!r}"
        )
    agent = spec.get("agent")
    restricted = isinstance(agent, str) and agent not in agent_discovery.BUILTIN_AGENT_IDS
    if restricted and (wants_token or wants_projects_token):
        raise ValueError(
            f"{name}: document_tools_token and projects_token are for the built-in agents only, "
            f"not the {agent} agent"
        )
    resolved = handler.resolve(name, spec)
    if restricted:
        # ADR 0025 gives an agent that is not built in no inference: no llama-server key.
        resolved = replace(resolved, agent_env=str(agent), llama_key_env="")
    if wants_token:
        resolved = replace(resolved, document_tools_token_env=ENV_DOCUMENT_TOOLS_TOKEN)
    if wants_projects_token:
        resolved = replace(resolved, projects_token_env=ENV_FILESYSTEM_PROJECTS_TOKEN)
    if spec.get("gateway") is True:
        resolved = replace(resolved, python_env=ENV_POLDER_PYTHON)
    return resolved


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


def _installed_llama_key() -> str:
    """The key of the installed inference tiers (ADR 0026), ``""`` without a usable one."""
    try:
        return read_key(key_file(root=REPO_ROOT))
    except KeyFileError as exc:
        warn(
            f"the installed inference tiers have an API key Polder cannot use: {exc}. "
            "Requests to them will be refused (401); see docs/deployment.md"
        )
        return ""


def llama_api_key() -> str:
    """This run's llama-server API key: the installed inference tiers' key when there is one,
    else random (``secrets.token_urlsafe(32)``). Looked up or made once.

    Every llama-server and every `uv` child of the run gets the same key, after a restart and
    a reload too. Never log it.
    """
    global _llama_key
    with _llama_key_lock:
        if not _llama_key:
            _llama_key = _installed_llama_key() or secrets.token_urlsafe(32)
            remember_secret(_llama_key)
        return _llama_key


def document_tools_token() -> str:
    """This run's document-tools token: random (``secrets.token_urlsafe(32)``), made once.

    Every child whose spec has `document_tools_token: true` gets the same token, after a restart
    and a reload too. Never log it.
    """
    global _document_tools_token
    with _document_tools_token_lock:
        if not _document_tools_token:
            _document_tools_token = secrets.token_urlsafe(32)
            remember_secret(_document_tools_token)
        return _document_tools_token


def projects_token() -> str:
    """This run's projects token: random (``secrets.token_urlsafe(32)``), made once.

    Every child whose spec has `projects_token: true` gets the same token, after a restart and a
    reload too. Never log it.
    """
    global _projects_token
    with _projects_token_lock:
        if not _projects_token:
            _projects_token = secrets.token_urlsafe(32)
            remember_secret(_projects_token)
        return _projects_token


def loggable_cmd(cmd: list[str]) -> str:
    """``cmd`` as one line for the log, with the value of a secret flag (`--api-key`) hidden."""
    parts: list[str] = []
    hide_next = False
    for part in (str(c) for c in cmd):
        if hide_next:
            parts.append("<redacted>")
            hide_next = False
            continue
        flag, sep, _value = part.partition("=")
        if flag in _SECRET_ARG_FLAGS:
            if sep:
                part = f"{flag}=<redacted>"
            else:
                hide_next = True
        parts.append(part)
    return " ".join(parts)


def child_env(resolved: ResolvedCommand) -> dict[str, str]:
    """The environment a child starts with: run-all's own, the service's `env`, the loopback
    names in NO_PROXY, this run's llama-server API key under ``resolved.llama_key_env``, this
    run's document-tools token under ``resolved.document_tools_token_env``, and this run's
    projects token under ``resolved.projects_token_env``, and this Python's absolute path under
    ``resolved.python_env`` (all last, so a service's `env` cannot replace them). The path is
    absolute but not resolved: a virtual environment's python is a link whose target lacks
    polder_sdk. For an agent that is not built in (``resolved.agent_env``) run-all's own
    environment is first narrowed to what agent_env_allowed lets through. A llama-server
    (``resolved.llama_key_env`` is LLAMA_SERVER_KEY_ENV) ignores the ``LLAMA_ARG_*`` variables of
    run-all's own environment, which would change how it runs; the ones in the service's `env`
    still reach it."""
    inherited: dict[str, str] = dict(os.environ)
    if resolved.llama_key_env == LLAMA_SERVER_KEY_ENV:
        inherited = without_llama_arg_env(inherited)
    if resolved.agent_env:
        inherited = {
            key: value
            for key, value in inherited.items()
            if agent_env_allowed(key, resolved.agent_env)
        }
    env = {**inherited, **resolved.env}
    if resolved.python_env and sys.executable:
        env[resolved.python_env] = os.path.abspath(sys.executable)
    if resolved.llama_key_env:
        env[resolved.llama_key_env] = llama_api_key()
    if resolved.document_tools_token_env:
        env[resolved.document_tools_token_env] = document_tools_token()
    if resolved.projects_token_env:
        env[resolved.projects_token_env] = projects_token()
    return with_loopback_no_proxy(env)


def with_loopback_no_proxy(env: dict[str, str]) -> dict[str, str]:
    """A copy of ``env`` whose NO_PROXY and no_proxy also name the loopback addresses.

    Existing entries of either variable are kept, in order and without duplicates; the
    names in LOOPBACK_NO_PROXY are appended when missing. Both spellings are set, since
    clients differ in which one they read; on Windows, where variable names are not case
    sensitive, only NO_PROXY.
    """
    entries: list[str] = []
    for key in ("NO_PROXY", "no_proxy"):
        for item in str(env.get(key) or "").split(","):
            item = item.strip()
            if item and item not in entries:
                entries.append(item)
    entries += [name for name in LOOPBACK_NO_PROXY if name not in entries]
    out = dict(env)
    out["NO_PROXY"] = ",".join(entries)
    if IS_WINDOWS:
        out.pop("no_proxy", None)
    else:
        out["no_proxy"] = out["NO_PROXY"]
    return out


# GET /status `last_error`: the last line a service printed that is shaped like an error, redacted
# as the diagnostics report redacts a log line. A line that merely mentions an error does not
# count, and neither does a continuation line (it starts with whitespace: a stack frame, an
# echoed input) except Node's `[cause]: Error:`.
_ERROR_SHAPE = re.compile(
    # A level marker, also after a `[time]` stamp: ERROR:, CRITICAL: (Python logging, uvicorn),
    # FATAL, pino-pretty's `ERROR (pid)`.
    r"^(?:\[[^\]]*\]\s*)?(?:ERROR|FATAL|CRITICAL)\b"
    r"|\blevel=(?:error|fatal|critical)\b"
    # An exception: `Error:`, `ValueError:`, `pydantic_core.ValidationError:`.
    r"|^[\w.]*(?:Error|Exception)\b:"
    r"|^\[Nest\]\s.*\s(?:ERROR|FATAL)\b"
)
_CAUSE_LINE = re.compile(r"^\s*\[cause\]: [\w.]*(?:Error|Exception):")
_STACK_FRAME = re.compile(r"^\s*(?:at\s|File \")")
_ANSI_SEQUENCE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
LAST_ERROR_MAX_CHARS = 500
# The values of this run's own secrets (the llama-server key, the control-channel token, the
# document-tools and projects tokens): masked in `last_error` whatever the shape they appear in.
# A frozenset that is replaced, never changed in place, so a pump thread can iterate it safely.
_run_secrets: frozenset[str] = frozenset()


def remember_secret(value: str) -> None:
    """Mask ``value`` in every `last_error` from now on."""
    global _run_secrets
    if value:
        _run_secrets = _run_secrets | {value}


def mask_run_secrets(text: str) -> str:
    """``text`` with each value :func:`remember_secret` was given replaced by `<redacted>`."""
    secrets = _run_secrets
    for value in sorted(secrets, key=len, reverse=True):
        text = text.replace(value, "<redacted>")
    return text


def error_line(line: str) -> str:
    """``line`` without its ANSI colors when it is shaped like an error, else ""."""
    text = _ANSI_SEQUENCE.sub("", line).rstrip()
    if _CAUSE_LINE.match(text):
        return text.strip()
    if not text or text[0].isspace() or _STACK_FRAME.match(text):
        return ""
    return text if _ERROR_SHAPE.search(text) else ""


def last_error_redactor() -> diagnostics.Redactor:
    """A redactor for this machine: its home folder, account names, checkout, data folder."""
    try:
        data = data_dir()
    except ValueError:  # a relative POLDER_DATA_DIR, which run-all refuses elsewhere
        data = None
    return diagnostics.make_redactor(os.environ, REPO_ROOT, data)


class Service:
    """One running child process plus its output-streaming thread."""

    def __init__(
        self,
        name: str,
        resolved: ResolvedCommand,
        policy: RestartPolicy | None = None,
        clock: Callable[[], float] = time.monotonic,
        new_group: bool = False,
    ) -> None:
        self.name = name
        self.resolved = resolved
        # --detached: the service runs in a process group of its own, so a clean stop can
        # reach the whole service (uv and its Python, pnpm and its node) without a console.
        self.new_group = new_group
        self.proc: subprocess.Popen[str] | None = None
        self.reader: threading.Thread | None = None
        self.clock = clock
        # Monotonic time of the last start; None = never started.
        self.started_at: float | None = None
        # The last error line, redacted; "" when there is none. A restart keeps it (marked as
        # from the previous start) until the new process prints an error of its own, or until
        # the service answers. Every start is a new generation, so a pump still reading an
        # earlier process cannot set it.
        self.last_error = ""
        self._generation = 0
        self._error_generation = 0
        self._error_lock = threading.Lock()
        self._redactor: diagnostics.Redactor | None = None
        # False until the first start: the resolution just before it did the checks that
        # `resolved.before_restart` repeats at every later start.
        self._started_before = False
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
        if self._started_before and self.resolved.before_restart is not None:
            try:
                self.resolved.before_restart()
            except (OSError, ValueError) as exc:
                # A model that does not match its pin stays wrong: no backoff, no hashing it
                # again every time. Anything else (a file that cannot be read now) is retried.
                permanent = isinstance(exc, model_pin.ModelPinMismatch)
                tail = " and stays down" if permanent else ""
                message = f"{exc} ({self.name} is not restarted{tail})"
                err(message)
                self._note_refusal(message)
                if permanent:
                    self.gave_up = True
                self.proc = None
                return False
        self._started_before = True
        full_env = child_env(self.resolved)
        info(f"starting {self.name}: {loggable_cmd(self.resolved.cmd)}")
        # shell=False everywhere: argv is already a list. On Windows a `.cmd` shim
        # (pnpm.cmd) needs shell=True, so that case is handled explicitly.
        use_shell = needs_shell(self.resolved.cmd)
        self.shell_wrapped = use_shell
        with self._error_lock:
            self._generation += 1
        self.started_at = self.clock()
        group: dict[str, Any] = {}
        if self.new_group:
            if IS_WINDOWS:
                # The group receives CTRL_BREAK on a stop (see request_clean_stop).
                group["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined,unused-ignore]
            else:
                group["process_group"] = 0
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
                **group,
            )
        except OSError as exc:
            err(f"{self.name}: failed to start: {exc}")
            self.proc = None
            return False
        # Every (re)start gets its own pump thread; the old one ends when the
        # previous child's stdout closes.
        self.reader = threading.Thread(
            target=self._pump,
            args=(self.proc, self._generation),
            name=f"{self.name}-pump",
            daemon=True,
        )
        self.reader.start()
        return True

    def _pump(self, proc: subprocess.Popen[str], generation: int) -> None:
        assert proc.stdout is not None
        prefix = f"[{self.name}] "
        for line in proc.stdout:
            stripped = line.rstrip("\r\n")
            if not stripped:
                continue
            emit(f"{prefix}{stripped}")
            if generation == self._generation:
                self._note_error(stripped, generation)
        # Child closed stdout: the process has probably exited.

    def _note_error(self, line: str, generation: int) -> None:
        """Keep ``line`` as the last error when it is one; redacted before it is stored."""
        text = error_line(line)
        if not text:
            return
        shown = self._redacted(text)
        with self._error_lock:
            if generation == self._generation:
                self.last_error = shown
                self._error_generation = generation

    def _redacted(self, text: str) -> str:
        if self._redactor is None:
            self._redactor = last_error_redactor()
        # Cut first: some redaction patterns are slow on a very long line, and this runs on the
        # pump thread, which must keep draining the child's pipe.
        text = mask_run_secrets(text)[: 2 * LAST_ERROR_MAX_CHARS]
        return diagnostics.withhold_or_redact(text, self._redactor, LAST_ERROR_MAX_CHARS)

    def _note_refusal(self, message: str) -> None:
        """Keep why a restart was refused as the last error of a new generation, not a stale one."""
        shown = self._redacted(message)
        with self._error_lock:
            self._generation += 1
            self.last_error = shown
            self._error_generation = self._generation

    def last_error_report(self) -> tuple[str, bool]:
        """``last_error``, and whether a process before the current one printed it."""
        with self._error_lock:
            previous = bool(self.last_error) and self._error_generation != self._generation
            return self.last_error, previous

    def answered(self) -> None:
        """The service answers: an error of an earlier start no longer applies."""
        with self._error_lock:
            if self._error_generation != self._generation:
                self.last_error = ""

    @property
    def up_s(self) -> float | None:
        """Seconds since the last start; None before the first."""
        if self.started_at is None:
            return None
        return round(max(0.0, self.clock() - self.started_at), 1)

    def stop(self, timeout_s: float = 8.0) -> str:
        """Terminate the child and wait; "" (not running), "stopped" or "killed"."""
        if self.proc is None:
            return ""
        if self.proc.poll() is not None:
            return ""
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
            return "killed"
        return "stopped"

    def request_clean_stop(self) -> None:
        """Ask the service to shut down cleanly, without a console (the stop protocol, step 2).

        In its own process group (--detached): SIGTERM to the group on Linux and macOS, and
        CTRL_BREAK to the group on Windows; uvicorn treats both like Ctrl+C. Sharing run-all's
        group (a console run): SIGTERM to the child on Linux and macOS, which uv and pnpm pass
        on. On Windows such a child cannot be reached alone: the console stop sends Ctrl+C to
        the whole console instead (see SupervisorControl.request_stop), and this falls back to
        TerminateProcess.
        """
        proc = self.proc
        if proc is None or proc.poll() is not None:
            return
        info(f"asking {self.name} to stop (pid={proc.pid})")
        if IS_WINDOWS:
            if self.new_group:
                proc.send_signal(signal.CTRL_BREAK_EVENT)  # type: ignore[attr-defined,unused-ignore]
            else:
                proc.terminate()
        elif self.new_group:
            os.killpg(proc.pid, signal.SIGTERM)  # type: ignore[attr-defined,unused-ignore]
        else:
            proc.send_signal(signal.SIGTERM)

    def hard_stop(self) -> None:
        """Kill the service (the stop protocol, step 4): its whole process group on POSIX.

        On Windows the child is terminated; whatever it started dies with run-all's
        kill-on-close job object when run-all exits.
        """
        proc = self.proc
        if proc is None or proc.poll() is not None:
            return
        warn(f"{self.name}: still running after the grace period; killing it (pid={proc.pid})")
        if self.new_group and not IS_WINDOWS:
            os.killpg(proc.pid, signal.SIGKILL)  # type: ignore[attr-defined,unused-ignore]
        else:
            proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5)

    def sweep_group(self) -> None:
        """Kill what is left in the service's own process group (POSIX, --detached).

        A service whose main process exited can leave a child behind (a node process under
        pnpm) that keeps holding the port. On Windows the job object does this when run-all
        exits.
        """
        if self.proc is None or not self.new_group or IS_WINDOWS:
            return
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self.proc.pid, signal.SIGKILL)  # type: ignore[attr-defined,unused-ignore]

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
# Agents from their manifests (ADR 0025: agents/<id>/agent.yaml)
# ---------------------------------------------------------------------------
#
# A service with `agent: <id>` belongs to that agent. Its manifest fills in what the entry does
# not set (type, command, port, requires_config, config_env), and when the gateway would skip
# the manifest (agent_discovery.admit_agents: a linked or OneDrive-managed folder, a bad id, and
# for an agent that is not built in every other rule of the gateway) run-all skips the service
# with the same reason instead of starting an agent nobody queries. The shipped entries of the
# built-in agents keep their keys: other tools read them as they are (tools/diagnostics.py,
# tools/build-bundle.py), and tests pin them to the manifests.
#
# An agent that is not a built-in one and has no service entry gets one from its manifest, but
# starts only with `agents.<id>.enabled: true` in polder.yaml (or POLDER_AGENTS_<ID>_ENABLED),
# the gateway's rule: a manifest cannot enable itself. A polder.yaml that cannot be read keeps
# every such agent off. Its command is the one console script, installed in the Python that
# will run it, whose target is the manifest's `entrypoints.server`: in a checkout run-all runs
# that script by its absolute path in the workspace venv, in a bundle the runner checks the
# target (`polder_sdk.bundle run --target`). Such an agent gets an allowlisted environment
# (agent_env_allowed), and no llama-server key: ADR 0025 gives third-party agents no inference.

#: Internal key: why an agent's service does not start (set by add_agent_services).
MANIFEST_SKIP = "_manifest_skip"
#: Internal key: the entry point (`module:function`) the service's console script must run. Set
#: when the command came from the manifest; _resolve_uv then runs the script without `uv run`.
SCRIPT_TARGET = "_script_target"
#: The service name of an agent without an entry of its own: `<id>-agent`, as the built-ins.
AGENT_SERVICE_SUFFIX = "-agent"
_ENTRYPOINT_RE = re.compile(r"[A-Za-z_][\w.]*:[A-Za-z_][\w.]*", re.ASCII)
#: A console script name run-all runs: a plain file name, never a path or an option.
_SCRIPT_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*", re.ASCII)


def _pyvenv_version(venv: Path) -> str:
    """``MAJOR.MINOR`` of the Python a venv was made with (its ``pyvenv.cfg``), or ""."""
    try:
        lines = (venv / "pyvenv.cfg").read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for line in lines:
        key, sep, value = line.partition("=")
        if sep and key.strip() in ("version_info", "version"):
            return ".".join(value.strip().split(".")[:2])
    return ""


def venv_site_packages(venv: Path) -> list[Path]:
    """The ``site-packages`` folder of the venv ``venv``; empty when there is none."""
    if IS_WINDOWS:
        found = [venv / "Lib" / "site-packages"]
        return [path for path in found if path.is_dir()]
    found = sorted(path for path in venv.glob("lib/python3*/site-packages") if path.is_dir())
    if len(found) > 1:  # left over from an older Python: the one pyvenv.cfg names
        version = _pyvenv_version(venv)
        found = [
            path for path in found if path.parent.name in (f"python{version}", f"python{version}t")
        ]
    return found


def venv_script(name: str, venv: Path = WORKSPACE_VENV) -> Path:
    """Where the installer puts console script ``name`` in ``venv``."""
    if IS_WINDOWS:
        return venv / "Scripts" / f"{name}.exe"
    return venv / "bin" / name


def script_site_dirs(root: Path | None = None) -> list[Path]:
    """The package folders of the Python that runs an agent's console script.

    In a bundle that is this Python, the bundled one, which also runs the runner. In a checkout
    it is the workspace venv (``<root>/.venv``), whatever Python runs run-all.
    """
    root = REPO_ROOT if root is None else root
    if detect_bundle(root).bundle is not None:
        import sysconfig

        paths = sysconfig.get_paths()
        found = [Path(paths["purelib"]), Path(paths["platlib"])]
    else:
        found = venv_site_packages(root / ".venv")
    return list(dict.fromkeys(found))


def agent_console_script(target: str, site_dirs: list[Path]) -> tuple[str | None, str]:
    """The installed console script that runs ``target`` (``module:function``), or why none.

    Looked up only in the distributions installed in ``site_dirs`` (script_site_dirs), the
    environment that will run it. Exactly one console script may run ``target``, its name must
    be a plain file name, and no other installed package may provide a script of that name.
    """
    from importlib.metadata import distributions

    runs_target: set[str] = set()
    providers: dict[str, set[str]] = {}
    for dist in distributions(path=[str(folder) for folder in site_dirs]):
        dist_name = str(dist.metadata["Name"] or "")
        for found in dist.entry_points:
            if found.group != "console_scripts":
                continue
            providers.setdefault(found.name, set()).add(f"{dist_name} ({found.value.strip()})")
            if found.value.strip() == target:
                runs_target.add(found.name)
    where = ", ".join(str(folder) for folder in site_dirs) or "the environment that runs it"
    if not runs_target:
        return None, f"no console script installed in {where} runs {target}"
    if len(runs_target) > 1:
        return None, f"several console scripts run {target} ({', '.join(sorted(runs_target))})"
    [name] = runs_target
    if not _SCRIPT_NAME_RE.fullmatch(name):
        return None, f"the console script that runs {target} has no plain name: {name!r}"
    if len(providers[name]) > 1:
        return (
            None,
            f"several installed packages provide {name}: {', '.join(sorted(providers[name]))}",
        )
    return name, ""


def _manifest_fill(
    agent_id: str, manifest: dict[str, Any], spec: dict[str, Any], root: Path
) -> dict[str, Any]:
    """``spec`` with the keys it does not set taken from ``manifest``; MANIFEST_SKIP on a gap."""
    filled = dict(spec)
    where = f"agents/{agent_id}/{agent_discovery.MANIFEST_NAME}"
    filled.setdefault("type", "uv")
    if not str(filled.get("command") or "").strip() and filled["type"] == "uv":
        entrypoints = manifest.get("entrypoints")
        target = entrypoints.get("server") if isinstance(entrypoints, dict) else None
        if not isinstance(target, str) or not _ENTRYPOINT_RE.fullmatch(target.strip()):
            filled[MANIFEST_SKIP] = f"{where} names no entrypoints.server (module:function)"
            return filled
        target = target.strip()
        command, problem = agent_console_script(target, script_site_dirs(root))
        if command is None:
            filled[MANIFEST_SKIP] = (
                f"{problem} (entrypoints.server in {where}); install the agent's package once "
                "(`uv sync --all-packages` in a checkout)"
            )
            return filled
        filled["command"] = command
        filled[SCRIPT_TARGET] = target
    if filled.get("port") is None:
        port = agent_discovery.manifest_port(manifest)
        if port is None:
            filled[MANIFEST_SKIP] = f"{where} has no valid port"
            return filled
        filled["port"] = port
    filled.setdefault("requires_config", f"agents/{agent_id}/{agent_discovery.LOCAL_CONFIG_NAME}")
    # Only the agent's own variable: a manifest cannot make any variable count as its config.
    own_env = f"POLDER_{agent_discovery.env_id(agent_id)}_CONFIG"
    usable = agent_id in agent_discovery.BUILTIN_AGENT_IDS or agent_env_allowed(own_env, agent_id)
    if "config_env" not in filled and manifest.get("config_env") == own_env and usable:
        filled["config_env"] = own_env
    return filled


# The environment of an agent that is not built in (child_env): the operating system's basics,
# the Polder paths, its own namespace POLDER_<ID>_*, and the service's `env:`. Nothing else of
# run-all's environment: no llama-server key, no token or setting of the platform or a built-in
# agent, no credential the shell or .env holds for another program.
AGENT_OS_ENV = frozenset(
    {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "HOME",
        "USERPROFILE",
        "TEMP",
        "TMP",
        "TMPDIR",
        "LANG",
        "LANGUAGE",
    }
)
AGENT_POLDER_ENV = frozenset(
    {"POLDER_DATA_DIR", "POLDER_PROFILE", "POLDER_ROOT", "HF_HUB_OFFLINE", "NO_PROXY", "no_proxy"}
)
#: Namespaces of the platform: its configuration sections (polder.yaml, POLDER_<SECTION>_*) and
#: its other variables. A variable in one is no agent's, even when the agent's id puts it in its
#: namespace (an agent `llama` would otherwise get POLDER_LLAMA_API_KEY).
PLATFORM_ENV_NAMESPACES: tuple[str, ...] = (
    "ACCESS",
    "ADMIN",
    "AGENTS",
    "API",
    "ASSISTANT",
    "BRANDING",
    "CADDY",
    "CONFIG",
    "CONTROL",
    "DATA",
    "DEVICE",
    "DOCUMENT_TOOLS",
    "EMBED",
    "EMBEDDING",
    "EVAL",
    "FUSION",
    "IDENTITY",
    "INCOGNITO",
    "INFERENCE",
    "JOB",
    "KEYCLOAK",
    "LANGUAGE",
    "LLAMA",
    "MEDIA",
    "MODE",
    "MODELS",
    "OBSERVABILITY",
    "OLLAMA",
    "PATHS",
    "PERSISTENCE",
    "PRIVATE",
    "PROFILE",
    "PROFILES",
    "PROJECTS",
    "PUBLIC",
    "PYTHON",
    "RATE_LIMIT",
    "RERANK",
    "ROOT",
    "SESSION",
    "SETTINGS",
    "THREADS",
    "TLS",
    "UV",
    "WEB",
)
_SECRET_NAME = re.compile(r"TOKEN|SECRET|KEY|PASSWORD|CREDENTIAL")


def agent_env_allowed(name: str, agent_id: str) -> bool:
    """Whether an agent that is not built in gets run-all's variable ``name`` (see above).

    Its own namespace ``POLDER_<ID>_*`` holds its configuration (POLDER_<ID>_CONFIG) and the
    token its manifest names (``auth.token_env``). Left out of it: a built-in agent's namespace
    (an agent `filesystem-projects` would otherwise get POLDER_FILESYSTEM_PROJECTS_TOKEN), the
    platform's tokens, and a platform namespace that lies inside the agent's, or that holds a
    credential.
    """
    key = name.upper() if IS_WINDOWS else name
    if key in AGENT_OS_ENV or key.startswith("LC_") or key in AGENT_POLDER_ENV:
        return True
    own = f"POLDER_{agent_discovery.env_id(agent_id)}_"
    if not key.startswith(own) or key in agent_discovery.PLATFORM_TOKEN_ENVS:
        return False
    for builtin in agent_discovery.BUILTIN_AGENT_IDS:
        if key.startswith(f"POLDER_{agent_discovery.env_id(builtin)}_"):
            return False
    for namespace in PLATFORM_ENV_NAMESPACES:
        prefix = f"POLDER_{namespace}_"
        if key.startswith(prefix) and (prefix.startswith(own) or _SECRET_NAME.search(key)):
            return False
    return True


def _agent_of(spec: dict[str, Any]) -> str:
    """The agent a service entry runs: its `agent:`, else the folder of its `requires_config`."""
    agent_id = spec.get("agent")
    if agent_id is not None:
        return str(agent_id)
    required = Path(str(spec.get("requires_config") or ""))
    if len(required.parts) == 3 and required.parts[0] == "agents":
        return required.parts[1]
    return ""


def add_agent_services(
    services: dict[str, dict[str, Any]],
    root: Path | None = None,
    environ: Any = None,
    log: Callable[[str], None] = info,
) -> dict[str, dict[str, Any]]:
    """The inventory with the agents' manifests applied (see the comment above).

    Raises ValueError for an `agent:` value that is not a valid agent id.
    """
    root = REPO_ROOT if root is None else root
    env = os.environ if environ is None else environ
    found, skipped = agent_discovery.admit_agents(root)
    agents_dir = root / "agents"
    agents_config: dict[str, Any] | None = None
    config_problem = ""

    def enabled(agent_id: str) -> tuple[bool, str]:
        nonlocal agents_config, config_problem
        if agents_config is None:
            try:
                config_path = platform_config_path()
            except ValueError as exc:  # POLDER_CONFIG names a missing file
                config_path, problem = None, str(exc)
            else:
                problem = ""
            agents_config, read_problem = agent_discovery.read_agents_section(config_path)
            # Fail closed: without a readable polder.yaml no override turns such an agent on.
            config_problem = problem or read_problem
            if config_problem:
                warn(f"agents: {config_problem}; agents that are not built in stay off")
        return agent_discovery.agent_enabled(agent_id, agents_config, env, config_problem)

    def apply(spec: dict[str, Any], agent_id: str) -> dict[str, Any]:
        where = f"agents/{agent_id}"
        if agent_id in skipped:
            return {**spec, MANIFEST_SKIP: f"{where}: {skipped[agent_id]}"}
        manifest = agent_discovery.read_manifest(agents_dir / agent_id)
        if agent_id not in found or manifest is None:
            return {
                **spec,
                MANIFEST_SKIP: f"{where}/{agent_discovery.MANIFEST_NAME} does not exist",
            }
        if agent_id not in agent_discovery.BUILTIN_AGENT_IDS:
            on, why = enabled(agent_id)
            if not on:
                return {**spec, MANIFEST_SKIP: f"the {agent_id} agent is off: {why}"}
        return _manifest_fill(agent_id, manifest, spec, root)

    result: dict[str, dict[str, Any]] = {}
    covered: set[str] = set()
    for name, spec in services.items():
        if not isinstance(spec, dict) or spec.get("agent") is None:
            if isinstance(spec, dict):
                covered.add(_agent_of(spec))
            result[name] = spec
            continue
        agent_id = spec["agent"]
        if not isinstance(agent_id, str) or not re.fullmatch(
            agent_discovery.AGENT_ID_PATTERN, agent_id
        ):
            raise ValueError(f"{name}: `agent` must be an agent id, not {agent_id!r}")
        covered.add(agent_id)
        result[name] = apply(spec, agent_id)

    extra: dict[str, dict[str, Any]] = {}
    # The admitted agents, and the skipped folders with a valid id: enabling one of those says
    # why it does not start (its MANIFEST_SKIP) instead of nothing.
    others = [
        agent_id
        for agent_id in agent_discovery.registry_order(
            [*found, *(name for name in skipped if agent_discovery.is_agent_id(name))]
        )
        if agent_id not in covered and agent_id not in agent_discovery.BUILTIN_AGENT_IDS
    ]
    data = data_dir()
    if others and data is not None and agents_dir.resolve().is_relative_to(data.resolve()):
        # The gateway never reads manifests from the data directory, so nothing starts from it.
        warn(f"{agents_dir} is inside the data directory; agents that are not built in stay off")
        others = []
    for agent_id in others:
        name = f"{agent_id}{AGENT_SERVICE_SUFFIX}"
        if name in result or name in extra:
            warn(f"agents/{agent_id}: the inventory has a service {name} of its own; not started")
            continue
        on, why = enabled(agent_id)
        if not on:
            if agent_id in skipped:
                why = f"agents/{agent_id}: {skipped[agent_id]}"
            log(f"{name} not started: {why}")
            extra[name] = {"enabled": False, "agent": agent_id, "type": "uv"}
            continue
        agent_spec: dict[str, Any] = {
            "enabled": True,
            "agent": agent_id,
            "type": "uv",
            "env": {"HF_HUB_OFFLINE": "1"},
            "restart": "on-failure",
        }
        agent_spec = apply(agent_spec, agent_id)
        port = None if agent_spec.get(MANIFEST_SKIP) else service_port(agent_spec)
        clash = [
            other
            for other, other_spec in (*result.items(), *extra.items())
            if isinstance(other_spec, dict)
            and other_spec.get("enabled", True)
            and port is not None
            and service_port(other_spec) == port
        ]
        if clash:
            agent_spec[MANIFEST_SKIP] = (
                f"port {port} of agents/{agent_id}/{agent_discovery.MANIFEST_NAME} is the port "
                f"of {clash[0]}; give the agent a port of its own"
            )
        extra[name] = agent_spec
    if not extra:
        return result
    # Stop order is the reverse of the inventory: the new agents go before the gateway.
    names = list(result)
    gateway = next(
        (
            i
            for i, n in enumerate(names)
            if isinstance(result[n], dict) and result[n].get("gateway")
        ),
        len(names),
    )
    ordered = names[:gateway] + list(extra) + names[gateway:]
    merged = {**result, **extra}
    return {name: merged[name] for name in ordered}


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


_SHUTDOWN_KEYS = ("grace_s", "step_s")


@dataclass(frozen=True)
class ShutdownConfig:
    """The top-level `shutdown:` block: how long a stop may take."""

    grace_s: float = DEFAULT_SHUTDOWN_GRACE_S
    step_s: float = DEFAULT_STOP_STEP_S


def _seconds(source: str, key: str, value: object, minimum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or value < minimum:
        raise ValueError(f"{source}: shutdown.{key} must be a number >= {minimum:g}, not {value!r}")
    return float(value)


def parse_shutdown_config(raw: object, source: str) -> ShutdownConfig:
    """Validate a `shutdown:` block; absent keys keep their defaults."""
    if raw is None:
        return ShutdownConfig()
    if not isinstance(raw, dict):
        raise ValueError(f"{source}: `shutdown:` must be a mapping")
    unknown = sorted(set(raw) - set(_SHUTDOWN_KEYS))
    if unknown:
        raise ValueError(f"{source}: unknown key(s) in `shutdown:`: {', '.join(map(str, unknown))}")
    defaults = ShutdownConfig()
    return ShutdownConfig(
        grace_s=_seconds(source, "grace_s", raw.get("grace_s", defaults.grace_s), 1),
        step_s=_seconds(source, "step_s", raw.get("step_s", defaults.step_s), 0),
    )


def load_shutdown_config(config_path: Path, fallback: Path | None = None) -> ShutdownConfig:
    """`shutdown:` of the inventory in use, else of the shared run-all.yaml."""
    for path in (config_path, fallback):
        if path is None or not path.is_file():
            continue
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if isinstance(raw, dict) and "shutdown" in raw:
            return parse_shutdown_config(raw["shutdown"], path.name)
    return ShutdownConfig()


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


def _posix_port_owner(
    port: int,
    run: Callable[..., subprocess.CompletedProcess[str]],
    which: Callable[[str], str | None],
) -> str | None:
    lsof = which("lsof")
    if not lsof:
        return None
    out = run(
        [lsof, "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpc"],
        capture_output=True,
        text=True,
        timeout=3,
        check=False,
    ).stdout
    pid = name = ""
    for line in (out or "").splitlines():
        if line.startswith("p") and not pid:
            pid = line[1:]
        elif line.startswith("c") and not name:
            name = line[1:]
    return f"{name or '?'} (pid {pid})" if pid.isdigit() else None


# A listening socket in `netstat -ano` has no remote end; the state column is localized.
_NETSTAT_NO_PEER = ("0.0.0.0:0", "[::]:0", "*:*")


def _windows_port_owner(
    port: int,
    run: Callable[..., subprocess.CompletedProcess[str]],
    which: Callable[[str], str | None],
) -> str | None:
    # The console code page is not the locale's: undecodable bytes must not fail the lookup.
    out = run(
        ["netstat", "-ano", "-p", "TCP"],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=5,
        check=False,
    ).stdout
    pid = ""
    for line in (out or "").splitlines():
        parts = line.split()
        if (
            len(parts) >= 5
            and parts[0].upper() == "TCP"
            and parts[1].rsplit(":", 1)[-1] == str(port)
            and parts[2] in _NETSTAT_NO_PEER
        ):
            pid = parts[-1]
            break
    if not pid.isdigit():
        return None
    listing = run(
        ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=5,
        check=False,
    ).stdout
    first = (listing or "").strip().splitlines()[0] if (listing or "").strip() else ""
    name = first.split('","', 1)[0].strip('"') if first.startswith('"') else ""
    return f"{name or '?'} (pid {pid})"


def port_owner(
    port: int,
    *,
    windows: bool | None = None,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    which: Callable[[str], str | None] = shutil.which,
) -> str | None:
    """Name and pid of the process that listens on ``port``, when that is cheap to learn.

    `lsof` on Linux and macOS, `netstat -ano` and `tasklist` on Windows, each with a short
    timeout. None when the tool is missing, fails, or the owner belongs to another user.
    """
    lookup = _windows_port_owner if (IS_WINDOWS if windows is None else windows) else None
    try:
        if lookup is not None:
            return lookup(port, run, which)
        return _posix_port_owner(port, run, which)
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def busy_ports(
    services_to_run: list[tuple[str, dict[str, Any]]],
    listening: Callable[[str], bool] | None = None,
    owner: Callable[[int], str | None] | None = None,
) -> list[tuple[str, int, str | None]]:
    """(service, port, owner) for every service whose port already accepts connections."""
    probe = listening or is_listening
    who = owner or port_owner
    busy: list[tuple[str, int, str | None]] = []
    for name, spec in services_to_run:
        if spec.get("skip_if_listening"):
            continue  # handled explicitly by skip_if_listening
        port = service_port(spec)
        if port is not None and probe(f"127.0.0.1:{port}"):
            busy.append((name, port, who(port)))
    return busy


def warn_busy_ports(services_to_run: list[tuple[str, dict[str, Any]]]) -> list[str]:
    """Warn for every service whose port already answers before it starts.

    Usually a leftover of an earlier run-all that did not stop cleanly; the service
    would then fail to bind and burn its restart budget.
    """
    busy: list[str] = []
    for name, port, owner in busy_ports(services_to_run):
        busy.append(name)
        by = f" by {owner}" if owner else ""
        warn(
            f"{name}: port {port} is already in use{by}. Is an earlier instance still "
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


def config_target(required: str, environ: Any = None) -> str:
    """The configuration file to name in a hint: the one the user has to create.

    With POLDER_DATA_DIR set that is the counterpart under <data>/config/ (where the agents
    read it), as an absolute path in the platform's own separators; otherwise ``required``,
    relative to the repository root, unchanged.
    """
    in_data_dir = config_file_for(required, os.environ if environ is None else environ)
    return required if in_data_dir is None else str(in_data_dir)


def config_example_target(required: str, environ: Any = None) -> str:
    """The ``config.example.yaml`` next to ``required``, as named in a hint.

    Relative to the repository root in a checkout, absolute with POLDER_DATA_DIR set (the
    user copies it from the installation into the data directory, whatever the working
    directory is).
    """
    example = Path(required).with_name("config.example.yaml")
    if config_file_for(required, os.environ if environ is None else environ) is None:
        return example.as_posix()
    return str(REPO_ROOT / example)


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
    if r.gave_up:  # a refused restart (model pin) already said so: no backoff for it
        return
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


# ---------------------------------------------------------------------------
# Control channel (ADR 0015): status, stop and index without a console
# ---------------------------------------------------------------------------


def gateway_url(selected: list[tuple[str, dict[str, Any]]]) -> str:
    """The address of the API gateway among ``selected`` (its spec has `gateway: true`).

    http, or https when polder.yaml gives the gateway a certificate (api.tls). Empty when the
    gateway is not part of this run (an ingest machine, or --only without it).
    """
    for _name, spec in selected:
        if not spec.get("gateway"):
            continue
        port = service_port(spec)
        if port is None:
            return ""
        scheme = "http"
        with contextlib.suppress(Exception):  # an unreadable polder.yaml: the gateway reports it
            tls = load_section("api").get("tls")
            if isinstance(tls, dict) and tls.get("certPath") and tls.get("keyPath"):
                scheme = "https"
        return f"{scheme}://127.0.0.1:{port}/"
    return ""


def optional_skip(name: str, spec: dict[str, Any]) -> str:
    """Why an optional service does not start, or "" when it is not optional or can start.

    A service with `optional: true`, or `optional: "<what needs it>"`, is one Polder runs
    without: when its prerequisites are missing (its program is not installed), it is skipped
    with a notice instead of being a missing prerequisite or a configuration problem. An
    unknown type or a missing key stays a configuration problem.
    """
    value = spec.get("optional")
    reason = value.strip() if isinstance(value, str) else ""
    if value is not True and not reason:
        return ""
    handler = SERVICE_TYPES.get(str(spec.get("type")))
    if handler is None:
        return ""
    try:
        missing = handler.prereqs(name, spec)
    except KeyError:
        return ""
    if not missing:
        return ""
    return f"not installed; {reason}" if reason else "not installed"


@dataclass(frozen=True)
class NeedRule:
    """One `needed_when:` rule: ``key`` in ``service``'s effective configuration is ``equals``."""

    service: str
    key: str
    equals: Any
    default: Any = None


# The in-memory key bind_needed_when() adds to a spec: the specs its rules name, by name.
NEEDED_WHEN_SERVICES = "_needed_when_services"


def needed_when_rules(name: str, spec: dict[str, Any]) -> list[NeedRule]:
    """The service's `needed_when:` rules; [] without the key. Raises ValueError when invalid."""
    raw = spec.get("needed_when")
    if raw is None:
        return []
    shape = "a list of {service, key, equals, default} mappings"
    if not isinstance(raw, list):
        raise ValueError(f"{name}: `needed_when` must be {shape}")
    rules: list[NeedRule] = []
    for item in raw:
        if not isinstance(item, dict) or "equals" not in item:
            raise ValueError(f"{name}: `needed_when` must be {shape}")
        unknown = set(item) - {"service", "key", "equals", "default"}
        if unknown:
            keys = ", ".join(sorted(unknown))
            raise ValueError(f"{name}: unknown key(s) in `needed_when`: {keys}")
        service, key = item.get("service"), item.get("key")
        if not isinstance(service, str) or not service.strip():
            raise ValueError(f"{name}: every `needed_when` rule needs a `service`")
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"{name}: every `needed_when` rule needs a dotted `key`")
        rules.append(NeedRule(service.strip(), key.strip(), item["equals"], item.get("default")))
    return rules


def bind_needed_when(
    selected: list[tuple[str, dict[str, Any]]],
    inventory: dict[str, dict[str, Any]],
    only: set[str] | None,
) -> None:
    """Point every selected service's `needed_when:` rules at the inventory's specs, in memory.

    A rule counts whether or not the service it names runs in this run (pipelines run by hand
    still use what its configuration names), so it is resolved against the whole inventory,
    not the selection. A service ``--only`` names explicitly stays unbound: it starts whether
    or not anything uses it. A rule that names a service the inventory lacks (a trimmed
    per-profile inventory), or one without `requires_config` (nothing says when it is
    configured), is left out with a warning; the other rules still decide.
    """
    for name, spec in selected:
        rules = needed_when_rules(name, spec)
        if not rules or (only is not None and name in only):
            continue
        consumers: dict[str, dict[str, Any]] = {}
        for rule in rules:
            consumer = inventory.get(rule.service)
            if not isinstance(consumer, dict):
                warn(
                    f"{name}: `needed_when` names {rule.service}, which is not in the "
                    "inventory; that rule is left out"
                )
                continue
            if not str(consumer.get("requires_config") or "").strip():
                warn(
                    f"{name}: `needed_when` names {rule.service}, which has no "
                    "`requires_config`; that rule is left out"
                )
                continue
            consumers[rule.service] = consumer
        spec[NEEDED_WHEN_SERVICES] = consumers


def _config_value(data: dict[str, Any], key: str, default: Any) -> Any:
    """The value at dotted ``key`` in ``data``; ``default`` when a part is absent or empty."""
    node: Any = data
    for part in key.split("."):
        if not isinstance(node, dict) or node.get(part) is None:
            return default
        node = node[part]
    return node


def unneeded_skip(name: str, spec: dict[str, Any], log: Callable[[str], None] = warn) -> str:
    """Why a service with `needed_when:` does not start, or "" when it starts.

    It starts when a rule matches a service that is configured (its `requires_config` file
    exists, see missing_config_file): that agent's effective configuration, its config file
    with the active profile's overlay, has the rule's value at the rule's key. A configuration
    that cannot be read counts as a match (fail open, as before the key existed) and ``log``
    says so. A service without the key, or one bind_needed_when() left unbound (an explicit
    ``--only``), always starts.
    """
    try:
        rules = needed_when_rules(name, spec)
    except ValueError:
        return ""  # validate_selection reports it
    consumers = spec.get(NEEDED_WHEN_SERVICES)
    if not rules or not isinstance(consumers, dict):
        return ""
    loaded: dict[str, agent_discovery.AgentConfig] = {}
    for rule in rules:
        consumer = consumers.get(rule.service)
        if not isinstance(consumer, dict):
            continue  # left out by bind_needed_when, which warned
        env = {**os.environ, **(consumer.get("env") or {})}
        if missing_config_file(consumer, environ=env):
            continue  # not configured: it uses nothing yet
        component = Path(str(consumer["requires_config"]).strip()).parent.name
        if component not in loaded:
            try:
                loaded[component] = agent_discovery.load_agent_config(
                    REPO_ROOT, component, profile=ACTIVE_PROFILE
                )
            except (OSError, ValueError) as exc:
                loaded[component] = agent_discovery.AgentConfig(agent=component, problem=str(exc))
        config = loaded[component]
        try:
            if config.problem:
                raise ValueError(config.problem)
            value = _config_value(config.data, rule.key, rule.default)
            if isinstance(value, str) and "${" in value:
                value = resolve_env_refs(value, env)
        except ValueError:
            # Not the reason itself: a YAML error quotes a line of the file, which may hold a
            # secret. The agent reports the problem when it starts.
            where = f" ({config.path})" if config.path else ""
            log(
                f"{name}: cannot read the configuration of {rule.service}{where}; starting "
                f"{name} in case it uses it"
            )
            return ""
        if isinstance(rule.equals, bool) and isinstance(value, str):
            # As the agents read a bool field: their dataclasses do not convert, so any
            # non-empty string (even "false" from a ${VAR:-false}) is true.
            value = bool(value.strip())
        if value == rule.equals:
            return ""
    needed_for = str(spec.get("needed_for") or "").strip()
    reason = "not started: no configured service uses it"
    return f"{reason} ({needed_for})" if needed_for else reason


def preflight_report(
    selected: list[tuple[str, dict[str, Any]]],
    profile_id: str,
    listening: Callable[[str], bool] | None = None,
    owner: Callable[[int], str | None] | None = None,
    *,
    agents_skipped: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """What would happen to each selected service, without starting anything.

    Per service: why it would be skipped (no configuration of its own, or another program
    already serves it), the hints for missing prerequisites (binaries, models, packages), and
    whether its port is already taken and by which process. `polder start` and `polder doctor`
    read this.

    A skip also has a kind: ``skip_kind`` is ``"config"`` (its configuration file is missing:
    ``config_path``, relative to the repository root, or absolute under <data>/config/ with
    POLDER_DATA_DIR set, and ``config_example``, the ``config.example.yaml`` next to the
    repository file when there is one: relative, or absolute with POLDER_DATA_DIR set),
    ``"served"`` (another program already
    listens on its address; ``owner`` names it when that can be learned, as for a taken port),
    ``"optional"`` (an optional service that is not installed, or one with `needed_when:` that
    no configured service uses; ``skipped`` says what needs it, and no prerequisite hint is
    given), ``"manifest"`` (an agent the gateway would not query: its folder or manifest is
    skipped, or it is not enabled; ``agent`` names it and ``skipped`` says why and what to do),
    or ``""``. The top-level ``launch_id`` says this run-all
    accepts ``--launch-id``.

    The top-level ``agents_skipped`` maps each folder under ``agents/`` with an ``agent.yaml``
    that the gateway skips to why (agent_discovery.admit_agents): for an agent that is not built
    in also a field rule its manifest breaks, for a built-in agent only a folder or id problem.
    `polder doctor` names them, also when no service entry does (#281).
    """
    probe = listening or is_listening
    who = owner or port_owner
    services: list[dict[str, Any]] = []
    for name, spec in selected:
        entry: dict[str, Any] = {
            "name": name,
            "port": service_port(spec),
            "skipped": "",
            "skip_kind": "",
            "config_path": "",
            "config_example": "",
            "prereqs": [],
            "busy": False,
            "owner": None,
        }
        services.append(entry)
        manifest_skip = str(spec.get(MANIFEST_SKIP) or "")
        if manifest_skip:
            entry["skipped"] = manifest_skip
            entry["skip_kind"] = "manifest"
            entry["agent"] = str(spec.get("agent") or "")
            continue
        env = {**os.environ, **(spec.get("env") or {})}
        needed = missing_config_file(spec, environ=env)
        if needed:
            example = Path(needed).with_name("config.example.yaml").as_posix()
            target = config_target(needed, env)
            entry["skipped"] = f"{target} does not exist"
            entry["skip_kind"] = "config"
            entry["config_path"] = target
            entry["config_example"] = (
                config_example_target(needed, env) if REPO_ROOT.joinpath(example).is_file() else ""
            )
            continue
        unneeded = unneeded_skip(name, spec)
        if unneeded:
            entry["skipped"] = unneeded
            entry["skip_kind"] = "optional"
            continue
        address = str(spec.get("skip_if_listening") or "")
        if address and probe(address):
            entry["skipped"] = f"{address} is already listening (another instance serves it)"
            entry["skip_kind"] = "served"
            # Polder sends its requests there: `polder doctor` names the program, or warns.
            try:
                entry["owner"] = who(parse_listen_address(name, address)[1])
            except ValueError:  # not host:port: no port to look up
                entry["owner"] = None
            continue
        not_installed = optional_skip(name, spec)
        if not_installed:
            entry["skipped"] = not_installed
            entry["skip_kind"] = "optional"
            continue
        handler = SERVICE_TYPES.get(str(spec.get("type")))
        if handler is None:
            entry["prereqs"] = [f"unknown service type {spec.get('type')!r}"]
        else:
            try:
                entry["prereqs"] = handler.prereqs(name, spec)
            except KeyError as exc:
                entry["prereqs"] = [f"{name}: missing key {exc}"]
        for _name, _port, taken_by in busy_ports([(name, spec)], probe, owner):
            entry["busy"], entry["owner"] = True, taken_by
    return {
        "profile": profile_id,
        "gateway_url": gateway_url(selected),
        "services": services,
        "launch_id": True,  # capability: `polder start` may pass --launch-id
        "agents_skipped": dict(agents_skipped or {}),
    }


INDEX_KEYS = ("run_path", "api_key_env", "pipeline", "retry_query", "retry_arg")
# `retry_query` is appended to `run_path`, `retry_arg` to the `pipeline` command, when the
# request asks to retry the files that failed (#402). Both are fixed text from the inventory;
# these patterns keep a typo from becoming more than one query parameter or one option.
_RETRY_QUERY = re.compile(r"[A-Za-z0-9_.-]+=[A-Za-z0-9_.-]+")
_RETRY_ARG = re.compile(r"--[a-z0-9][a-z0-9-]*")


def index_block(name: str, spec: dict[str, Any]) -> dict[str, str] | None:
    """A service's `index:` block, validated; None when the service does not index.

    Raises ValueError for anything but a mapping of the known keys to strings.
    """
    raw = spec.get("index")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(f"{name}: `index:` must be a mapping")
    unknown = sorted(set(raw) - set(INDEX_KEYS))
    if unknown:
        raise ValueError(f"{name}: unknown key(s) in `index:`: {', '.join(map(str, unknown))}")
    block = {key: str(raw.get(key) or "").strip() for key in INDEX_KEYS}
    if not block["pipeline"] and not block["run_path"]:
        raise ValueError(f"{name}: `index:` needs a `pipeline` or a `run_path`")
    if block["run_path"] and not block["run_path"].startswith("/"):
        raise ValueError(f"{name}: index.run_path must start with /")
    if block["retry_query"] and not _RETRY_QUERY.fullmatch(block["retry_query"]):
        raise ValueError(f"{name}: index.retry_query must be one `key=value` pair")
    if block["retry_arg"] and not _RETRY_ARG.fullmatch(block["retry_arg"]):
        raise ValueError(f"{name}: index.retry_arg must be one option such as --retry-failed")
    return block


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A request that carries a secret never follows a redirect: a 3xx is an HTTP error."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


# How run-all follows an index run through its agent's GET /v1/status (#412): how often it asks,
# and how long the run may take to show up there before run-all stops looking for it.
INDEX_POLL_S = 5.0
INDEX_APPEAR_S = 300.0
INDEX_STATUS_PATH = "/v1/status"
# INDEX_RUN_STATES of polder_sdk.agent_contract, which imports httpx; a test compares the two.
INDEX_RUN_STATES = ("running", "finished", "failed", "interrupted")


class AgentRun(NamedTuple):
    """The current or last run an agent's ``GET /v1/status`` names; ``id`` None: none yet."""

    id: int | str | None
    state: str = ""
    files_failed: int = 0


@dataclass
class IndexRun:
    """What ``GET /status`` says about an index run that ``POST /index`` started.

    ``state`` is ``started`` until the agent's own status names the run, then the agent's word
    for it. ``files_failed`` is a count and stays None until the run has ended.
    """

    at: str
    state: str = "started"
    files_failed: int | None = None

    def counts(self) -> dict[str, Any]:
        return {} if self.files_failed is None else {"files_failed": self.files_failed}


def agent_index_run(port: int) -> AgentRun | None:
    """The run in the agent's status on this loopback port; None without a usable answer."""
    try:
        code, body = _request_loopback("GET", f"http://127.0.0.1:{port}{INDEX_STATUS_PATH}", {})
    except (OSError, http.client.HTTPException):
        return None
    index = body.get("index")
    if code != 200 or not isinstance(index, dict) or "run" not in index:
        return None
    run = index["run"]
    if run is None:
        return AgentRun(None)
    if not isinstance(run, dict):
        return None
    run_id, state, failed = run.get("id"), run.get("state"), run.get("files_failed")
    if type(run_id) not in (int, str) or type(failed) is not int:
        return None
    if not isinstance(state, str) or state not in INDEX_RUN_STATES:
        return None
    return AgentRun(run_id, state, max(0, failed))


def _post_loopback(
    url: str, headers: dict[str, str], timeout_s: float = 5.0
) -> tuple[int, dict[str, Any]]:
    """POST to a loopback URL without any proxy; (status, JSON body or {})."""
    return _request_loopback("POST", url, headers, timeout_s)


def _request_loopback(
    method: str, url: str, headers: dict[str, str], timeout_s: float = 5.0
) -> tuple[int, dict[str, Any]]:
    """Ask a loopback URL without any proxy or redirect; (status, JSON body or {})."""
    data = b"" if method == "POST" else None
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(request, timeout=timeout_s) as response:
            status, raw = int(response.status), response.read(65536)
    except urllib.error.HTTPError as exc:
        status, raw = int(exc.code), b""
    try:
        body = json.loads(raw.decode("utf-8")) if raw else {}
    except ValueError:
        body = {}
    return status, body if isinstance(body, dict) else {}


# What reload asks main() for: the recorded profile and the services to run with it.
Reselect = Callable[[], tuple[str, list[tuple[str, dict[str, Any]]]]]


@dataclass
class ControlOptions:
    """How run() offers its control channel (set by main())."""

    detached: bool = False
    parent_pid: int | None = None
    profile: str = ""
    gateway_url: str = ""
    step_s: float = DEFAULT_STOP_STEP_S
    log_dir: str = ""
    run_file: Path | None = None  # default: run.json next to state.json
    # `polder start`'s id for this run (--launch-id), written into run.json: the launcher knows
    # its supervisor by it, because on Windows the pid it started is not run-all's own.
    launch_id: str = ""
    # No profile recorded yet: only the `setup: true` services run (GET /status says "setup").
    setup_mode: bool = False
    # POST /reload: re-read the recorded profile and the inventory (None: no reload).
    reselect: Reselect | None = None


def own_session() -> bool:
    """True when run-all leads a session of its own (POSIX, started by `polder start`).

    Then run-all's pid is the session id of every service and of everything a service starts,
    which is how `polder` finds them after run-all was killed (ADR 0016).
    """
    if IS_WINDOWS:
        return False
    try:
        return os.getsid(0) == os.getpid()  # type: ignore[attr-defined,no-any-return,unused-ignore]
    except OSError:
        return False


def job_python() -> list[str]:
    """The interpreter setup jobs run with: this one; in a bundle with -E -s, as run-all is."""
    flags = ("-E", "-s") if detect_bundle(REPO_ROOT).is_bundle else ()
    return [sys.executable, *flags]


def _installed_llama_server() -> Path | None:
    """The most capable llama-server installed, for the hardware job; None without a GPU build.

    Not the build active.json names: a bundle activates its CPU build, whose device list
    shows no GPU and would hide one (#78). The first installed GPU build in tools/llama.yaml
    order is asked; a damaged, foreign, or unpinned build is skipped. A CPU-only build is never
    asked, as in tools/setup.py: it tells nothing the inference from the graphics hardware does
    not.
    """
    version, assets = _llama_builds()
    try:
        os_name, arch = llama_install.detect_platform()
        build = llama_install.most_capable_install(
            llama_install_root(), version, os_name, arch, assets
        )
    except llama_install.LlamaInstallError:
        return None
    if build is None or build.backend == llama_install.CPU_BACKEND:
        return None
    return build.server


def _config_key(value: object) -> str:
    """A `requires_config` path as one comparable text (`/` separated, no `./`); "" for none."""
    text = str(value or "").strip()
    return Path(text).as_posix() if text else ""


@dataclass
class RestartRequest:
    """A setup job's request to restart the services that read ``config`` (#224).

    The job's thread posts it and waits; run()'s main thread does the work
    (:meth:`SupervisorControl.handle_restart`) and calls :meth:`finish`.
    """

    config: str
    names: list[str] | None = None
    error: str | None = None
    done: threading.Event = field(default_factory=threading.Event)

    def finish(self, names: list[str] | None = None, error: str | None = None) -> None:
        self.names, self.error = names, error
        self.done.set()


class SupervisorControl:
    """What the control channel asks of run(): status, stop, index, setup jobs, and reload.

    The routes run on the channel's threads; the stop, the reload, and a setup job's restart
    run on run()'s main thread, which hands the answer back through :meth:`finish`,
    :meth:`handle_reload`, and :meth:`handle_restart`.
    """

    def __init__(
        self,
        runners: list[Service],
        selected: list[tuple[str, dict[str, Any]]],
        skipped: dict[str, str],
        options: ControlOptions,
        grace_s: float,
        request_stop: Callable[[str], None],
    ) -> None:
        self.runners = runners
        self.selected = selected
        self.skipped = skipped
        self.options = options
        self.grace_s = grace_s
        self._request_stop = request_stop
        self.started_at = datetime.now().astimezone().isoformat(timespec="seconds")
        self.index_runs: dict[str, Service] = {}
        self._index_via_agent: dict[str, IndexRun] = {}
        self._index_pipeline: dict[str, IndexRun] = {}  # what `index_runs` cannot say itself
        self._index_rc: dict[str, int | None] = {}
        self._index_watch_stop = threading.Event()  # set once a stop begins
        self._lock = threading.Lock()
        self._stopping = False
        self._report: StopReport | None = None
        self._report_ready = threading.Event()
        self.channel: ControlChannel | None = None
        self.path: Path | None = None
        self._watch: ParentWatch | None = None
        # "setup" until a reload starts the selection for the recorded profile.
        self.mode = "setup" if options.setup_mode else "running"
        self.jobs = setup_jobs.JobRunner(
            self.plan_job,
            cwd=REPO_ROOT,
            new_group=options.detached,
            log=info,
            restart=self.restart_config_readers,
            reload=self.reload_after_repair,
        )
        # A setup job's restart request (#224), until run()'s loop takes it (handle_restart).
        self._restart_request: RestartRequest | None = None
        # From the moment a restart is asked for until handle_restart() ends: /index waits.
        self._restarting = False
        # The services a restart left on the previous config (a port still taken, a start that
        # failed): /index is refused until a restart of them succeeds or run-all starts anew.
        self._restart_failed: set[str] = set()
        self._reloading = False
        self._reload_requested = threading.Event()
        # The service groups run.json names now; tick() rewrites it when they change.
        self._groups_written: tuple[RunGroup, ...] = ()
        # GET /status's `reload`: the last reload's outcome (POST /reload answers at once).
        self.reload_state: dict[str, Any] = {
            "state": "idle",
            "profile": None,
            "error": None,
            "started_at": None,
            "ended_at": None,
        }

    # --- lifecycle (run()'s thread) ------------------------------------------------------

    def _live_groups(self) -> tuple[RunGroup, ...]:
        """The process group of each running service in a group of its own, in inventory order.

        POSIX and --detached only: on Windows the job object ends the services with run-all,
        and a console run's services share run-all's group.
        """
        if IS_WINDOWS:
            return ()
        return tuple(
            RunGroup(r.name, r.proc.pid)
            for r in self.runners
            if r.new_group and r.proc is not None and r.running
        )

    def _run_info(self, channel: ControlChannel) -> RunInfo:
        """What run.json says about this run (the profile, gateway, and service groups as they
        are now)."""
        return RunInfo(
            pid=os.getpid(),
            port=channel.port,
            token=channel.token,
            started_at=self.started_at,
            profile=self.options.profile,
            gateway_url=self.options.gateway_url,
            detached=self.options.detached,
            grace_s=self.grace_s,
            log_dir=self.options.log_dir,
            launch_id=self.options.launch_id,
            llama_api_key=llama_api_key(),
            session=self.options.detached and own_session(),
            groups=self._live_groups(),
            boot=current_boot(),
        )

    def open(self) -> bool:
        """Start the channel and write run.json; False when it is not opened.

        Not opened when another supervisor that still answers owns run.json (a second run-all
        for a subset of services, in another terminal): this run then has no channel. Nor when
        run.json is from a run-all that was killed while its services still run (ADR 0016): it
        is the only record that lets `polder stop` find them, so it is kept.
        """
        path = self.options.run_file or run_file(root=REPO_ROOT)
        try:
            existing = read_run_file(path)
        except RunFileError as exc:
            warn(f"{exc}; replacing it")
            existing = None
        if existing is not None and existing.pid != os.getpid():
            if supervisor_reachable(existing):
                warn(
                    f"another run-all (pid {existing.pid}) owns {path}; this run opens no "
                    "control channel, so `polder status`, `stop` and `index` reach that one"
                )
                return False
            if self._leftovers_of(existing, path):
                return False
            info(f"replacing a stale run file (pid {existing.pid} no longer runs): {path}")
        channel = ControlChannel(self)
        remember_secret(channel.token)
        try:
            written = self._run_info(channel)
            write_run_file(path, written, on_problem=warn)
        except BaseException:  # any failure, not only OSError: close the unstarted channel
            channel.close()
            raise
        self._groups_written = written.groups
        channel.start()
        self.channel, self.path = channel, path
        info(f"control channel on 127.0.0.1:{channel.port} (run file {path})")
        self._arm_gateway(self.runners)
        if self.options.parent_pid:
            self._watch = ParentWatch(
                parent_alive_check(self.options.parent_pid),
                lambda: self.request_stop(f"parent process {self.options.parent_pid} exited"),
            )
            self._watch.start()
            info(f"stops when process {self.options.parent_pid} exits (--parent-pid)")
        return True

    @staticmethod
    def _leftovers_of(existing: RunInfo, path: Path) -> bool:
        """True (and says so) when the stale run file ``existing`` still anchors services its
        killed run-all left running. A check that cannot be made is only a warning."""
        try:
            found = find_leftovers(existing)
        except OSError as exc:  # LeftoverCheckError among them
            warn(f"could not check for processes the run of {path} left behind: {exc}")
            return False
        if found.skipped:
            info(f"not looking for processes the run of {path} left behind: {found.skipped}")
        if not found:
            return False
        err(
            f"an earlier run-all (pid {existing.pid}) was stopped without stopping its services; "
            f"these still run: {', '.join(found.shown)}. {path} is kept so `polder stop` can stop "
            "them; run it, then start again"
        )
        return True

    def tick(self) -> None:
        """Report index runs that finished, and forget their process (supervisor loop).

        A finished run's process is reaped; its pid may be reused, so it is never signalled
        again (it leaves `stoppable`). When the services' process groups changed (a first
        start, a restart), run.json is rewritten to name them (ADR 0016).
        """
        with self._lock:
            for name, run in self.index_runs.items():
                proc = run.proc
                if proc is not None and proc.poll() is not None:
                    self._index_rc[name] = proc.returncode
                    run.proc = None
                    info(f"index run of {name} finished (rc={proc.returncode})")
        groups = self._live_groups()
        if groups != self._groups_written:
            self._groups_written = groups
            self._rewrite_run_file()

    def finish(self, report: StopReport) -> None:
        """Hand the report to a waiting stop request, close the channel, remove run.json."""
        self._report = report
        self._report_ready.set()
        if self._watch is not None:
            self._watch.close()
        if self.channel is not None:
            self.channel.wait_idle(5.0)
        token = self.channel.token if self.channel is not None else None
        if self.channel is not None:
            self.channel.close()
            self.channel = None
        # Only while the file still names this run: its pid and its token.
        if self.path is not None and remove_run_file(self.path, os.getpid(), token):
            info(f"removed {self.path}")

    @property
    def stoppable(self) -> list[Service]:
        """Everything the stop protocol stops: services, then index runs that still run (those
        are stopped first). A finished index run is left out: its pid may belong to another
        process by now."""
        with self._lock:
            running = [run for run in self.index_runs.values() if run.proc is not None]
        return [*self.runners, *running]

    # --- routes (channel threads) ----------------------------------------------------------

    def request_stop(self, reason: str) -> None:
        with self._lock:
            if self._stopping:
                return
            self._stopping = True
        self._request_stop(reason)

    def begin_stop(self) -> None:
        """A stop has begun, however it was asked for: no new index run or setup job from here
        on, and a running setup job is cancelled (a download keeps its .part files)."""
        self._index_watch_stop.set()
        with self._lock:
            self._stopping = True
            pending, self._restart_request = self._restart_request, None
            if pending is not None:
                self._restarting = False
        if pending is not None:  # its job fails at once instead of waiting for a loop that ends
            pending.finish(error="Polder is stopping")
        self.jobs.close()

    def _arm_gateway(self, runners: list[Service]) -> None:
        """Give the gateway (`gateway: true`) the channel's address and token, and no one else.

        The gateway uses them for the setup wizard. Set before the gateway starts; the token is
        never logged.
        """
        channel = self.channel
        if channel is None:
            return
        specs = dict(self.selected)
        for runner in runners:
            if not specs.get(runner.name, {}).get("gateway"):
                continue
            resolved = runner.resolved
            env = {
                **resolved.env,
                ENV_CONTROL_URL: f"http://{channel.host}:{channel.port}",
                ENV_CONTROL_TOKEN: channel.token,
            }
            runner.resolved = replace(resolved, env=env)
            info(f"{runner.name} gets the control channel's address ({ENV_CONTROL_URL})")

    def status(self) -> tuple[int, dict[str, Any]]:
        services: list[dict[str, Any]] = []
        for r in self.runners:
            spec = dict(self.selected).get(r.name, {})
            port = service_port(spec)
            if r.running:
                state = "running"
            elif r.gave_up:
                state = "stays down"
            elif r.restart_pending:
                state = "restarting"
            else:
                state = "stopped"
            health = "-"
            if port is not None:
                health = "ok" if is_listening(f"127.0.0.1:{port}", timeout_s=0.3) else "down"
            if health == "ok" and state == "running":
                r.answered()
            last_error, previous = r.last_error_report()
            services.append(
                {
                    "name": r.name,
                    "state": state,
                    "pid": r.proc.pid if r.running and r.proc is not None else None,
                    "port": port,
                    "health": health,
                    "last_error": last_error,
                    "last_error_from_previous_start": previous,
                    "up_s": r.up_s,
                    "start_waits": spec.get("start_waits") is True,
                }
            )
        return 200, {
            "supervisor": {
                "pid": os.getpid(),
                "started_at": self.started_at,
                "profile": self.options.profile,
                "mode": "detached" if self.options.detached else "console",
                "state": "stopping" if self._stopping else "running",
                "log_dir": self.options.log_dir,
            },
            "mode": self.mode,
            "setup": self._setup_status(),
            "reload": dict(self.reload_state),
            "gateway_url": self.options.gateway_url,
            "services": services,
            "skipped": [{"name": n, "reason": why} for n, why in self.skipped.items()],
            "index": self._index_status(),
        }

    def _index_status(self) -> list[dict[str, Any]]:
        """The last index run of each service. A pipeline run has `rc` once it is done (None until
        tick() has reaped it); `files_failed` is there once the agent reported the run's end."""
        entries: list[dict[str, Any]] = []
        with self._lock:
            for name, process in self.index_runs.items():
                entry: dict[str, Any] = {"service": name, "via": "pipeline"}
                if process.running:
                    entry["state"] = "running"
                else:
                    entry |= {"state": "done", "rc": self._index_rc.get(name)}
                run = self._index_pipeline.get(name)
                entries.append(entry | ({"at": run.at} | run.counts() if run is not None else {}))
            for name, run in self._index_via_agent.items():
                if name not in self.index_runs:
                    entry = {"service": name, "via": "agent", "state": run.state, "at": run.at}
                    entries.append(entry | run.counts())
        return entries

    @staticmethod
    def _setup_status() -> dict[str, Any]:
        """What setup has done (derived from the files on every call, never stored)."""
        try:
            return setup_jobs.setup_status(REPO_ROOT, os.environ)
        except Exception as exc:  # status must answer whatever the files look like
            return {"state": "unknown", "problem": type(exc).__name__}

    # --- setup jobs (channel threads) -----------------------------------------------------

    def plan_job(self, kind: str, args: dict[str, Any]) -> setup_jobs.JobPlan:
        context = setup_jobs.JobContext(
            root=REPO_ROOT,
            python=tuple(job_python()),
            profiles=available_profiles,
            role=lambda profile_id: load_profile(profile_id).role,
            llama_server=_installed_llama_server,
        )
        plan = setup_jobs.plan_job(kind, args, context)
        if kind in setup_jobs.INSTALLING_KINDS and self.mode != "setup":
            # Admitted by submit_job only to install the recorded profile's missing models
            # (#422): once they are in place, the services start again with them. The profile
            # is recorded already, with its own `chosen` and hardware: a repair keeps both.
            steps = tuple(step for step in plan.steps if step.name != "record")
            plan = replace(plan, steps=steps, reload_after=True)
        return plan

    @staticmethod
    def _repair_profile() -> str | None:
        """The recorded profile when some of its models are missing (#422), else None.

        After an update gave the recorded profile another model, Polder runs without it; the
        wizard then installs just that profile's models. A cheap look (state.json, whether the
        files exist); anything unreadable counts as nothing to repair.
        """
        try:
            recorded = read_profile_state(state_file())
        except (ProfileError, ValueError, OSError):
            return None
        if recorded is None:
            return None
        try:
            present = setup_jobs.installed_models_present(REPO_ROOT / "tools", recorded.profile_id)
        except Exception:  # an unreadable inventory: the status reports it
            return None
        return None if present else recorded.profile_id

    def submit_job(self, kind: str, args: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        repair: str | None = None
        if kind in setup_jobs.INSTALLING_KINDS and self.mode != "setup":
            repair = self._repair_profile()  # files only: outside the lock
        with self._lock:
            if self._stopping:
                return 409, {"error": "Polder is stopping"}
            if self._reloading:
                return 409, {"error": "Polder is restarting its services; try again shortly"}
            if kind in setup_jobs.INSTALLING_KINDS and self.mode != "setup":
                # Models and the recorded profile change only while setup runs: a running
                # Polder is not re-provisioned through the browser. The one exception: the
                # recorded profile's own models are missing (#422).
                if repair is None:
                    return 409, {
                        "error": "Polder is set up already; to change the profile or the models, "
                        "see docs/operations/setup-wizard.md"
                    }
                if args.get("profile") != repair:
                    return 409, {
                        "error": "Polder is set up already; only the missing models of the "
                        f"recorded profile ({repair}) can be installed now"
                    }
            if kind in setup_jobs.SETUP_ONLY_KINDS and self.mode != "setup":
                # A running Polder's own models hold the memory the test would measure with.
                return 409, {"error": "The computer test runs only during setup"}
        return self.jobs.submit(kind, args)

    def job(self, job_id: str) -> tuple[int, dict[str, Any]]:
        return self.jobs.get(job_id)

    def cancel_job(self, job_id: str) -> tuple[int, dict[str, Any]]:
        return self.jobs.cancel(job_id)

    # --- reload ---------------------------------------------------------------------------

    def reload(self) -> tuple[int, dict[str, Any]]:
        """Ask run()'s loop to restart every service but the gateway with the recorded profile.

        Answers 202 at once; the loop does the work and GET /status's `reload` tells how it went.
        Only in setup mode, once a profile is recorded and no setup job runs.
        """
        problem = self._reload_refusal()
        with self._lock:
            if problem is None and self._stopping:
                problem = "Polder is stopping"
            if problem is None and self.mode != "setup":
                problem = "Polder is set up already; reload runs only to finish the setup"
            if problem is None and self._reloading:
                problem = "a reload is already under way"
            if problem is None and self.jobs.busy:
                problem = "a setup job runs; wait for it to finish or cancel it"
            if problem is not None:
                return 409, {"error": problem}
            self._reloading = True
            self.reload_state = {
                "state": "running",
                "profile": None,
                "error": None,
                "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "ended_at": None,
            }
        self._reload_requested.set()
        return 202, {"status": "reloading"}

    def reload_after_repair(self) -> None:
        """The setup jobs' reload hook (a job's thread, #422): a model job in a running Polder
        installed the recorded profile's missing models; restart the services with them.

        Asks run()'s loop for a reload, as POST /reload does, and returns at once; GET
        /status's `reload` tells how it went. Unlike POST /reload it runs in running mode and
        while its own job still counts as running. Raises when no reload can start: also while an
        index run is active, because a reload stops every index run and a running Polder keeps
        indexing through it (the job then fails and asks for a restart).
        """
        problem = self._reload_refusal()
        with self._lock:
            if problem is None and self._stopping:
                problem = "Polder is stopping"
            if problem is None and self._reloading:
                problem = "a reload is already under way"
            if problem is None and any(run.running for run in self.index_runs.values()):
                problem = "an index run is active; a reload would stop it"
            if problem is not None:
                raise RuntimeError(problem)
            self._reloading = True
            self.reload_state = {
                "state": "running",
                "profile": None,
                "error": None,
                "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "ended_at": None,
            }
        info("the recorded profile's models are installed; restarting the services")
        self._reload_requested.set()

    def _reload_refusal(self) -> str | None:
        """Why a reload cannot start now (a cheap look at state.json), or None."""
        if self.options.reselect is None:
            return "this run of run-all cannot reload its services"
        try:
            recorded = read_profile_state(state_file())
        except (ProfileError, ValueError, OSError) as exc:
            return str(exc)
        if recorded is None:
            return "no profile is recorded yet; finish the setup first"
        return None

    def handle_reload(self) -> None:
        """Do a requested reload (run()'s main thread, between supervisor ticks)."""
        if not self._reload_requested.is_set():
            return
        self._reload_requested.clear()
        code, body = 500, {"error": "the reload failed"}
        try:
            code, body = self._reload()
        except Exception as exc:  # the supervisor must outlive a failing reload
            err(f"reload failed: {type(exc).__name__}: {exc}")
            code, body = 500, {"error": type(exc).__name__}
        finally:
            ended = datetime.now().astimezone().isoformat(timespec="seconds")
            with self._lock:
                self._reloading = False
                self.reload_state = {
                    **self.reload_state,
                    "state": "succeeded" if code == 200 else "failed",
                    "profile": body.get("profile") if code == 200 else None,
                    "error": None if code == 200 else str(body.get("error") or "failed"),
                    "ended_at": ended,
                }

    def _reload(self) -> tuple[int, dict[str, Any]]:
        reselect = self.options.reselect
        if reselect is None:
            return 409, {"error": "this run of run-all cannot reload its services"}
        try:
            profile_id, selected = reselect()
        except (ProfileError, ValueError, OSError) as exc:
            warn(f"reload refused: {exc}")
            return 409, {"error": str(exc)}
        specs = dict(self.selected)
        keep = [r for r in self.runners if specs.get(r.name, {}).get("gateway")]
        kept = {r.name for r in keep}
        with self._lock:
            index_runs = [run for run in self.index_runs.values() if run.proc is not None]
        to_stop = [*(r for r in self.runners if r.name not in kept), *index_runs]
        alive = [r for r in to_stop if r.running]
        if alive:
            names = ", ".join(r.name for r in alive)
            info(f"reload: stopping {names}; the gateway keeps running")
        report = stop_in_order(
            to_stop,
            grace_s=self.grace_s,
            step_s=self.options.step_s,
            clean_stop=Service.request_clean_stop,
            hard_stop=Service.hard_stop,
            reason="reload",
            log=info,
        )
        for r in alive:
            r.sweep_group()
        fresh = [(name, spec) for name, spec in selected if name not in kept]
        planned = plan_services(fresh, detached=self.options.detached)
        new_runners = {r.name: r for r in planned.runners}
        order: list[Service] = []
        new_selected: list[tuple[str, dict[str, Any]]] = []
        for name, spec in selected:
            if name in kept:
                order += [r for r in keep if r.name == name]
                new_selected.append((name, specs[name]))  # the gateway keeps its own spec
                continue
            if name in new_runners:
                order.append(new_runners[name])
            new_selected.append((name, spec))
        for r in keep:  # a gateway the new selection leaves out still runs, and stops first
            if r not in order:
                order.append(r)
                new_selected.append((r.name, specs[r.name]))
        with self._lock:
            self.runners[:] = order
            self.selected[:] = new_selected
            self.skipped.clear()
            self.skipped.update(planned.skip_reasons)
            self.index_runs.clear()
            self._index_pipeline.clear()
            self._index_rc.clear()
            self._index_via_agent.clear()
            self.options.profile = profile_id
            self.options.gateway_url = gateway_url(new_selected) or self.options.gateway_url
            self.mode = "running"
        warn_busy_ports([(r.name, dict(new_selected)[r.name]) for r in planned.runners])
        self._arm_gateway(planned.runners)
        for r in planned.runners:
            r.start()
        started = [r.name for r in planned.runners]
        info(f"reload: profile {profile_id}; started {', '.join(started) or 'nothing'}")
        self._rewrite_run_file()
        return 200, {
            "status": "reloaded",
            "profile": profile_id,
            "mode": self.mode,
            "started": started,
            "skipped": [{"name": n, "reason": why} for n, why in planned.skip_reasons.items()],
            "stopped": report.to_dict(),
        }

    def _rewrite_run_file(self) -> None:
        """run.json with the profile, gateway, and service groups as they are now (atomically;
        same token, port, and launch id), while it is still this run's file."""
        channel, path = self.channel, self.path
        if channel is None or path is None:
            return
        try:
            current = read_run_file(path)
            if current is None or current.pid != os.getpid() or current.token != channel.token:
                return
            written = self._run_info(channel)
            write_run_file(path, written, on_problem=warn)
            self._groups_written = written.groups
        except (RunFileError, OSError) as exc:
            warn(f"could not update {path}: {exc}")

    # --- restart after a config change (#224) ----------------------------------------------

    def restart_config_readers(self, config: str) -> list[str]:
        """The setup jobs' restart hook (a job's thread): restart the services that read
        ``config``, and return their names.

        ``config`` comes from the job's plan (``JobPlan.restart_services_for``), never from the
        request. In setup mode nothing but the gateway runs: nothing to restart. Otherwise
        run()'s loop does the work (:meth:`handle_restart`) while this waits, at most
        :meth:`_restart_wait_s`; raises when it fails, times out, or Polder stops meanwhile.
        """
        with self._lock:
            if self._stopping:
                raise RuntimeError("Polder is stopping")
            if self.mode == "setup":
                return []
            request = RestartRequest(config)
            self._restart_request = request
            self._restarting = True
        wait_s = self._restart_wait_s()
        if not request.done.wait(wait_s):
            with self._lock:
                if self._restart_request is request:  # not taken yet: withdraw it
                    self._restart_request = None
                    self._restarting = False
                # Taken: handle_restart() is still at work and clears the flag when it ends.
            raise TimeoutError(f"the restart did not end within {wait_s:g} s")
        if request.error is not None:
            raise RuntimeError(request.error)
        return list(request.names or [])

    def _restart_wait_s(self) -> float:
        """How long a restart may take: the stop protocol's grace period, as long again for
        the ports to come free, a step per service, and a margin for the loop to take it."""
        return 2 * self.grace_s + self.options.step_s * (len(self.runners) + 1) + 15

    def handle_restart(self) -> None:
        """Do a requested restart (run()'s main thread, between supervisor ticks)."""
        with self._lock:
            request, self._restart_request = self._restart_request, None
            stopping = self._stopping
        if request is None:
            return
        try:
            if stopping:
                request.finish(error="Polder is stopping")
                return
            request.finish(names=self._restart(request.config))
        except Exception as exc:  # the supervisor must outlive a failing restart
            err(f"restart for {request.config} failed: {type(exc).__name__}: {exc}")
            request.finish(error=f"{type(exc).__name__}: {exc}")
        finally:
            with self._lock:
                self._restarting = False

    def _restart(self, config: str) -> list[str]:
        """Restart every running service whose `requires_config` is ``config``; their names.

        Each is stopped as the stop protocol stops it, after its index run if one still goes
        on (an index run of the previous folder must not finish after the change), and started
        again with the same command and environment (this run's keys and tokens). A service
        whose port is still taken after the stop is not started: whatever holds the port may
        still write its data, which a new start would recover from. It stays down until the
        usual crash backoff starts it again. Raises when a port is still taken, a start fails,
        or Polder began to stop; the job then says to restart Polder, and /index is refused
        until a restart of these services succeeds.
        """
        wanted = _config_key(config)
        specs = dict(self.selected)
        # Only running services: one in crash backoff reads the new config at its next start.
        targets = [
            r
            for r in self.runners
            if r.running and _config_key(specs.get(r.name, {}).get("requires_config")) == wanted
        ]
        if not targets:
            info(f"{config} changed; no running service reads it")
            return []
        names = [r.name for r in targets]
        with self._lock:
            runs = [run for name, run in self.index_runs.items() if name in names and run.running]
        info(f"{config} changed: restarting {', '.join(names)}")
        to_stop = [*targets, *runs]
        stop_in_order(
            to_stop,
            grace_s=self.grace_s,
            step_s=self.options.step_s,
            clean_stop=Service.request_clean_stop,
            hard_stop=Service.hard_stop,
            reason="config change",
            log=info,
        )
        for r in to_stop:
            r.sweep_group()
        busy = self._wait_for_free_ports(targets)
        failed: list[str] = []
        stopped_by_stop: list[str] = []
        for r in targets:
            r.restart_at = None
            r.gave_up = False
            if r.name in busy:
                warn(f"{r.name}: its port is still in use after the stop; it stays down")
                if not r.running:  # one that outlived even the kill: supervision sees it exit
                    # Reaped by the stop, but a child of it may still hold the port with the
                    # previous folder (`uv` on Windows): no backoff start next to it, whose
                    # startup recovery would touch that child's data. The job says to restart.
                    r.proc = None
                    r.gave_up = True
                continue
            with self._lock:
                stopping = self._stopping
            if stopping:  # a stop began meanwhile: start nothing it would have to stop again
                stopped_by_stop.append(r.name)
                continue
            if not r.start():
                failed.append(r.name)
                _on_exit(r, -1, time.monotonic)  # the usual backoff, as supervise_tick does
        with self._lock:
            # Only the index runs stopped here: one started meanwhile is not forgotten.
            for name, run in list(self.index_runs.items()):
                if any(run is stopped for stopped in runs):
                    del self.index_runs[name]
                    self._index_pipeline.pop(name, None)
                    self._index_rc.pop(name, None)
            for name in names:
                self._index_via_agent.pop(name, None)
            left = {*busy, *failed, *stopped_by_stop}
            self._restart_failed.difference_update(n for n in names if n not in left)
            self._restart_failed.update(left)
        problems: list[str] = []
        if busy:
            problems.append(f"port still in use: {', '.join(busy)}")
        if failed:
            problems.append(f"could not start: {', '.join(failed)}")
        if stopped_by_stop:
            problems.append(f"not started, Polder is stopping: {', '.join(stopped_by_stop)}")
        if problems:
            raise RuntimeError("; ".join(problems))
        info(f"restarted {', '.join(names)}")
        return names

    def _wait_for_free_ports(self, runners: list[Service]) -> list[str]:
        """Wait up to the grace period until no one listens on the ports of ``runners`` any
        more; the names whose port is still taken. A console run on Windows stops a `uv`
        service with TerminateProcess, which may leave its Python behind for a moment."""
        specs = dict(self.selected)
        ports = {r.name: service_port(specs.get(r.name, {})) for r in runners}
        deadline = time.monotonic() + self.grace_s
        while True:
            busy = [
                name
                for name, port in ports.items()
                if port is not None and is_listening(f"127.0.0.1:{port}", timeout_s=0.3)
            ]
            if not busy or time.monotonic() >= deadline:
                return busy
            time.sleep(0.2)

    def stop(self, reason: str) -> tuple[int, dict[str, Any]]:
        self.request_stop(reason)
        budget = self.grace_s + self.options.step_s * len(self.stoppable) + 15
        if not self._report_ready.wait(budget) or self._report is None:
            return 202, {"status": "stopping"}
        return 200, {"status": "stopped", "report": self._report.to_dict()}

    def index(self, retry_failed: bool = False) -> tuple[int, dict[str, Any]]:
        """Start an index run in every agent that can index.

        ``retry_failed`` (#402): the run also parses the files whose last parse failed. An
        agent whose `index:` block has no `retry_query` or `retry_arg` for the way it is
        started does not start (a plain run would not be what was asked for). The answer
        carries ``"retry_failed": true`` so a client can tell a supervisor that ignores the
        request (an older one) from one that honored it.
        """
        if self._stopping:
            return 409, {"error": "Polder is stopping"}
        with self._lock:
            restarting, left_behind = self._restarting, bool(self._restart_failed)
        if restarting or self.jobs.running_kind() == "filesystem-root":
            # The agent still has the previous folder until the job's restart step is done.
            return 409, {"error": "the documents folder is changing; index once that is done"}
        if left_behind:
            return 409, {
                "error": "the documents agent may still read the previous folder: restart Polder"
            }
        candidates = [(n, s) for n, s in self.selected if s.get("index")]
        if not candidates:
            started = ", ".join(r.name for r in self.runners) or "nothing"
            return 409, {
                "error": "no agent that can index runs in this Polder (started: "
                f"{started}). Start Polder with the filesystem agent; `polder doctor` "
                "shows why an agent does not start."
            }
        by_name = {r.name: r for r in self.runners}
        results: list[dict[str, Any]] = []
        for name, spec in candidates:
            runner = by_name.get(name)
            if runner is None:
                why = self.skipped.get(name, "it was not started")
                results.append({"service": name, "status": "not-running", "error": why})
            elif not runner.running:
                results.append(
                    {"service": name, "status": "not-running", "error": f"{name} is not running"}
                )
            else:
                results.append(self._trigger(name, spec, retry_failed))
        statuses = {r["status"] for r in results}
        if "started" in statuses:
            code = 202
        elif "already-running" in statuses:
            code = 200
        else:
            return 409, {"error": refused_index_summary(results), "results": results}
        record_index_started()  # outside the lock: a random temporary name per write
        return code, {"results": results, **({"retry_failed": True} if retry_failed else {})}

    def _trigger(
        self, name: str, spec: dict[str, Any], retry_failed: bool = False
    ) -> dict[str, Any]:
        block = index_block(name, spec) or {}
        port = service_port(spec)
        env = {**os.environ, **(spec.get("env") or {})}
        key = str(env.get(block.get("api_key_env") or "", "")).strip()
        run_path = block.get("run_path") or ""
        if retry_failed and run_path and not block.get("retry_query"):
            run_path = ""  # no way to ask this agent to retry: the pipeline decides below
        elif retry_failed and run_path:
            run_path = f"{run_path}?{block['retry_query']}"
        # The run the agent knows now, so the one started below is told apart from it.
        before = agent_index_run(port) if port else None
        if key and port and run_path:
            url = f"http://127.0.0.1:{port}{run_path}"
            shown = run_path.split("?", 1)[0]
            try:
                status, body = _post_loopback(url, {"X-API-Key": key})
            except OSError as exc:
                warn(f"{name}: {shown} did not answer ({type(exc).__name__})")
            else:
                if 200 <= status < 300:
                    answer = str(body.get("status") or "started")
                    run = IndexRun(datetime.now().astimezone().isoformat(timespec="seconds"))
                    with self._lock:
                        self._index_via_agent[name] = run
                        old = self.index_runs.get(name)
                        if old is not None and old.proc is None:  # an ended pipeline run
                            del self.index_runs[name]
                            self._index_pipeline.pop(name, None)
                            self._index_rc.pop(name, None)
                    joined = answer == "already-running" and before and before.state == "running"
                    self._follow_index_run(name, run, port, AgentRun(None) if joined else before)
                    info(f"index: {name} answered {answer} ({shown})")
                    result: dict[str, Any] = {"service": name, "status": answer, "via": "agent"}
                    retrying = body.get("files_to_retry")
                    if (
                        isinstance(retrying, int)
                        and not isinstance(retrying, bool)
                        and retrying >= 0
                    ):
                        result["files_to_retry"] = retrying
                    return result
                warn(f"{name}: {shown} answered HTTP {status}")
        pipeline = block.get("pipeline") or ""
        if not pipeline:
            return {"service": name, "status": "failed", "error": "no pipeline configured"}
        if retry_failed and not block.get("retry_arg"):
            return {
                "service": name,
                "status": "failed",
                "error": "it cannot retry failed files",
            }
        with self._lock:
            if self._stopping:
                return {"service": name, "status": "not-running", "error": "Polder is stopping"}
            current = self.index_runs.get(name)
            if current is not None and current.running:
                return {"service": name, "status": "already-running", "via": "pipeline"}
            try:
                resolved = _resolve_uv(
                    f"{name}-index",
                    {
                        "command": pipeline,
                        "args": [block["retry_arg"]] if retry_failed else [],
                        "env": env_of(spec),
                    },
                )
            except (FileNotFoundError, ValueError) as exc:
                return {"service": name, "status": "failed", "error": str(exc)}
            process = Service(f"{name}-index", resolved, new_group=self.options.detached)
            if not process.start():
                return {"service": name, "status": "failed", "error": "could not start"}
            self.index_runs[name] = process
            self._index_rc.pop(name, None)  # the previous run's
            run = IndexRun(datetime.now().astimezone().isoformat(timespec="seconds"))
            self._index_pipeline[name] = run
        # The pipeline exits 0 when single files failed; only the agent's status counts those.
        self._follow_index_run(name, run, port, before)
        retrying = " (retrying failed files)" if retry_failed else ""
        info(f"index: started {pipeline} for {name}{retrying}")
        return {"service": name, "status": "started", "via": "pipeline"}

    def _follow_index_run(
        self, name: str, run: IndexRun, port: int | None, before: AgentRun | None
    ) -> None:
        """Follow ``run`` in the agent's status until it ends, in a thread of its own.

        ``before`` is the run the agent named before this one started. Without it (the agent has
        no usable status) the last run could be taken for this one, so nothing is followed.
        """
        if port is None or before is None:
            return
        threading.Thread(
            target=self._poll_index_run,
            args=(name, run, port, before.id),
            name=f"index-status-{name}",
            daemon=True,
        ).start()

    def _poll_index_run(self, name: str, run: IndexRun, port: int, known: int | str | None) -> None:
        give_up = time.monotonic() + INDEX_APPEAR_S
        appeared = False
        while not self._index_watch_stop.wait(INDEX_POLL_S):
            with self._lock:
                current = (self._index_via_agent.get(name), self._index_pipeline.get(name))
            if not any(run is one for one in current):
                return  # a newer run took its place, or a restart or reload forgot it
            found = agent_index_run(port)
            if found is not None and found.id is not None and (appeared or found.id != known):
                appeared = True
                if found.state != "running":
                    with self._lock:  # both at once: a reader never sees the end without the count
                        run.state, run.files_failed = found.state, found.files_failed
                    info(f"index: {name} says {found.state} (files failed: {found.files_failed})")
                    return
                run.state = found.state
            elif not appeared and time.monotonic() > give_up:
                return


def env_of(spec: dict[str, Any]) -> dict[str, str]:
    """A spec's `env:` block as strings."""
    return {str(k): str(v) for k, v in (spec.get("env") or {}).items()}


def refused_index_summary(results: list[dict[str, Any]]) -> str:
    """One sentence for a refused index request: every agent's reason, by name.

    The gateway and ``polder index`` show a top-level ``error``; the per-agent ``results``
    stay in the answer as well.
    """
    reasons: list[str] = []
    for result in results:
        name = str(result.get("service") or "")
        why = str(result.get("error") or result.get("status") or "unknown")
        reasons.append(why if why.startswith(name) else f"{name}: {why}")
    return "no agent could start indexing: " + "; ".join(reasons)


def record_index_started(now: datetime | None = None) -> Path | None:
    """Write when an index run started to ``index-state.json`` next to ``state.json``.

    The setup status (``index_started``) and ``polder doctor`` read it: without it, a finished
    setup has never indexed anything. Written as ``run.json`` is (:func:`write_run_file`): a
    temporary file with a random name, created exclusively and owner-only (0600 where the
    system has file modes), then a rename; the temporary file is removed on any failure. Two
    requests at once therefore need no lock. A failure is a warning and never fails the index
    request: on Windows, a reader that holds the file open at that moment can make the rename
    fail, and then this run is not recorded (harmless: the next index run records it).
    Returns the file, or None when it could not be written.
    """
    started_at = (now or datetime.now().astimezone()).isoformat(timespec="seconds")
    try:
        path = index_state_file(os.environ, REPO_ROOT)
        ensure_private_dir(path.parent)
        fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    except (OSError, DataDirError) as exc:
        warn(f"could not record that indexing started: {exc}")
        return None
    temporary = Path(name)
    try:
        # Wrapped at once, so the file is closed before the cleanup below (Windows cannot
        # remove an open file).
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            if hasattr(os, "fchmod"):
                os.fchmod(out.fileno(), 0o600)
            json.dump({"index_started_at": started_at}, out, indent=2)
            out.write("\n")
        os.replace(temporary, path)
    except BaseException as exc:
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)
        if not isinstance(exc, OSError):
            raise
        warn(f"could not record that indexing started: {exc}")
        return None
    return path


def stop_after_console(
    services: list[Service],
    interrupted: bool,
    grace_s: float,
    force: threading.Event,
    reason: str = "",
) -> StopReport:
    """The console stop: let a Ctrl+C finish, then stop what still runs, and report it.

    A service whose process is still known was running when the stop began (the supervisor
    loop forgets a process only when it noticed the exit, and not while stopping), so one that
    already exited on the Ctrl+C counts as stopped cleanly, not as already stopped.
    """
    report = StopReport(reason=reason)
    ours = [r for r in services if r.proc is not None]
    report.not_running = [r.name for r in services if r.proc is None]
    running = [r for r in ours if r.running]
    leftovers = let_services_exit(running, grace_s, force) if interrupted else running
    for r in services:
        outcome = r.stop()
        if r in ours:
            if r in leftovers and (interrupted or outcome == "killed"):
                report.killed.append(r.name)
            else:
                report.clean.append(r.name)
    return report


# How a skip reason starts when the service could not be resolved (a missing llama-server or
# model, a model that does not match its pin). `polder start` reads it as
# polder_launcher.cli.CONFIG_PROBLEM_PREFIX (#388); change both together.
CONFIG_PROBLEM_PREFIX = "configuration problem: "


@dataclass
class Planned:
    """The services to start, and the ones skipped with the reason why."""

    runners: list[Service]
    skipped: list[str]
    skip_reasons: dict[str, str]


def plan_services(services_to_run: list[tuple[str, dict[str, Any]]], detached: bool) -> Planned:
    """A Service for each selected service that can start (nothing is started yet).

    Raises ValueError for an invalid restart policy.
    """
    runners: list[Service] = []
    skipped: list[str] = []
    # Why each skipped service does not run (for the control channel's status).
    skip_reasons: dict[str, str] = {}
    for name, spec in services_to_run:
        policy = parse_restart_policy(name, spec)
        # The gateway would not query this agent (its folder or manifest is skipped, or it is
        # not enabled): do not start it either, and say why.
        manifest_skip = str(spec.get(MANIFEST_SKIP) or "")
        if manifest_skip:
            warn(f"{name} skipped: {manifest_skip}")
            skipped.append(name)
            skip_reasons[name] = manifest_skip
            continue
        # An agent without a configuration of its own would start on the example
        # placeholders. Say which file to create and move on.
        env = {**os.environ, **(spec.get("env") or {})}
        needed = missing_config_file(spec, environ=env)
        if needed:
            target = config_target(needed, env)
            info(
                f"{name} skipped: {target} does not exist; copy "
                f"{config_example_target(needed, env)} to it, "
                "edit it, and restart run-all to start this agent"
            )
            skipped.append(name)
            skip_reasons[name] = f"{target} does not exist"
            continue
        # No configured service uses it (`needed_when:`): do not start a program for nothing.
        unneeded = unneeded_skip(name, spec)
        if unneeded:
            info(f"{name} skipped: {unneeded}")
            skipped.append(name)
            skip_reasons[name] = unneeded
            continue
        # Something else already serves this port (for example the Ollama tray app):
        # leave it alone and do not supervise it either.
        if policy.skip_if_listening and is_listening(policy.skip_if_listening):
            info(
                f"{name} skipped: {policy.skip_if_listening} is already listening "
                "(is another instance or the tray app running?)"
            )
            skipped.append(name)
            skip_reasons[name] = f"{policy.skip_if_listening} is already served by another program"
            continue
        # An optional service that is not installed: Polder runs without it.
        not_installed = optional_skip(name, spec)
        if not_installed:
            info(f"{name} skipped: {not_installed} (optional)")
            skipped.append(name)
            skip_reasons[name] = not_installed
            continue
        try:
            resolved = resolve_command(name, spec)
        except (FileNotFoundError, ValueError, KeyError) as exc:
            err(f"{name}: {CONFIG_PROBLEM_PREFIX}{exc}")
            skip_reasons[name] = f"{CONFIG_PROBLEM_PREFIX}{exc}"
            continue
        runners.append(Service(name, resolved, policy, new_group=detached))
    return Planned(runners, skipped, skip_reasons)


def run(
    services_to_run: list[tuple[str, dict[str, Any]]],
    shutdown_grace_s: float = DEFAULT_SHUTDOWN_GRACE_S,
    use_job: bool = True,
    control: ControlOptions | None = None,
) -> int:
    if not services_to_run:
        warn("no services to start (filters left the set empty)")
        return 0

    detached = control is not None and control.detached
    try:
        planned = plan_services(services_to_run, detached=detached)
    except ValueError as exc:
        err(f"configuration problem: {exc}")
        return 1
    runners, skipped, skip_reasons = planned.runners, planned.skipped, planned.skip_reasons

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
    # A stop without a console (control channel, parent exit, SIGTERM): the stop protocol.
    ordered_stop = threading.Event()
    # Windows console without a usable console event: the services can only be terminated.
    terminate_only = threading.Event()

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
            info("shutdown requested (SIGTERM); stopping the services one by one")
            ordered_stop.set()
        shutdown_requested.set()

    def _request_stop(reason: str) -> None:
        """A stop through the control channel or because the parent exited."""
        note_stop_reason(reason)
        if shutdown_requested.is_set():
            return  # a stop is already under way; the caller waits for its report
        if IS_WINDOWS and not detached:
            # The services share this console and cannot be reached one by one: do what a
            # Ctrl+C does. run-all's own Ctrl+C handling then takes over.
            ok, why = send_console_ctrl_c()
            if ok:
                info(f"stop requested ({reason}); Ctrl+C sent to this console")
                return
            warn(
                f"could not send Ctrl+C to this console ({why}); the services are terminated "
                "without their clean shutdown"
            )
            terminate_only.set()
        info(f"stop requested ({reason}); stopping the services one by one")
        ordered_stop.set()
        shutdown_requested.set()

    # SIGINT works on both Windows and Unix; SIGTERM is Unix-only.
    signal.signal(signal.SIGINT, _request_shutdown)
    if not IS_WINDOWS:
        signal.signal(signal.SIGTERM, _request_shutdown)

    specs = dict(services_to_run)
    busy = warn_busy_ports([(r.name, specs[r.name]) for r in runners])
    if busy and detached:
        err(
            f"port(s) already in use for {', '.join(busy)}; nothing is started. Stop the "
            "program that holds them (an earlier Polder: `polder stop`), then start again."
        )
        return EXIT_PORTS_BUSY

    supervisor: SupervisorControl | None = None
    if control is not None:
        supervisor = SupervisorControl(
            runners, services_to_run, skip_reasons, control, shutdown_grace_s, _request_stop
        )
        try:
            opened = supervisor.open()
        except OSError as exc:
            opened = False
            (err if detached else warn)(f"control channel not opened: {exc}")
        if detached and not opened:
            err("--detached needs the control channel; nothing is started")
            return 1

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
    if supervisor is not None:
        supervisor.tick()  # run.json names the services' groups from now on (ADR 0016)

    if detached:
        info(f"all {len(runners)} services launched; `polder stop` stops them")
    else:
        info(
            f"all {len(runners)} services launched; Ctrl+C to stop (a second Ctrl+C is a hard stop)"
        )

    # Supervisor loop: poll for early exits and the shutdown flag.
    try:
        while not shutdown_requested.is_set():
            time.sleep(0.5)
            supervise_tick(runners, shutdown_requested.is_set)
            if supervisor is not None:
                supervisor.tick()
                supervisor.handle_reload()
                supervisor.handle_restart()
            if not any_alive(runners):
                note_stop_reason("all services stopped")
                err("all services exited; nothing left to supervise")
                return 1
    finally:
        if supervisor is not None:
            supervisor.begin_stop()
        everything = supervisor.stoppable if supervisor is not None else runners
        alive_at_stop = [r for r in everything if r.running]
        if ordered_stop.is_set() and not interrupted.is_set():
            report = stop_in_order(
                everything,
                grace_s=shutdown_grace_s,
                step_s=control.step_s if control is not None else DEFAULT_STOP_STEP_S,
                clean_stop=Service.request_clean_stop,
                hard_stop=Service.hard_stop,
                reason=_stop_reason,
                log=info,
            )
            if terminate_only.is_set():
                # TerminateProcess is no clean stop, however fast the service went away.
                report.killed[:0], report.clean = report.clean, []
        else:
            report = stop_after_console(
                everything, interrupted.is_set(), shutdown_grace_s, force_stop, _stop_reason
            )
        # Only groups whose leader ran when the stop began: the leader was reaped during the
        # stop, seconds ago. A process forgotten earlier is never signalled (its pid may be
        # reused).
        for r in alive_at_stop:
            r.sweep_group()
        info(f"stop report: {report.summary()}")
        if supervisor is not None:
            supervisor.finish(report)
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
    marked as such, and a service with `needed_when:` says it starts only when used.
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
        if spec.get("needed_when"):
            needed_for = str(spec.get("needed_for") or "").strip()
            bind += f"  [only when used: {needed_for or 'needed_when'}]"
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
    Identical hints (for example "uv not found" for every agent) are reported once. An
    optional service that is not installed, and one no configured service needs
    (`needed_when:`), are left out: run-all skips them with a notice.
    """
    missing: list[str] = []
    seen: set[str] = set()
    for name, spec in selected:
        handler = SERVICE_TYPES.get(str(spec.get("type")))
        if handler is None:
            continue  # resolve_command reports the unknown type
        if spec.get(MANIFEST_SKIP):
            continue  # skipped with its reason, see plan_services
        # Quiet: plan_services evaluates it again and gives the warning once.
        if unneeded_skip(name, spec, log=lambda _message: None) or optional_skip(name, spec):
            continue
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
        err(f"--prod: cannot build: {_pnpm_missing_hint()}")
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
    if detect_bundle(REPO_ROOT).bundle is not None:
        # A bundle ships the built web app and has neither its sources nor pnpm.
        index = REPO_ROOT / WEB_BUILD_ROOT / "index.html"
        if index.is_file():
            info(f"web app: the bundle's build in {WEB_BUILD_ROOT.as_posix()}")
        else:
            warn(f"web app: the bundle has no {index}; the gateway serves the API only")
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
        err(f"web app: cannot build: {_pnpm_missing_hint()}")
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


class NoRecordedProfile(ProfileError):
    """`--profile auto` and nothing recorded yet: run-all starts in setup mode."""


def recorded_profile_id(detect: Callable[[], Any] | None = None) -> str:
    """`--profile auto`: the profile tools/setup.py recorded in state.json for this computer.

    The recorded profile always applies: when the hardware changed since it was chosen,
    run-all says so and keeps it (it never switches on its own). Raises NoRecordedProfile (a
    ProfileError) when nothing is recorded yet, and ProfileError for an unreadable file.
    """
    path = state_file()
    state = read_profile_state(path)
    if state is None:
        raise NoRecordedProfile(
            f"--profile auto: no profile recorded in {path}. Run "
            f"`{setup_command(AUTO_PROFILE, IS_WINDOWS)}` once, or pass --profile <id>."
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


def _launch_id(value: str) -> str:
    """argparse type of --launch-id: 32 to 128 lowercase hex digits (exit code 2 otherwise)."""
    if not valid_nonce(value):
        raise argparse.ArgumentTypeError("must be 32 to 128 lowercase hex digits")
    return value


def pin_project_root(environ: Any = None) -> str:
    """Set ``POLDER_ROOT`` to REPO_ROOT when it is unset; a problem text when it names another.

    run-all applies the manifests under REPO_ROOT (add_agent_services), and the gateway it starts
    discovers agents under ``POLDER_ROOT``: the two must be the same installation.
    """
    env = os.environ if environ is None else environ
    configured = str(env.get(ENV_ROOT) or "").strip()
    if not configured:
        env[ENV_ROOT] = str(REPO_ROOT)
        return ""
    try:
        same = os.path.normcase(str(Path(configured).expanduser().resolve())) == os.path.normcase(
            str(REPO_ROOT.resolve())
        )
    except (OSError, RuntimeError):
        same = False
    if same:
        return ""
    return (
        f"{ENV_ROOT} is {configured}, but this run-all belongs to {REPO_ROOT}: start the "
        f"run-all of that installation, or unset {ENV_ROOT}"
    )


def print_preflight(selected: list[tuple[str, dict[str, Any]]], profile_id: str) -> None:
    """Print the preflight report as one line of JSON, last on stdout: what a launcher reads."""
    skipped_agents = agent_discovery.admit_agents(REPO_ROOT)[1]
    report = preflight_report(selected, profile_id, agents_skipped=skipped_agents)
    print(json.dumps(report), flush=True)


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
            f"run `{setup_invocation(IS_WINDOWS)}` first (workspace dependencies, llama.cpp, "
            "models) before launching services. Without this flag, missing prerequisites are only "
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
        default=None,
        metavar="SECONDS",
        help=(
            "after Ctrl+C or a stop, how long services may take to shut down on their own "
            "before they are killed (default: shutdown.grace_s in the inventory, else "
            f"{DEFAULT_SHUTDOWN_GRACE_S:.0f})"
        ),
    )
    parser.add_argument(
        "--preflight",
        action="store_true",
        help=(
            "check what would start (configuration, prerequisites, ports and who holds them) "
            "and print it as one line of JSON; starts nothing. `polder start` and "
            "`polder doctor` use it."
        ),
    )
    control = parser.add_mutually_exclusive_group()
    control.add_argument(
        "--detached",
        action="store_true",
        help=(
            "run without a console, as `polder start` does: every service gets a process "
            "group of its own so a stop reaches it, a port that is already taken stops "
            f"run-all before anything starts (exit code {EXIT_PORTS_BUSY}), and the control "
            "channel is required"
        ),
    )
    control.add_argument(
        "--no-control",
        action="store_true",
        help="open no control channel and write no run.json (`polder status` and `stop` "
        "do not reach this run)",
    )
    parser.add_argument(
        "--parent-pid",
        type=int,
        default=None,
        metavar="PID",
        help="stop, as `polder stop` does, when process PID exits (for a launcher that owns "
        "run-all)",
    )
    parser.add_argument(
        "--launch-id",
        type=_launch_id,
        default=None,  # not "": argparse would pass a string default through the check
        metavar="HEX",
        help="written into run.json, so the launcher that started this run recognizes it "
        "(32 to 128 lowercase hex digits; `polder start` passes one)",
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

    # Every child, the profile and polder.yaml lookups, and the gateway's agent discovery use
    # this installation: the one that holds this run-all and whose manifests it applied.
    root_problem = pin_project_root()
    if root_problem:
        err(root_problem)
        return 1

    # Only the gateway gets the control channel's address and token, from this run (#48): an
    # inherited pair would otherwise reach every service and job.
    for name in (ENV_CONTROL_URL, ENV_CONTROL_TOKEN):
        os.environ.pop(name, None)
    # Likewise the llama-server API key: the children get this run's key (#53), made below.
    os.environ.pop(ENV_LLAMA_API_KEY, None)
    # And the document-tools token: only the flagged children get this run's (#120).
    os.environ.pop(ENV_DOCUMENT_TOOLS_TOKEN, None)
    document_tools_token()
    # And the projects token: only the flagged children get this run's.
    os.environ.pop(ENV_FILESYSTEM_PROJECTS_TOKEN, None)
    projects_token()
    # And this run's Python: only the gateway gets it (child_env), never an inherited value
    # (Polder.cmd sets it for the launcher, so every service would otherwise inherit it).
    os.environ.pop(ENV_POLDER_PYTHON, None)
    # Loopback is never proxied, for every child: services, setup jobs and builds (#53).
    no_proxy = with_loopback_no_proxy(dict(os.environ))
    for name in ("NO_PROXY", "no_proxy"):
        if name in no_proxy:
            os.environ[name] = no_proxy[name]

    machine_profile = os.environ.get(ENV_PROFILE, "").strip()
    profile_id = (args.profile or machine_profile).strip()
    # `--profile auto` before setup recorded a profile: start what the setup wizard needs.
    setup_mode = False
    no_profile: NoRecordedProfile | None = None
    if profile_id == AUTO_PROFILE:
        try:
            profile_id = recorded_profile_id()
        except NoRecordedProfile as exc:
            setup_mode, profile_id, no_profile = True, "", exc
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
            profile_parallel(ACTIVE_PROFILE)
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
    if no_profile is not None and not offers_setup(config_path):
        # An inventory without a setup service: `--profile auto` needs a recorded profile.
        err(str(no_profile))
        return 1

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
        services = apply_mode_overrides(add_agent_services(load_services(config_path)), mode)
    except ValueError as exc:
        err(str(exc))
        return 1

    if args.list:
        return cmd_list(services, mode=mode, profile=ACTIVE_PROFILE)

    try:
        logging_config = load_logging_config(config_path, DEFAULT_CONFIG)
        shutdown = load_shutdown_config(config_path, DEFAULT_CONFIG)
    except ValueError as exc:
        err(str(exc))
        return 1
    grace_s = shutdown.grace_s if args.shutdown_grace is None else args.shutdown_grace
    sink: DailyFileSink | None = None
    if args.detached:
        set_detached_console(True)
    if not args.preflight:
        sink = start_file_log(
            args.log_dir,
            logging_config,
            f"run-all started (pid={os.getpid()}, profile={profile_id or '-'}, "
            f"mode={mode or 'default'}, inventory={config_path.name})",
            fallback=logs_dir("run-all"),
        )
        enable_crash_diagnostics(sink)
        if args.detached and sink is not None:
            print(f"[run-all] output continues in {sink.config.directory}", flush=True)
    # After the .env file, which may set POLDER_LLAMA_API_KEY_FILE, and once the log is open: an
    # unusable key file gets a warning.
    llama_api_key()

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
        validate_selection(selected, ACTIVE_PROFILE)
        bind_needed_when(selected, services, only_set)
    except ValueError as exc:
        err(f"{config_path.name}: {exc}")
        return 1

    if setup_mode:
        selected = [(name, spec) for name, spec in selected if spec.get("setup")]
        if not selected:
            err(
                f"--profile auto: no profile recorded in {state_file()} yet, and no selected "
                f"service in {config_path.name} has `setup: true` to run the setup with. Run "
                f"`{setup_command(AUTO_PROFILE, IS_WINDOWS)}` once, or pass --profile <id>."
            )
            return 1
        info(
            f"setup mode: no profile recorded in {state_file()} yet; starting only "
            f"{', '.join(name for name, _spec in selected)} (`setup: true`). Finish the setup "
            "in the browser; Polder then starts the other services."
        )
        if args.no_control:
            warn("setup mode with --no-control: the setup wizard cannot run its steps")

    # Before the prerequisite check: a service this machine's role does not run needs
    # no binary or model here, so its absence is no hint worth printing.
    if selected:
        selected = skip_for_role(selected, ACTIVE_PROFILE)
        if not selected:
            info("every selected service was skipped; nothing to start")
            if args.preflight:
                print_preflight([], profile_id)
            return 0

    if args.preflight:
        print_preflight(selected, profile_id)
        return 0

    if args.allow_network_bootstrap:
        warn(
            "--allow-network-bootstrap: setting HF_HUB_OFFLINE=0 for this run. "
            "Re-run without the flag once the model caches are warm."
        )
        allow_network_bootstrap(selected)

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
                f"run `{setup_invocation(IS_WINDOWS)}` once, or re-run this command with "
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

    control_options = None
    if not args.no_control:
        control_options = ControlOptions(
            detached=args.detached,
            parent_pid=args.parent_pid,
            profile=profile_id,
            gateway_url=gateway_url(selected),
            step_s=shutdown.step_s,
            log_dir=str(sink.config.directory) if sink is not None else "",
            launch_id=args.launch_id or "",
            setup_mode=setup_mode,
            reselect=lambda: reselect_services(
                config=args.config,
                mode=mode,
                only=only_set,
                skip=skip_set,
                allow_network=args.allow_network_bootstrap,
            ),
        )
    return run(selected, shutdown_grace_s=grace_s, control=control_options)


def reselect_services(
    *,
    config: str,
    mode: str,
    only: set[str] | None,
    skip: set[str],
    allow_network: bool,
) -> tuple[str, list[tuple[str, dict[str, Any]]]]:
    """For POST /reload: the recorded profile and the services to run with it.

    The same steps main() takes for `--profile auto`, with the options of this run. The
    profile becomes the active one (POLDER_PROFILE for every child started from now on) only
    once everything checks out. Raises ProfileError (nothing recorded, or an unusable profile)
    or ValueError (an invalid inventory).
    """
    global ACTIVE_PROFILE
    profile_id = recorded_profile_id()
    profile = load_profile(profile_id)
    profile_gpu_layers(profile)
    profile_parallel(profile)
    config_path = _resolve_config_path(config, profile_id)
    services = apply_mode_overrides(add_agent_services(load_services(config_path)), mode)
    selected = filter_services(services, only & set(services) if only else None, skip)
    try:
        validate_selection(selected, profile)
        bind_needed_when(selected, services, only)
    except ValueError as exc:
        raise ValueError(f"{config_path.name}: {exc}") from exc
    ACTIVE_PROFILE = profile
    os.environ[ENV_PROFILE] = profile_id
    for line in summary_lines(profile):
        info(line)
    selected = skip_for_role(selected, profile)
    if allow_network:
        allow_network_bootstrap(selected)
    for item in _missing_prereqs(selected):
        warn(f"missing prerequisite: {item}")
    return profile_id, selected


def offers_setup(config_path: Path) -> bool:
    """Whether a service of the inventory has `setup: true` (an unreadable one: main() says so)."""
    try:
        services = load_services(config_path)
    except (OSError, ValueError, yaml.YAMLError):
        return True
    return any(isinstance(spec, dict) and spec.get("setup") for spec in services.values())


def validate_selection(selected: list[tuple[str, dict[str, Any]]], profile: Profile | None) -> None:
    """Check every selected service's keys before anything starts; raises ValueError."""
    for name, spec in selected:
        parse_restart_policy(name, spec)
        service_roles(name, spec)
        index_block(name, spec)
        needed_when_rules(name, spec)
        waits = spec.get("start_waits", False)
        if not isinstance(waits, bool):
            raise ValueError(f"{name}: start_waits must be true or false, not {waits!r}")
        if waits and service_port(spec) is None:
            # GET /status says whether a port answers: without one it never does.
            raise ValueError(f"{name}: start_waits needs a port")
        if spec.get("type") == "llama-server":
            try:
                llama_settings(spec, profile)
            except ValueError as exc:
                raise ValueError(f"{name}: {exc}") from exc


def allow_network_bootstrap(selected: list[tuple[str, dict[str, Any]]]) -> None:
    """--allow-network-bootstrap: HF_HUB_OFFLINE=0 in every selected service's env.

    One-shot escape hatch for the offline default. Only the in-memory spec changes; the YAML
    stays canonical. An explicit "0" instead of removing the variable: the entry points pin
    the offline default with os.environ.setdefault("HF_HUB_OFFLINE", "1"), which an absent
    variable cannot override and an explicit "0" can.
    """
    for _name, spec in selected:
        env_block = spec.get("env")
        if not isinstance(env_block, dict):
            env_block = {}
            spec["env"] = env_block
        env_block["HF_HUB_OFFLINE"] = "0"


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
