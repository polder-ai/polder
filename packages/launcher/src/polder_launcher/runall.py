"""Run ``tools/run-all.py`` for the launcher: the preflight check and the detached start.

The launcher never starts a service itself (ADR 0015): it starts one supervisor and talks to it
through the control channel.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any
from urllib.parse import urlsplit

from polder_launcher.layout import CONSOLE_LOG_NAME, Installation
from polder_sdk import paths
from polder_sdk.profile import AUTO_PROFILE, ProfileError, read_profile_state
from polder_sdk.runfile import PRIVATE_FILE_MODE, loopback_url, restrict_to_owner

#: Optional hook of the local-administrator work (ADR 0011): when the installation has this
#: tool, `polder start` opens the one-time link it prints instead of the plain address.
ADMIN_URL_TOOL = Path("tools") / "admin-url.py"
ADMIN_URL_ARGS = ("--launcher",)

# Windows process creation flags (winbase.h).
CREATE_NO_WINDOW = 0x08000000
CREATE_BREAKAWAY_FROM_JOB = 0x01000000

Runner = Callable[..., subprocess.CompletedProcess[str]]


def profile_args(installation: Installation, requested: str | None) -> list[str]:
    """The `--profile` arguments for run-all.

    An explicit choice is passed on as it is. Without one, ``auto`` when setup recorded a
    profile for this computer in state.json; otherwise nothing, so run-all applies
    ``POLDER_PROFILE`` or runs without a profile.
    """
    if requested:
        return ["--profile", requested]
    try:
        recorded = read_profile_state(installation.state_file)
    except ProfileError:
        recorded = None  # run-all reports the broken file when it is asked for auto
    return ["--profile", AUTO_PROFILE] if recorded is not None else []


@dataclass
class Preflight:
    """run-all's `--preflight` answer, or why there is none."""

    report: dict[str, Any] | None
    errors: list[str] = field(default_factory=list)

    @property
    def services(self) -> list[dict[str, Any]]:
        return list((self.report or {}).get("services") or [])

    @property
    def busy(self) -> list[dict[str, Any]]:
        return [s for s in self.services if s.get("busy")]

    @property
    def gateway_url(self) -> str:
        return str((self.report or {}).get("gateway_url") or "")

    @property
    def agents_skipped(self) -> dict[str, str]:
        """Agent folder to why the gateway skips its manifest; ``{}`` from an older run-all.

        Only string keys with a non-blank string reason are kept: the report is another
        program's output.
        """
        raw = (self.report or {}).get("agents_skipped")
        if not isinstance(raw, dict):
            return {}
        return {
            name: reason
            for name, reason in raw.items()
            if isinstance(name, str) and isinstance(reason, str) and reason.strip()
        }


def preflight(
    installation: Installation, args: Sequence[str], run: Runner = subprocess.run
) -> Preflight:
    """Ask run-all what would start, with the same arguments the start would use."""
    try:
        done = run(
            [*installation.python_cmd, str(installation.run_all), "--preflight", *args],
            cwd=str(installation.root),
            env=installation.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return Preflight(None, [f"run-all could not be started: {exc}"])
    lines = [*(done.stdout or "").splitlines(), *(done.stderr or "").splitlines()]
    errors = [line for line in lines if "ERROR" in line]
    for line in reversed((done.stdout or "").splitlines()):
        if line.startswith("{"):
            try:
                report = json.loads(line)
            except ValueError:
                break
            if isinstance(report, dict) and done.returncode == 0:
                return Preflight(report, errors)
            break
    return Preflight(None, errors or [f"run-all --preflight failed (exit code {done.returncode})"])


def _open_private(path: Path, windows: bool, warn: Callable[[str], None]) -> IO[bytes]:
    """Open ``path`` for writing, truncated, readable only by this user, never via a link."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags | getattr(os, "O_BINARY", 0), PRIVATE_FILE_MODE)
    handle = os.fdopen(fd, "wb")  # owns the descriptor from here: closed on any error below
    try:
        if sys.platform != "win32":
            os.fchmod(handle.fileno(), PRIVATE_FILE_MODE)  # an earlier run's file kept its mode
        elif windows:
            problem = restrict_to_owner(path)
            if problem:
                warn(problem)
    except BaseException:
        handle.close()
        raise
    return handle


def spawn_detached(
    installation: Installation,
    args: Sequence[str],
    popen: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
    windows: bool | None = None,
    warn: Callable[[str], None] | None = None,
    *,
    launch_id: str = "",
) -> tuple[subprocess.Popen[bytes], Path]:
    """Start run-all in the background, without a console; returns it and its console log.

    POSIX: a new session, so closing the terminal does not reach it. Windows: a console
    without a window (the services need one for CTRL_BREAK), outside the caller's job object
    when that is allowed, so it outlives ``uv run``. The console log (what run-all prints before
    its daily log is open; run-all caps it) is owner-only. ``warn`` hears what could not be made
    private, and a start that may not outlive the caller.

    ``launch_id`` goes to run-all as ``--launch-id``; run-all writes it into its run file, which
    is how the caller recognizes the supervisor it started. Not by the pid of the process
    returned here: on Windows the virtual environment's ``python.exe`` runs run-all as a child.
    """
    tell = warn or (lambda _message: None)
    is_windows = os.name == "nt" if windows is None else windows
    created = not installation.log_dir.exists()
    log_dir = paths.ensure_private_dir(installation.log_dir)
    if created:
        problem = restrict_to_owner(log_dir, folder=True, windows=is_windows)
        if problem:
            tell(problem)
    console_path = log_dir / CONSOLE_LOG_NAME
    cmd = [
        *installation.python_cmd,
        str(installation.run_all),
        "--detached",
        "--log-dir",
        str(log_dir),
        *(["--launch-id", launch_id] if launch_id else []),
        *args,
    ]
    console = _open_private(console_path, is_windows, tell)
    try:
        common: dict[str, Any] = {
            "cwd": str(installation.root),
            "env": installation.env,
            "stdin": subprocess.DEVNULL,
            "stdout": console,
            "stderr": subprocess.STDOUT,
            "close_fds": True,
        }
        if not is_windows:
            return popen(cmd, start_new_session=True, **common), console_path
        try:
            proc = popen(cmd, creationflags=CREATE_NO_WINDOW | CREATE_BREAKAWAY_FROM_JOB, **common)
        except PermissionError:
            # The caller's job object does not allow breakaway: run-all may then stop when the
            # caller (uv) exits and its job closes.
            tell(
                "Polder could not be started outside this window's job; it may stop when this "
                "window closes. Keep the window open, or see Troubleshooting."
            )
            proc = popen(cmd, creationflags=CREATE_NO_WINDOW, **common)
        return proc, console_path
    finally:
        console.close()


def browser_target(
    installation: Installation, gateway_url: str, run: Runner = subprocess.run
) -> str:
    """What `polder start` opens: the one-time admin link when the hook offers one, else the URL.

    ``gateway_url`` must be a loopback http(s) address (else ``""``: nothing is opened). The hook
    (``tools/admin-url.py --launcher``) prints a URL on stdout. Only a link on the gateway's own
    address is accepted, and it is opened, never printed: it may carry a one-time token.
    Without the tool, or on any failure, the plain address is opened.
    """
    safe = loopback_url(gateway_url)
    if not safe:
        return ""
    tool = installation.root / ADMIN_URL_TOOL
    if not tool.is_file():
        return safe
    try:
        done = run(
            [*installation.python_cmd, str(tool), *ADMIN_URL_ARGS],
            cwd=str(installation.root),
            env=installation.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return safe
    if done.returncode != 0:
        return safe
    origin = urlsplit(safe)
    for line in (done.stdout or "").splitlines():
        candidate = line.strip()
        if not candidate.startswith(safe) or not candidate.isprintable():
            continue
        if any(c.isspace() for c in candidate):
            continue
        try:
            parts = urlsplit(candidate)
        except ValueError:
            continue
        if (parts.scheme, parts.netloc) == (origin.scheme, origin.netloc):
            return candidate
    return safe


def tail_lines(path: Path, count: int) -> list[str]:
    """The last ``count`` lines of a text file (an empty list when it cannot be read)."""
    if count <= 0:
        return []
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            block = 8192
            data = b""
            while size > 0 and data.count(b"\n") <= count:
                step = min(block, size)
                size -= step
                handle.seek(size)
                data = handle.read(step) + data
    except OSError:
        return []
    return data.decode("utf-8", errors="replace").splitlines()[-count:]
