"""The supervisor's run file: how a client finds a running Polder supervisor (ADR 0015).

When ``tools/run-all.py`` opens its control channel, it writes ``run.json`` next to
``state.json``: ``<data>/run.json`` with ``POLDER_DATA_DIR`` set, else ``<checkout>/data/run.json``.
The file names the supervisor's process id, the loopback port of the control channel, and the
random token every request must carry, so only the current user may read it (mode 0600 on POSIX;
on Windows the folder's per-user ACL applies). The supervisor removes it when it exits. A file
whose supervisor no longer runs is *stale*: :func:`pid_alive` tells the two apart, and a client
removes a stale file before it starts a new supervisor.

Standard library only (plus :mod:`polder_sdk.paths` and :mod:`polder_sdk.profile` for the
location): the supervisor and the ``polder`` command both read and write it through here.
"""

from __future__ import annotations

import json
import os
import socket
import stat
import sys
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from polder_sdk import paths
from polder_sdk.profile import state_file

RUN_FILE_NAME = "run.json"
RUN_FILE_VERSION = 1
#: ``Authorization: Bearer <token>`` on every control-channel request.
AUTH_SCHEME = "Bearer"
PRIVATE_FILE_MODE = 0o600


class RunFileError(ValueError):
    """``run.json`` exists but cannot be used (not JSON, wrong shape, unknown version)."""


@dataclass(frozen=True)
class RunInfo:
    """What ``run.json`` holds about one running supervisor."""

    pid: int
    port: int
    token: str = field(repr=False)
    started_at: str = ""
    profile: str = ""
    gateway_url: str = ""
    detached: bool = False
    grace_s: float = 20.0
    log_dir: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"version": RUN_FILE_VERSION, **asdict(self)}

    @classmethod
    def from_dict(cls, raw: object, source: Path) -> RunInfo:
        if not isinstance(raw, dict) or raw.get("version") != RUN_FILE_VERSION:
            raise RunFileError(f"{source}: not a version {RUN_FILE_VERSION} run file")
        pid, port, token = raw.get("pid"), raw.get("port"), raw.get("token")
        if (
            not isinstance(pid, int)
            or isinstance(pid, bool)
            or pid <= 0
            or not isinstance(port, int)
            or isinstance(port, bool)
            or not 0 < port < 65536
            or not isinstance(token, str)
            or not token
        ):
            raise RunFileError(f"{source}: `pid`, `port` and `token` are missing or invalid")
        grace = raw.get("grace_s", 20.0)
        return cls(
            pid=pid,
            port=port,
            token=token,
            started_at=str(raw.get("started_at") or ""),
            profile=str(raw.get("profile") or ""),
            gateway_url=str(raw.get("gateway_url") or ""),
            detached=bool(raw.get("detached", False)),
            grace_s=float(grace) if isinstance(grace, int | float) else 20.0,
            log_dir=str(raw.get("log_dir") or ""),
        )


def run_file(env: Mapping[str, str] | None = None, root: Path | None = None) -> Path:
    """``run.json`` next to ``state.json`` (see :func:`polder_sdk.profile.state_file`).

    Raises:
        paths.DataDirError: ``POLDER_DATA_DIR`` is set to a relative path.
    """
    return state_file(env, root).parent / RUN_FILE_NAME


def write_run_file(path: Path, info: RunInfo) -> Path:
    """Write ``run.json`` owner-only and atomically (a temporary file, then a rename).

    The folder is created owner-only when it does not exist. The temporary file is created with
    mode 0600 from the start, so the token is never readable by others, not even briefly.
    """
    paths.ensure_private_dir(path.parent)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    fd = os.open(temporary, flags, PRIVATE_FILE_MODE)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(info.to_dict(), out, indent=2)
            out.write("\n")
        if sys.platform != "win32":
            os.chmod(temporary, PRIVATE_FILE_MODE)  # an existing temporary kept its old mode
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return path


def read_run_file(path: Path) -> RunInfo | None:
    """The run file's contents, or None when there is none.

    Raises:
        RunFileError: the file exists but is not a valid run file.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RunFileError(f"{path} cannot be read ({exc})") from exc
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise RunFileError(f"{path} is not JSON ({exc})") from exc
    return RunInfo.from_dict(raw, path)


def remove_run_file(path: Path, pid: int | None = None) -> bool:
    """Remove ``run.json``; with ``pid``, only when it still names that supervisor.

    A supervisor passes its own pid, so it never removes the file of a newer one. Returns True
    when a file was removed.
    """
    if pid is not None:
        try:
            current = read_run_file(path)
        except RunFileError:
            current = None
        if current is None or current.pid != pid:
            return False
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def private_file_problems(path: Path) -> list[str]:
    """Why others could read ``path`` (POSIX only; an empty list on Windows or when absent)."""
    if sys.platform == "win32":
        return []
    try:
        mode = stat.S_IMODE(path.lstat().st_mode)
    except OSError:
        return []
    if mode & 0o077:
        return [f"{path} is readable or writable by other users (mode {mode:o}); expected 600"]
    return []


# ---------------------------------------------------------------------------
# Is a process still running?
# ---------------------------------------------------------------------------

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _STILL_ACTIVE = 259
    _ERROR_ACCESS_DENIED = 5

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    def _windows_pid_alive(pid: int) -> bool:
        handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            # Access denied means the process exists but belongs to someone else.
            return ctypes.get_last_error() == _ERROR_ACCESS_DENIED
        try:
            code = wintypes.DWORD()
            if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == _STILL_ACTIVE
        finally:
            _kernel32.CloseHandle(handle)


def supervisor_reachable(info: RunInfo, timeout_s: float = 0.5) -> bool:
    """True when the run file's supervisor still runs and its control port accepts a connection.

    A run file whose process is gone, or whose pid now belongs to an unrelated process that
    does not listen on the port, is stale.
    """
    if not pid_alive(info.pid):
        return False
    try:
        with socket.create_connection(("127.0.0.1", info.port), timeout=timeout_s):
            return True
    except OSError:
        return False


def pid_alive(pid: int) -> bool:
    """True while a process with this id exists (on POSIX also when it belongs to another user)."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        return _windows_pid_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
