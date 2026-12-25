"""`polder doctor`: check what Polder needs, and say in plain words how to fix what is missing."""

from __future__ import annotations

import errno
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import unicodedata
from collections.abc import Callable, Mapping, Sequence, Set
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePath, PureWindowsPath
from typing import Any, cast

import yaml

from polder_launcher import shortcut
from polder_launcher.client import ChannelError, ControlClient, SupervisorState, find_supervisor
from polder_launcher.layout import (
    BUNDLE_COMMAND_POSIX,
    BUNDLE_ENTRY_WINDOWS,
    CHECKOUT_COMMAND,
    Installation,
)
from polder_launcher.runall import Preflight, Runner, preflight
from polder_sdk import paths, winacl
from polder_sdk.bundle import Bundle
from polder_sdk.model_fit import DOES_NOT_FIT, check_profile_fit
from polder_sdk.profile import (
    ProfileError,
    check_recorded_profile,
    read_profile_state,
)
from polder_sdk.profile import setup_command as sdk_setup_command
from polder_sdk.runfile import RunInfo, private_file_problems

OK, WARN, PROBLEM = "ok", "warning", "problem"


def _is_windows() -> bool:
    return os.name == "nt"


def setup_command(profile: str, windows: bool | None = None) -> str:
    """The command that runs setup with ``profile`` on this platform, or on ``windows`` if set."""
    return sdk_setup_command(profile, _is_windows() if windows is None else windows)


def setup_auto(windows: bool | None = None) -> str:
    """The command that runs setup in a checkout, for the platform this runs on (or ``windows``)."""
    return setup_command("auto", windows)


def bundle_entry(installation: Installation, *, windows: bool | None = None) -> str | None:
    """A bundle's double-click entry (``.\\Polder.cmd``, ``./Polder.command``); None in a checkout.

    In a bundle, setup runs in the browser (#48): the first start opens the setup wizard, so the
    advice names the entry instead of ``tools/setup.py``.
    """
    if not installation.bundle.is_bundle:
        return None
    is_windows = _is_windows() if windows is None else windows
    return BUNDLE_ENTRY_WINDOWS if is_windows else BUNDLE_COMMAND_POSIX


def _in_browser(entry: str, verb: str = "start") -> str:
    """The bundle's way to run setup, as the rest of a sentence."""
    return f"{verb} Polder with `{entry}` and finish the setup in the browser"


@dataclass(frozen=True)
class Check:
    level: str  # ok | warning | problem
    text: str
    fix: str = ""


def find_uv(env: Mapping[str, str], which: Callable[[str], str | None]) -> list[str] | None:
    """uv as run-all finds it: ``POLDER_UV_BIN``, ``uv`` on PATH, ``~/.local/bin/uv``."""
    configured = env.get("POLDER_UV_BIN", "").strip()
    if configured:
        path = Path(configured).expanduser()
        return [str(path)] if path.is_file() else None
    found = which("uv")
    if found:
        return [found]
    fallback = Path.home() / ".local" / "bin" / ("uv.exe" if os.name == "nt" else "uv")
    return [str(fallback)] if fallback.is_file() else None


def find_pnpm(which: Callable[[str], str | None]) -> list[str] | None:
    """pnpm on PATH, else Corepack's ``corepack pnpm``."""
    for name in ("pnpm", "pnpm.cmd"):
        found = which(name)
        if found:
            return [found]
    corepack = which("corepack") or which("corepack.cmd")
    return [corepack, "pnpm"] if corepack else None


REINSTALL = "Install Polder again; the download or the unpacking may be incomplete."


def _runtime(what: str, path: Path | None, *, needed_for: str) -> Check:
    """One bundled runtime: present, missing from the bundle, or named but not there."""
    if path is None:
        return Check(WARN, f"the bundle has no {what}; {needed_for} cannot start.", REINSTALL)
    if path.exists():
        return Check(OK, f"bundled {what}: {path}")
    return Check(PROBLEM, f"the bundled {what} is missing: {path}", REINSTALL)


QUARANTINE_ATTRIBUTE = "com.apple.quarantine"
XATTR = "/usr/bin/xattr"
_XATTR_TIMEOUT_S = 5

#: Part of the error macOS gives for a library it refuses under its policy. dyld's wider "not
#: valid for use in process" also covers other signature failures, so it is not matched.
_QUARANTINE_ERROR = "library load disallowed by system policy"

#: No command of its own: only Polder.command checks that the folder holds nothing but Polder
#: before it prints one, and a command for a shared folder would remove every download's mark.
_QUARANTINE_GUIDE = (
    'follow "macOS: Gatekeeper and quarantine" in the install guide: verify the ZIP checksum, '
    "then remove the mark from the install folder only"
)


def has_quarantine_mark(path: Path) -> bool:
    """Whether ``path`` carries the quarantine mark (macOS only; any failure to read means no).

    ``xattr -p`` exits 0 when the attribute exists. The doctor only reads the mark, never removes
    it.
    """
    try:
        result = subprocess.run(
            [XATTR, "-p", QUARANTINE_ATTRIBUTE, str(path)],
            capture_output=True,
            timeout=_XATTR_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _quarantine(
    bundle: Bundle, entry: str, platform: str, marked: Callable[[Path], bool]
) -> list[Check]:
    """A bundle whose marker still carries the quarantine mark: macOS blocks its libraries.

    ``bundle.json`` is a data file Gatekeeper never approves, so the mark is gone only after the
    folder's mark was removed.
    """
    if platform != "darwin" or bundle.marker.is_symlink():
        return []
    try:
        present = marked(bundle.marker)
    except Exception:  # a check that cannot read the mark says nothing
        return []
    if not present:
        return []
    return [
        Check(
            PROBLEM,
            "The install folder still carries the quarantine mark macOS puts on downloads "
            f"(found on {bundle.marker.name}); macOS will block its Python and each native "
            'library, and "Open Anyway" does not get past that.',
            f"Stop Polder if it runs and {_QUARANTINE_GUIDE}. `{entry}` explains the mark and "
            "prints the command, when this folder holds nothing but Polder's own files.",
        )
    ]


def _bundle_tools(
    bundle: Bundle, platform: str, marked: Callable[[Path], bool] = has_quarantine_mark
) -> list[Check]:
    """A packaged installation: its own runtimes instead of uv, Node.js, pnpm, and a venv."""
    release = f" {bundle.release}" if bundle.release else ""
    return [
        Check(OK, f"Polder bundle{release} for {bundle.os} ({bundle.arch}): {bundle.marker}"),
        _runtime("Python", bundle.python, needed_for="Polder"),
        _runtime("Node.js", bundle.node, needed_for="the gateway"),
        _runtime("llama.cpp", bundle.llama_cpp_dir, needed_for="the local models"),
        *_quarantine(bundle, BUNDLE_COMMAND_POSIX, platform, marked),
    ]


def _pinned_pnpm(root: Path) -> str:
    """`pnpm@<version>` from the root package.json, read as data; plain `pnpm` if unknown."""
    try:
        data = json.loads((root / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "pnpm"
    pin = data.get("packageManager") if isinstance(data, dict) else None
    # Keep in sync with `pinned_pnpm` in tools/bootstrap_helpers.py (the doctor cannot import it).
    if isinstance(pin, str) and pin.startswith("pnpm@"):
        version = pin[len("pnpm@") :].split("+", 1)[0]
        if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?", version):
            return f"pnpm@{version}"
    return "pnpm"


def _recommended_node(root: Path) -> str:
    """`Node.js <major> LTS` from the root .node-version, read as data; generic if unknown."""
    try:
        text = (root / ".node-version").read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return "a Node.js LTS release"
    # Keep in sync with `node_lts_major` in tools/bootstrap_helpers.py (the doctor cannot import
    # it).
    match = re.fullmatch(r"v?([0-9]+)(?:\.[0-9]+){0,2}", text)
    return f"Node.js {match.group(1)} LTS" if match else "a Node.js LTS release"


def _tools(
    installation: Installation,
    which: Callable[[str], str | None],
    *,
    platform: str | None = None,
    marked: Callable[[Path], bool] = has_quarantine_mark,
) -> list[Check]:
    # Resolved here, not by loading tools/bootstrap_helpers.py: the doctor runs no code of the
    # installation it checks.
    detection = installation.bundle
    if detection.bundle is not None:
        return _bundle_tools(
            detection.bundle, sys.platform if platform is None else platform, marked
        )
    if detection.problem:
        # Not a usable bundle, and not a checkout either: uv and pnpm advice would mislead.
        return [Check(PROBLEM, detection.problem, REINSTALL)]
    checks: list[Check] = []
    uv = find_uv(installation.env, which)
    pnpm = find_pnpm(which)
    if uv:
        checks.append(Check(OK, f"uv found: {uv[0]}"))
    else:
        checks.append(
            Check(
                PROBLEM,
                "uv is not installed (or not on PATH).",
                "Install uv (https://docs.astral.sh/uv/getting-started/installation/), open a "
                "new terminal, and run setup again.",
            )
        )
    node = which("node")
    if node:
        checks.append(Check(OK, f"Node.js found: {node}"))
    else:
        checks.append(
            Check(
                PROBLEM,
                "Node.js is not installed (or not on PATH).",
                f"Install {_recommended_node(installation.root)} from https://nodejs.org, then "
                "open a new terminal.",
            )
        )
    if pnpm:
        checks.append(Check(OK, f"pnpm found: {' '.join(pnpm)}"))
    else:
        checks.append(
            Check(
                PROBLEM,
                "pnpm is not available.",
                f"Install pnpm: `npm install -g {_pinned_pnpm(installation.root)}` (Node.js 25 "
                "and newer ship no Corepack; on Node.js 22 and 24, `corepack enable` also works), "
                "then open a new terminal.",
            )
        )
    venv = installation.root / ".venv"
    if venv.is_dir():
        checks.append(Check(OK, f"Python environment found: {venv}"))
    else:
        checks.append(Check(PROBLEM, f"{venv} is missing.", f"Run setup once: `{setup_auto()}`."))
    return checks


def _profile(
    installation: Installation, detect: Callable[[], Any] | None, entry: str | None = None
) -> list[Check]:
    path = installation.state_file
    try:
        state = read_profile_state(path)
    except ProfileError as exc:
        fix = (
            f"Remove {path}, then {_in_browser(entry)}."
            if entry
            else f"Remove {path} and run `{setup_auto()}` again."
        )
        return [Check(PROBLEM, str(exc), fix)]
    if state is None:
        # Not fatal (run-all runs without a profile), but the defaults may not fit.
        fix = (
            _in_browser(entry, "Start") + "; it recommends the profile that fits this hardware."
            if entry
            else f"Run `{setup_auto()}` once; it picks the profile that fits this hardware."
        )
        return [Check(WARN, f"No profile is recorded for this computer ({path}).", fix)]
    checks = [Check(OK, f"profile {state.profile_id} (chosen {state.chosen}, {path})")]
    if detect is not None:
        report = None
        try:
            report = detect()  # once: probing the hardware is slow
            warning = check_recorded_profile(state.profile_id, report, state)
        except Exception as exc:  # detection is best effort here
            report = None
            warning = f"the hardware could not be checked ({type(exc).__name__})"
        if warning:
            fix = (
                f"Stop Polder (`{entry} stop`), remove {path}, then {_in_browser(entry)}; it "
                "recommends a profile for this hardware."
                if entry
                else f"Run `{setup_auto()}` to choose a profile for this hardware."
            )
            checks.append(Check(WARN, warning, fix))
        if report is not None:
            checks.append(_model_fit(installation, state.profile_id, report, entry))
    # After the hardware lines, so everything about the profile stays together.
    checks += _index_started(installation)
    return checks


#: The longest text of the memory check that is shown; a YAML error can run to many lines.
_FIT_TEXT_MAX_CHARS = 400


def _one_printable_line(text: str, limit: int = _FIT_TEXT_MAX_CHARS) -> str:
    """``text`` on one line, safe to print: control and format characters dropped, capped.

    Exception text and names from a profile or ``tools/models.yaml`` are data: an escape
    sequence (Unicode category Cc) or a bidirectional override (Cf) in them must not drive
    the terminal or reorder what is shown.
    """
    kept = "".join(
        ch for ch in text if ch.isspace() or unicodedata.category(ch) not in ("Cc", "Cf")
    )
    clean = " ".join(kept.split())
    return clean if len(clean) <= limit else clean[: limit - 3].rstrip() + "..."


def _model_fit(
    installation: Installation, profile_id: str, report: Any, entry: str | None
) -> Check:
    """Whether the recorded profile's models fit in this computer's memory (#230).

    The installation's root is passed on, so the profile and ``tools/models.yaml`` are those of
    the installation the doctor checks, not of the working directory. A check that cannot run
    (a profile or ``tools/models.yaml`` that is missing or invalid) is a warning, never a crash.
    """
    try:
        result = check_profile_fit(profile_id, report, root=installation.root)
    except Exception as exc:  # like check_recorded_profile above: the doctor never crashes on it
        reason = _one_printable_line(str(exc) or type(exc).__name__)
        shown = _one_printable_line(profile_id)
        return Check(WARN, f"the memory check of profile {shown} could not run: {reason}")
    if result.status != DOES_NOT_FIT:
        return Check(OK, _one_printable_line(result.message))
    if entry:
        change = (
            f"Stop Polder (`{entry} stop`), remove {installation.state_file}, then "
            f"{_in_browser(entry)}; choose a profile that fits this hardware."
        )
    else:
        change = f"Run `{setup_command('<id>')}` to choose another profile."
    return Check(
        WARN, _one_printable_line(result.message), f"{_one_printable_line(result.advice)} {change}"
    )


#: The most of ``index-state.json`` that is read; run-all writes well under 100 bytes.
INDEX_STATE_MAX_BYTES = 4096


def index_started_at(path: Path) -> datetime | None:
    """When run-all last started an index run (``index-state.json``); None when it never did.

    Only a regular file of at most :data:`INDEX_STATE_MAX_BYTES` is read, and its
    ``index_started_at`` counts only when it is an ISO 8601 time. A file that is missing, not a
    regular file, too large, unreadable, or without such a time counts as none.
    """
    try:
        if not path.is_file():
            return None
        with path.open("rb") as handle:
            raw = handle.read(INDEX_STATE_MAX_BYTES + 1)
        if len(raw) > INDEX_STATE_MAX_BYTES:
            return None
        document = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    started_at = document.get("index_started_at") if isinstance(document, dict) else None
    if not isinstance(started_at, str):
        return None
    try:
        return datetime.fromisoformat(started_at)
    except ValueError:
        return None


def _index_started(installation: Installation) -> list[Check]:
    """With a profile recorded (setup done): a warning while no index run ever started."""
    started_at = index_started_at(paths.index_state_file(installation.env, installation.root))
    if started_at is not None:
        # The parsed time, never the file's text: nothing from the file reaches the terminal.
        return [Check(OK, f"an index run started at {started_at.isoformat()}")]
    return [
        Check(
            WARN,
            "No index run has started since the setup: questions find nothing until the "
            "documents are indexed.",
            f"Run `{installation.polder_command('index')}`; start Polder first with "
            f"`{installation.polder_command('start')}` if it does not run.",
        )
    ]


def _data_dir(installation: Installation, entry: str | None = None) -> list[Check]:
    data = installation.data_dir
    if data is None:
        return [
            Check(
                OK,
                f"no data directory ({paths.ENV_DATA_DIR} is not set): Polder keeps its files "
                f"in {installation.root}",
            )
        ]
    if not data.is_dir():
        return [
            Check(
                PROBLEM,
                f"the data directory {data} does not exist.",
                f"Start Polder with `{entry}`; it creates the folder."
                if entry
                else f"Run `{setup_auto()}` with {paths.ENV_DATA_DIR} set, or create the folder.",
            )
        ]
    problems: list[str] = []
    for folder in (data, *(data / name for name in paths.TOP_LEVEL_DIRS)):
        problems.extend(paths.private_dir_problems(folder))
    if not problems:
        return [Check(OK, f"data directory {data}: only you can change it")]
    fix = (
        "Make it yours only: follow the message (see Troubleshooting in the Polder docs)."
        if sys.platform == "win32"
        else "Make it yours only: `chmod 700 <folder>` on macOS and Linux (or `chown` it back)."
    )
    return [Check(PROBLEM, problem, fix) for problem in problems]


def _supervisor(installation: Installation) -> tuple[list[Check], RunInfo | None]:
    """The run file's checks, and the run of a supervisor that runs (None otherwise)."""
    path = installation.run_file
    found = find_supervisor(path)
    checks: list[Check] = []
    running = found.state is SupervisorState.RUNNING
    if found.state is SupervisorState.NONE:
        checks.append(Check(OK, "Polder is not running."))
    elif running and found.info is not None:
        where = found.info.gateway_url or "no gateway on this machine"
        checks.append(Check(OK, f"Polder is running (pid {found.info.pid}): {where}"))
    elif found.state is SupervisorState.UNSAFE:
        checks.append(
            Check(
                PROBLEM,
                f"{found.problem}. Polder does not use it.",
                f"Look at {path}; delete it if you did not expect it. Polder never removes it "
                "for you.",
            )
        )
        return checks, None
    elif found.state is SupervisorState.STALE and found.info is not None:
        checks.append(
            Check(
                WARN,
                f"{path} is left over from a run that ended without cleaning up "
                f"(pid {found.info.pid} no longer runs).",
                "Nothing to do: `polder start` removes it. `polder stop` removes it too.",
            )
        )
    else:
        checks.append(
            Check(WARN, found.problem, f"Delete {path}; `polder start` writes a new one.")
        )
    checks.extend(
        Check(PROBLEM, problem, f"Run `chmod 600 {path}`, or stop and start Polder.")
        for problem in private_file_problems(path)
    )
    return checks, found.info if running else None


_LISTENING = re.compile(r"^(?P<address>\S+) is already listening")


def _skipped(
    name: str, skipped: str, service: Mapping[str, Any], entry: str | None = None
) -> Check:
    """One check for a service run-all does not start.

    ``skip_kind`` comes from run-all's preflight; an older run-all sends none, and the generic
    advice stays. The text is untrusted: the CLI strips control characters from all output.

    A served address gets prompts with document contents, so only a program run-all could name
    is OK. One it could not (no lookup tool, or another user's process) is a warning.

    An optional service (``optional:`` in run-all.yaml) that is not installed is OK too: Polder
    runs without it, and ``skipped`` says what would need it.

    ``entry`` is a bundle's double-click entry (:func:`bundle_entry`), None in a checkout.
    """
    kind = str(service.get("skip_kind") or "")
    if kind == "optional":
        return Check(OK, f"{name}: {skipped}.")
    if kind == "manifest":
        return _manifest_skipped(name, skipped)
    if kind == "served":
        listening = _LISTENING.match(skipped)
        address = listening["address"] if listening else ""
        what = f"{address} is" if address else f"{skipped}; it is"
        owner = service.get("owner")
        if isinstance(owner, str) and owner.strip():
            return Check(OK, f"{name}: {what} already served by {owner}; Polder uses it.")
        return Check(
            WARN,
            f"{name}: {what} already served by a program Polder cannot identify; "
            "Polder sends its requests there.",
            f"Check which program listens on {address or f'the address of {name}'} (it may "
            "belong to another user); stop it if it is not yours, then start Polder again.",
        )
    example = str(service.get("config_example") or "")
    config = str(service.get("config_path") or "")
    if kind == "config" and example and config:
        fix = (
            f"Only needed if you use it: copy `{example}` to `{config}` and edit it, "
            "then start Polder again."
        )
    elif entry:
        fix = (
            f"Only needed if you use it; start Polder with `{entry}` (it creates the filesystem "
            "agent's config) and finish the setup in the browser."
        )
    else:
        fix = (
            "Only needed if you use it; the filesystem agent's config is created by "
            f"`{setup_auto()}`."
        )
    return Check(WARN, f"{name} does not start: {skipped}.", fix)


#: run-all's states of a service that exited: it restarts it, or its restart budget is spent.
_EXITED = ("restarting", "stays down")


def _ask_status(info: RunInfo) -> Mapping[str, Any]:
    _code, body = ControlClient(info).status()
    return body


def _service_health(
    installation: Installation,
    info: RunInfo,
    status: Callable[[RunInfo], Mapping[str, Any]],
    platform: str | None = None,
) -> list[Check]:
    """What the running supervisor says of its services: each one that does not answer, and why.

    The last error line comes from run-all, redacted there; an older run-all sends none. The text
    is untrusted: the CLI strips control characters from all output. Only a bundle on macOS
    (``platform``, a ``sys.platform`` value) gets the quarantine advice for a refused library.
    The commands in the advice are those of ``platform`` too, so the advice about a macOS
    bundle names ``./Polder.command``.
    """
    try:
        body = status(info)
    except ChannelError as exc:
        return [Check(WARN, f"Polder (pid {info.pid}) did not report its services: {exc}.")]
    system = sys.platform if platform is None else platform
    windows = system == "win32"
    logs = installation.polder_command("logs", windows=windows)
    stop = installation.polder_command("stop", windows=windows)
    quarantine = system == "darwin" and installation.bundle.is_bundle
    start = installation.polder_command("start", windows=windows)
    checks: list[Check] = []
    for service in body.get("services") or []:
        if not isinstance(service, Mapping):
            continue
        name = str(service.get("name") or "?")
        state = str(service.get("state") or "?")
        exited = state in _EXITED
        if service.get("health") != "down" and not exited:
            continue
        raw = service.get("last_error")
        error = raw.strip() if isinstance(raw, str) else ""
        if quarantine and _QUARANTINE_ERROR in error.lower():
            fix = (
                "macOS refused a library because the install folder still carries the quarantine "
                'mark macOS puts on downloads; "Open Anyway" does not get past that. Stop Polder '
                f"(`{stop}`) and {_QUARANTINE_GUIDE}. `{start}` then explains the mark and prints "
                "the command, when this folder holds nothing but Polder's own files; "
                f"`{logs}` shows everything {name} printed."
            )
        else:
            fix = (
                f"Correct what the error names, then run `{stop}` and start Polder again; `{logs}` "
                f"shows everything {name} printed."
            )
        if error:
            previous = service.get("last_error_from_previous_start") is True
            label = "last error (previous start)" if previous else "last error"
            checks.append(
                Check(PROBLEM, f"{name} does not answer ({state}); its {label}: {error}", fix)
            )
        elif exited:
            checks.append(Check(PROBLEM, f"{name} does not answer ({state}).", fix))
        elif state == "stopped":
            checks.append(
                Check(
                    WARN,
                    f"{name} is not running (stopped).",
                    f"`{logs}` shows why it ended; run `{stop}` and start Polder again to start "
                    "it.",
                )
            )
        else:
            up = service.get("up_s")
            after = f" after {up:.0f} s" if isinstance(up, int | float) else ""
            checks.append(
                Check(
                    WARN,
                    f"{name} does not answer yet{after}; it may still be starting.",
                    f"Wait a little and run the doctor again; `{logs}` shows what {name} prints.",
                )
            )
    return checks


def _services(
    result: Preflight,
    running: bool,
    stop_cmd: str = f"{CHECKOUT_COMMAND} stop",
    entry: str | None = None,
) -> list[Check]:
    if result.report is None:
        return [
            Check(PROBLEM, f"run-all cannot check the services: {line}", "")
            for line in result.errors
        ]
    checks: list[Check] = []
    for service in result.services:
        name = service.get("name", "?")
        skipped = str(service.get("skipped") or "")
        if skipped:
            checks.append(_skipped(name, skipped, service, entry))
            continue
        prereq_fix = (
            _in_browser(entry, "Start") + "; if Polder is set up already, install Polder again."
            if entry
            else f"Run setup again to install what is missing: `{setup_auto()}`."
        )
        checks.extend(
            Check(PROBLEM, f"{name}: {hint}", prereq_fix) for hint in service.get("prereqs") or []
        )
        if service.get("busy") and not running:
            owner = service.get("owner")
            by = f" by {owner}" if owner else " by another program"
            checks.append(
                Check(
                    PROBLEM,
                    f"port {service.get('port')} ({name}) is already taken{by}.",
                    f"Stop that program. If it is an earlier Polder, run `{stop_cmd}`; "
                    "if that says Polder is not running, end the process "
                    "(Activity Monitor, Task Manager, or `kill <pid>`).",
                )
            )
    if not any(c.level == PROBLEM for c in checks):
        what = "prerequisites present" if running else "prerequisites present, ports free"
        checks.insert(0, Check(OK, f"{len(result.services)} service(s) checked: {what}"))
    return checks


def run_checks(
    installation: Installation,
    run_all_args: Sequence[str],
    *,
    run: Runner = subprocess.run,
    which: Callable[[str], str | None] = shutil.which,
    detect: Callable[[], Any] | None = None,
    status: Callable[[RunInfo], Mapping[str, Any]] | None = None,
    platform: str | None = None,
    marked: Callable[[Path], bool] = has_quarantine_mark,
) -> list[Check]:
    """Every check, in the order they are shown.

    ``status`` asks a running supervisor for its GET /status; ``platform`` (a ``sys.platform``
    value) and ``marked`` (reads the quarantine mark of a path) are replaced by tests.
    """
    checks = [Check(OK, f"Polder installation: {installation.root}")]
    checks += _tools(installation, which, platform=platform, marked=marked)
    entry = bundle_entry(installation)
    checks += _profile(installation, detect, entry)
    checks += _data_dir(installation, entry)
    supervisor, info = _supervisor(installation)
    checks += supervisor
    if info is not None:
        checks += _service_health(installation, info, status or _ask_status, platform)
    result = preflight(installation, run_all_args, run)
    checks += _services(result, info is not None, installation.polder_command("stop"), entry)
    reported = {
        str(service.get("agent") or "")
        for service in result.services
        if service.get("skip_kind") == "manifest"
    }
    checks += _agent_manifests(installation, reported, result.agents_skipped)
    checks += _start_menu(installation, sys.platform if platform is None else platform)
    checks += _install_access(installation, sys.platform if platform is None else platform)
    return checks


#: The id rules of the gateway (apps/api/src/config/agent-manifests.ts), which skips a manifest
#: that breaks them. Keep in sync with RESERVED_AGENT_IDS, MANIFEST_ID_PATTERN and
#: MAX_AGENT_ID_LENGTH and MAX_MANIFEST_BYTES there, and with tools/agent_discovery.py (tests
#: pin both). A copy: the doctor imports no code of the installation it checks (it does run its
#: tools/run-all.py preflight as a subprocess).
_RESERVED_AGENT_IDS = (
    "project",
    "incognito",
    "conversation",
    "prj",
    "inc",
    "cnv",
    "gateway",
    "fusion",
    "fatal",
    "manifests",
    "constructor",
)
_AGENT_ID_PATTERN = r"[a-z][a-z0-9-]*"
_MAX_AGENT_ID_LENGTH = 40
_MAX_MANIFEST_BYTES = 64 * 1024
_BOOL_TAG = "tag:yaml.org,2002:bool"

#: Windows reparse points: the gateway (Node) skips every agent folder that is one, a link or
#: not. Copies of the constants and texts in tools/agent_discovery.py (a test pins them equal).
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003
_IO_REPARSE_TAG_SYMLINK = 0xA000000C
_IO_REPARSE_TAG_ONEDRIVE = 0x80000021
_IO_REPARSE_TAG_CLOUD = 0x9000001A
_IO_REPARSE_TAG_CLOUD_MASK = 0xFFFF0FFF
_LINKED_FOLDER_PROBLEM = "the folder is a link, not a plain directory"
_SYNCED_FOLDER_PROBLEM = (
    "the folder is managed by OneDrive or another cloud-sync program (a Windows reparse point), "
    "and Polder runs agents only from plain folders"
)
_SYNCED_FOLDER_FIX = (
    "Move the Polder folder out of the synced folder (Desktop, Documents and OneDrive are often "
    "synced), for example to a Polder folder directly in your user folder "
    "(%USERPROFILE%\\Polder), and start Polder from there"
)


def _reparse_tag(folder: Path) -> int | None:
    """The reparse tag of ``folder`` as its parent lists it (Windows); None for no reparse point.

    From the directory listing, as Node reads it: ``os.lstat`` follows a OneDrive folder. An
    OSError propagates: _folder_problem treats a folder it cannot inspect as a problem.
    """
    if os.name != "nt":
        return None
    wanted = os.path.normcase(folder.name)
    with os.scandir(folder.parent) as entries:
        for entry in entries:
            if os.path.normcase(entry.name) != wanted:
                continue
            info = entry.stat(follow_symlinks=False)
            if getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT:
                return int(getattr(info, "st_reparse_tag", 0))
            return None
    return None


def _folder_problem(agent_dir: Path) -> str:
    """Why the gateway skips the folder itself (a link or another reparse point); "" if plain.

    Fails closed, as tools/agent_discovery.py: a folder it cannot inspect is a problem.
    """
    try:
        tag = _reparse_tag(agent_dir)
    except OSError as exc:
        return f"the folder cannot be inspected ({type(exc).__name__}), so it is not run"
    if tag is not None:
        if tag in (_IO_REPARSE_TAG_SYMLINK, _IO_REPARSE_TAG_MOUNT_POINT):
            return _LINKED_FOLDER_PROBLEM
        if tag == _IO_REPARSE_TAG_ONEDRIVE or (
            (tag & _IO_REPARSE_TAG_CLOUD_MASK) == _IO_REPARSE_TAG_CLOUD
        ):
            return _SYNCED_FOLDER_PROBLEM
        return f"the folder is a Windows reparse point (tag 0x{tag:08X}), not a plain directory"
    if agent_dir.is_symlink() or os.path.isjunction(agent_dir):
        return _LINKED_FOLDER_PROBLEM
    return ""


def _manifest_skipped(name: str, skipped: str) -> Check:
    """A service run-all skips because the gateway would not query its agent (``manifest``)."""
    synced = f"{_SYNCED_FOLDER_PROBLEM}. {_SYNCED_FOLDER_FIX}"
    if synced in skipped:
        return Check(
            WARN,
            f"{name} does not start: {skipped.replace(synced, _SYNCED_FOLDER_PROBLEM)}.",
            f"{_SYNCED_FOLDER_FIX}.",
        )
    return Check(
        WARN,
        f"{name} does not start: {skipped}.",
        "Correct or restore the agent's folder and agent.yaml as the reason says (or remove the "
        "service from the run-all inventory); until then the gateway does not query this agent "
        "either.",
    )


class _ManifestLoader(yaml.SafeLoader):
    """``SafeLoader`` with the YAML 1.2 core booleans, as the gateway's js-yaml reads them.

    PyYAML turns an unquoted ``yes``, ``no``, ``on``, or ``off`` into a bool; js-yaml's core
    schema keeps them strings. Only ``true`` and ``false`` are booleans here.
    """


_ManifestLoader.yaml_implicit_resolvers = {
    first: [(tag, regexp) for tag, regexp in resolvers if tag != _BOOL_TAG]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_ManifestLoader.add_implicit_resolver(
    _BOOL_TAG, re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), list("tTfF")
)


def _manifest_problem(agent_dir: Path) -> str:
    """Why the gateway would skip ``agent_dir``'s ``agent.yaml``; empty when its id is fine."""
    problem = _folder_problem(agent_dir)
    if problem:
        return problem
    path = agent_dir / "agent.yaml"
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            return "it is not a regular file"
        if info.st_size > _MAX_MANIFEST_BYTES:
            return f"it is larger than {_MAX_MANIFEST_BYTES} bytes"
        with path.open("rb") as handle:
            data = handle.read(_MAX_MANIFEST_BYTES + 1)
        if len(data) > _MAX_MANIFEST_BYTES:
            return f"it is larger than {_MAX_MANIFEST_BYTES} bytes"
        manifest = yaml.load(data.decode("utf-8"), Loader=_ManifestLoader)
    except (OSError, ValueError, RecursionError, yaml.YAMLError) as exc:
        return f"it cannot be read ({type(exc).__name__})"
    if not isinstance(manifest, dict):
        return "it must contain a mapping at the top level"
    agent_id = manifest.get("id")
    if not isinstance(agent_id, str) or not agent_id.strip():
        return "id must be a non-empty string"
    if not re.fullmatch(_AGENT_ID_PATTERN, agent_id):
        return f"id must match {_AGENT_ID_PATTERN}"
    if len(agent_id) > _MAX_AGENT_ID_LENGTH:
        return f"id must be at most {_MAX_AGENT_ID_LENGTH} characters"
    if agent_id in _RESERVED_AGENT_IDS:
        return f'id "{agent_id}" is reserved ({", ".join(_RESERVED_AGENT_IDS)})'
    if agent_id != agent_dir.name:
        return f'id must equal the directory name "{agent_dir.name}"'
    return ""


def _agent_manifests(
    installation: Installation,
    reported: Set[str] = frozenset(),
    refused: Mapping[str, str] | None = None,
) -> list[Check]:
    """One warning per agent manifest the gateway would skip, and why (#281).

    The folder, size, YAML, and id rules are checked here. ``refused`` is run-all's preflight
    ``agents_skipped`` (folder name to reason, from tools/agent_discovery.py): it adds the
    rules only the installation's own code knows, such as a missing ``display_name`` of an
    agent that is not built in. Silent when every manifest is fine or there are none, and for
    the agents in ``reported``: a service check already named them (run-all's ``manifest``
    skip). The manifest text is data: the CLI strips control characters from all output.
    """
    refused = refused or {}
    agents_dir = installation.root / "agents"
    try:
        entries = sorted(agents_dir.iterdir(), key=lambda entry: entry.name)
    except OSError:
        return []
    checks: list[Check] = []
    for entry in entries:
        manifest = entry / "agent.yaml"
        try:
            if not entry.is_dir():
                continue
            manifest.lstat()  # no manifest: not an agent, as for the gateway
        except OSError:
            continue
        if entry.name in reported:
            continue
        problem = _manifest_problem(entry) or refused.get(entry.name, "")
        if problem == _SYNCED_FOLDER_PROBLEM:
            checks.append(
                Check(
                    WARN,
                    f"agents/{entry.name} is skipped: {problem}; the gateway does not query this "
                    "agent.",
                    f"{_SYNCED_FOLDER_FIX}.",
                )
            )
        elif problem:
            checks.append(
                Check(
                    WARN,
                    f"agents/{entry.name}/agent.yaml is skipped: {problem}.",
                    f"Correct {manifest} (or remove the folder {entry}); until then the gateway "
                    "does not query this agent.",
                )
            )
    return checks


def _start_menu(installation: Installation, platform: str) -> list[Check]:
    """A Windows bundle's Start menu shortcut that starts another folder (#234).

    No shortcut is no finding: it is optional. A shortcut that points at another folder means the
    bundle was moved or replaced, so Windows search would start the old one, or nothing.
    """
    if platform != "win32" or not installation.bundle.is_bundle:
        return []
    path = shortcut.shortcut_path(installation.env)
    if path is None or not path.is_file():
        return []
    fix = f"run `{installation.polder_command('shortcut', windows=True)}` in {installation.root}"
    target = shortcut.read_started(path)  # text only: a network form is never looked at
    if target is None:
        return [Check(WARN, f"the Start menu shortcut could not be read: {path}", fix)]
    if not shortcut.points_here(target, installation):
        text = f"the Start menu shortcut starts Polder from another folder: {target}"
        return [Check(WARN, text, fix)]
    return [Check(OK, f"Start menu shortcut: {path}")]


#: Where the install check looks below the installation root, besides each ``agents/<id>/`` and
#: its ``agent.yaml``: the gateway trusts the agent manifests like code (ADR 0025), and ``tools/``
#: holds run-all, which starts every service.
_ACCESS_FOLDERS = (".", "agents", "tools")
#: At most this many ``agents/<id>/`` folders (each with its manifest) and this many folders above
#: the installation root are read, so the check stays a few dozen reads.
_ACCESS_MAX_AGENTS = 32
_ACCESS_MAX_PARENTS = 16
#: At most this many paths are named per finding; the rest are counted.
_ACCESS_MAX_NAMED = 5
#: What the install check reads: a folder in the installation, an agent manifest, or a folder
#: above the installation root (where only renaming or replacing what is in it matters).
_FOLDER, _FILE, _PARENT = "folder", "file", "parent"
#: The Linux extended attributes that hold a POSIX access list (of the object, and the default
#: one that folders pass on to what is made in them).
_POSIX_ACL_ACCESS = "system.posix_acl_access"
_POSIX_ACL_DEFAULT = "system.posix_acl_default"
#: macOS ``acl_type_t`` of the access lists macOS uses (sys/acl.h).
_MACOS_ACL_TYPE_EXTENDED = 0x00000100
_HAS_ACL = "it has an access list (check who may write in it)"


@dataclass(frozen=True)
class _AccessTarget:
    """One path the install check reads; ``name`` is how the report names it."""

    path: PurePath
    kind: str  # _FOLDER, _FILE or _PARENT
    name: str


def _access_targets(root: Path, parents: Sequence[PurePath]) -> tuple[list[_AccessTarget], int]:
    """The paths to read below and above ``root``, and how many agent folders were left out."""
    targets: list[_AccessTarget] = []
    for relative in _ACCESS_FOLDERS:
        folder = root / relative
        if relative != "." and not folder.is_dir():
            continue
        name = "the installation folder" if relative == "." else f"{relative}/"
        targets.append(_AccessTarget(folder, _FOLDER, name))
    try:
        agents = sorted(
            (entry for entry in (root / "agents").iterdir() if entry.is_dir()),
            key=lambda entry: entry.name,
        )
    except OSError:
        agents = []
    for entry in agents[:_ACCESS_MAX_AGENTS]:
        targets.append(_AccessTarget(entry, _FOLDER, f"agents/{entry.name}/"))
        manifest = entry / "agent.yaml"
        try:
            manifest.lstat()
        except OSError:
            continue
        targets.append(_AccessTarget(manifest, _FILE, f"agents/{entry.name}/agent.yaml"))
    for parent in parents[:_ACCESS_MAX_PARENTS]:
        targets.append(_AccessTarget(parent, _PARENT, f"{parent} (above the installation folder)"))
    return targets, max(0, len(agents) - _ACCESS_MAX_AGENTS)


def _windows_writers(path: PureWindowsPath, kind: str) -> list[str] | None:
    """The accounts besides this user, SYSTEM, Administrators and TrustedInstaller that may write
    in ``path`` (``kind`` _FOLDER or _FILE), or rename what is in it (_PARENT).

    None when the answer cannot be read (not Windows, not a folder or a file as expected, no
    access, a path that is not absolute, a drive root but as a folder above): the doctor then says
    that it could not check rather than guess.
    """
    if not path.is_absolute() or (kind != _PARENT and not path.name):
        return None
    above = kind == _PARENT
    try:
        answer = winacl.folder_write_access(
            path,
            winacl.WindowsApi(),
            winacl.Steps(),
            file=kind == _FILE,
            rights=winacl.PARENT_WRITE_RIGHTS if above else winacl.FOLDER_WRITE_RIGHTS,
            inherit_only=not above,
        )
    except (OSError, winacl.StepFailed):
        return None
    writers = answer.get("writers")
    return [str(writer) for writer in writers] if isinstance(writers, list) else None


def _group_is_private(gid: int, uid: int) -> bool:
    """Whether ``gid`` is this user's own group: Linux's per-user default, where a group-writable
    folder is still the user's alone.

    Own: the group has the user's name, no other member, and no other account has it as its
    primary group. Anything that cannot be read (no such group or user, the account database
    cannot be listed) means not private (fail closed).
    """
    if sys.platform == "win32":
        return False
    import grp
    import pwd

    try:
        group = grp.getgrgid(gid)
        user = pwd.getpwuid(uid)
        if group.gr_name != user.pw_name or not set(group.gr_mem) <= {user.pw_name}:
            return False
        return not any(entry.pw_gid == gid and entry.pw_uid != uid for entry in pwd.getpwall())
    except (KeyError, OSError):
        return False


def _posix_exposure(
    info: os.stat_result,
    uid: int,
    private_group: Callable[[int], bool],
    *,
    parent: bool = False,
) -> str:
    """Why other accounts may change a path with this ``info``, or "" when they may not.

    Other accounts may when it is writable by group or other (a group that is only the user's own
    does not count), or owned by someone but this user and root. A folder above the installation
    (``parent``) only matters for renaming what is in it: the sticky bit prevents that, so its
    write bits then do not count.
    """
    reasons: list[str] = []
    mode = stat.S_IMODE(info.st_mode)
    what = "rename what is in it" if parent else "write in it"
    if not (parent and mode & stat.S_ISVTX):
        if mode & stat.S_IWOTH:
            reasons.append(f"everyone may {what}")
        if mode & stat.S_IWGRP and not mode & stat.S_IWOTH and not private_group(info.st_gid):
            reasons.append(f"its group may {what}")
    if info.st_uid not in (uid, 0):
        reasons.append(f"it belongs to another user (uid {info.st_uid})")
    if not reasons:
        return ""
    return f"{' and '.join(reasons)} (mode {mode:04o})"


def _macos_acl_allows(text: str) -> bool:
    """Whether the ``acl_to_text`` form of a macOS access list holds an entry that is not a deny
    entry (fail closed: an entry that cannot be read counts).

    Each entry is a line ``user|group:<uuid>:<name>:<id>:allow|deny:<rights>``; home folders
    carry ``group:everyone deny delete`` by default, which lets nobody write.
    """
    entries = [line for line in text.splitlines() if line.strip() and not line.startswith("!#")]
    return any("deny" not in line.split(":") for line in entries)


def _macos_acl(path: Path) -> str | None:
    """The macOS access list finding of ``path`` ("" when it has none that may grant), None
    when it cannot be read.

    ``acl_get_file(path, ACL_TYPE_EXTENDED)`` from libc (ctypes): NULL with ENOENT means no
    access list (the path itself was just read); ``acl_to_text`` gives the entries.
    """
    if sys.platform != "darwin":
        return None
    import ctypes
    import ctypes.util

    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        get_file = libc.acl_get_file
        to_text = libc.acl_to_text
        free = libc.acl_free
    except (OSError, AttributeError):
        return None
    get_file.restype = ctypes.c_void_p
    get_file.argtypes = [ctypes.c_char_p, ctypes.c_int]
    to_text.restype = ctypes.c_void_p
    to_text.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    free.restype = ctypes.c_int
    free.argtypes = [ctypes.c_void_p]
    acl = get_file(os.fsencode(path), _MACOS_ACL_TYPE_EXTENDED)
    if not acl:
        return "" if ctypes.get_errno() == errno.ENOENT else None
    try:
        text = to_text(acl, None)
        if not text:
            return _HAS_ACL  # an access list that cannot be read: fail closed
        try:
            entries = ctypes.string_at(text).decode("utf-8", "replace")
        finally:
            free(text)
    finally:
        free(acl)
    return _HAS_ACL if _macos_acl_allows(entries) else ""


def _posix_acl(path: Path, kind: str) -> str | None:
    """The access list finding of ``path``: "" when it has none, None when that cannot be read.

    Linux: a POSIX access list shows as the extended attribute ``system.posix_acl_access`` (and a
    folder's default list as ``system.posix_acl_default``, which reaches what is made in it; a
    folder above only counts with the first); a file system without extended attributes has
    none. macOS: :func:`_macos_acl`. Any entry may grant write access, so either is a finding
    (fail closed) but for macOS lists of deny entries only.
    """
    if sys.platform == "darwin":
        return _macos_acl(path)
    if sys.platform != "linux":
        return ""
    try:
        names = set(os.listxattr(path))
    except OSError as exc:
        return "" if exc.errno in (errno.ENOTSUP, errno.EOPNOTSUPP) else None
    wanted = {_POSIX_ACL_ACCESS} | ({_POSIX_ACL_DEFAULT} if kind == _FOLDER else set())
    return _HAS_ACL if names & wanted else ""


def _posix_uid() -> int:
    if sys.platform == "win32":
        return -1
    return os.geteuid()


def _named(names: Sequence[str]) -> str:
    """``names`` joined for a sentence, at most :data:`_ACCESS_MAX_NAMED` of them by name."""
    shown = list(names[:_ACCESS_MAX_NAMED])
    rest = len(names) - len(shown)
    if rest:
        return f"{', '.join(shown)} and {rest} more"
    return shown[0] if len(shown) == 1 else f"{', '.join(shown[:-1])} and {shown[-1]}"


def _install_access(
    installation: Installation,
    platform: str,
    *,
    writers: Callable[[PureWindowsPath, str], list[str] | None] = _windows_writers,
    stat_of: Callable[[Path], os.stat_result] = os.stat,
    uid: Callable[[], int] = _posix_uid,
    acl_of: Callable[[Path, str], str | None] = _posix_acl,
) -> list[Check]:
    """A warning when other local accounts may change what Polder runs from its install folder.

    The gateway trusts ``agents/*/agent.yaml`` like code (ADR 0025), so whoever may write there
    can make Polder run what they chose. Read: the installation root, ``agents/``, ``tools/``,
    each ``agents/<id>/`` and its ``agent.yaml``, and the folders above the root (whoever may
    rename what is in one can put another installation in its place). One warning names every
    affected path. Windows: the access list (``polder_sdk.winacl``) grants write rights to an
    account besides this user, SYSTEM, Administrators and TrustedInstaller, or rights to rename
    what is in a folder above; a folder made directly under a drive root usually does
    (Authenticated Users may modify). An entry for an app sandbox lets in no other account and
    gets a warning of its own. macOS and Linux (a packaged installation only): the mode
    bits, the owner and the sticky bit of a folder above, and any access list (fail closed). A
    path that cannot be read gives an ok line that says so; a failure of the check itself never
    stops the doctor. ``writers``, ``stat_of``, ``uid`` and ``acl_of`` are replaced by tests.
    """
    try:
        return _install_access_checks(
            installation, platform, writers=writers, stat_of=stat_of, uid=uid, acl_of=acl_of
        )
    except Exception as exc:  # the doctor reports what it can; this check never aborts it
        return [Check(OK, f"could not check the access of the installation folder ({exc!r})")]


def _install_access_checks(
    installation: Installation,
    platform: str,
    *,
    writers: Callable[[PureWindowsPath, str], list[str] | None],
    stat_of: Callable[[Path], os.stat_result],
    uid: Callable[[], int],
    acl_of: Callable[[Path, str], str | None],
) -> list[Check]:
    """:func:`_install_access` without its guard."""
    root = installation.root
    problem_of: Callable[[_AccessTarget], str | None]
    app_findings: dict[tuple[str, bool], list[str]] = {}
    if platform == "win32":
        targets, left_out = _access_targets(root, list(PureWindowsPath(str(root)).parents))

        def problem_of(target: _AccessTarget) -> str | None:
            # A folder above is a Windows path already (the parents of the converted root).
            path = (
                cast(PureWindowsPath, target.path)
                if target.kind == _PARENT
                else PureWindowsPath(str(target.path))
            )
            who = writers(path, target.kind)
            if who is None:
                return None
            above = target.kind == _PARENT
            apps = ", ".join(sid for sid in who if winacl.is_app_sid(sid))
            if apps:
                app_findings.setdefault((apps, above), []).append(target.name)
            names = ", ".join(winacl.account_name(sid) for sid in who if not winacl.is_app_sid(sid))
            if names and above:
                return f"{names} may rename what is in it"
            return names

    elif platform in ("darwin", "linux") and installation.bundle.is_bundle:
        targets, left_out = _access_targets(root, list(root.absolute().parents))
        user = uid()
        private: dict[int, bool] = {}

        def private_group(gid: int) -> bool:
            if gid not in private:
                private[gid] = _group_is_private(gid, user)
            return private[gid]

        def problem_of(target: _AccessTarget) -> str | None:
            path = Path(target.path)
            try:
                info = stat_of(path)
            except OSError:
                return None
            exposure = _posix_exposure(info, user, private_group, parent=target.kind == _PARENT)
            acl = acl_of(path, target.kind)
            if acl is None and not exposure:
                return None  # the mode bits are fine, the access list unknown
            return "; ".join(reason for reason in (exposure, acl) if reason)

    else:
        return []
    findings: dict[tuple[str, bool], list[str]] = {}
    unchecked: list[str] = []
    for target in targets:
        problem = problem_of(target)
        if problem is None:
            unchecked.append(target.name)
        elif problem:
            findings.setdefault((problem, target.kind == _PARENT), []).append(target.name)
    checks: list[Check] = []
    if findings:
        parts = [f"{_named(names)}: {problem}" for (problem, _above), names in findings.items()]
        text = f"other accounts on this computer may change {'; '.join(parts)}."
        above = any(is_parent for _problem, is_parent in findings)
        if platform == "win32":
            fix = (
                "move the installation to a folder of your own, such as "
                "%LOCALAPPDATA%\\Programs\\Polder\\polder-<release> (extract the ZIP there), or "
                f"remove the write permission of those accounts on {root}"
                + (" and the folders above it named here" if above else "")
                + " (folder Properties, Security, Advanced). Polder trusts the agent manifests "
                "in this folder like code."
            )
        else:
            fix = (
                "move the installation to a folder of your own, such as ~/Polder, or run "
                f"`chmod -R go-w {shlex.quote(str(root))}`, keep the folder yours and remove "
                "access lists that let others write"
                + (
                    ", and make sure no one else may rename what is in the folders above it"
                    if above
                    else ""
                )
                + ". Polder trusts the agent manifests in this folder like code."
            )
        checks.append(Check(WARN, text, fix))
    if app_findings:
        parts = [
            f"{_named(names)}: {apps}" + (" may rename what is in it" if above else "")
            for (apps, above), names in app_findings.items()
        ]
        checks.append(
            Check(
                WARN,
                f"apps in a Windows sandbox may change {'; '.join(parts)}. No other account gets "
                "access through this.",
                # No advice to move the installation: %LOCALAPPDATA% inherits the same entry.
                "an app on this computer added this permission, often to your whole user folder. "
                "If you do not know the app, remove the entry (folder Properties, Security, "
                "Advanced). Polder trusts the agent manifests in this folder like code.",
            )
        )
    if unchecked:
        checks.append(Check(OK, f"could not check the access of {_named(unchecked)}"))
    if left_out:
        checks.append(Check(OK, f"the access of {left_out} more agent folder(s) was not checked"))
    return checks


def render(checks: Sequence[Check]) -> tuple[list[str], int]:
    """The report lines and the exit code (1 when a problem was found)."""
    labels = {OK: "[ok]     ", WARN: "[warning]", PROBLEM: "[problem]"}
    lines: list[str] = []
    for check in checks:
        lines.append(f"  {labels[check.level]} {check.text}")
        if check.fix and check.level != OK:
            lines.append(f"            Fix: {check.fix}")
    problems = sum(1 for c in checks if c.level == PROBLEM)
    warnings = sum(1 for c in checks if c.level == WARN)
    if problems:
        lines.append(f"{problems} problem(s), {warnings} warning(s). Fix the problems first.")
    elif warnings:
        lines.append(f"No problems; {warnings} warning(s).")
    else:
        lines.append("No problems found.")
    return lines, 1 if problems else 0
