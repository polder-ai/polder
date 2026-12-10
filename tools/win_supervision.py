"""Windows process supervision helpers for run-all (stdlib only).

Two things the plain subprocess module cannot give run-all on Windows:

* **A kill-on-close job object.** run-all puts itself into a job object with
  ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` before it starts any service. Every
  process it (or a pnpm/cmd wrapper below it) spawns inherits the job. When
  run-all dies, however it dies (including a hard ``TerminateProcess``), the
  last handle to the job closes and Windows terminates every remaining member.
  Without this, a dead run-all leaves orphans behind that keep holding their
  ports: the reverse proxy, Ollama and the llama.cpp servers survive, the
  public URL answers 502, and the next start cannot bind the ports.

* **A console-event logger.** A console control event (CTRL_BREAK, CTRL_CLOSE,
  LOGOFF, SHUTDOWN) can end a console process without any Python-level trace.
  The logger records which event arrived and then lets the normal handling
  continue, so a silent stop leaves at least one line in the daily log.

* **A console Ctrl+C on request.** In a console, the control channel's stop has the same
  effect as pressing Ctrl+C once: ``send_console_ctrl_c`` raises the event for every process
  on run-all's console, as ``deploy/windows/stop-run-all.ps1`` does from outside.

On other platforms every function is a no-op that reports why.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Callable

IS_WINDOWS = os.name == "nt"

# Win32 constants (winnt.h / wincon.h).
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
PROCESS_SET_QUOTA = 0x0100
PROCESS_TERMINATE = 0x0001
CTRL_C_EVENT = 0

CONSOLE_EVENTS = {
    0: "CTRL_C",
    1: "CTRL_BREAK",
    2: "CTRL_CLOSE",
    5: "LOGOFF",
    6: "SHUTDOWN",
}

# Kept for the lifetime of the process: closing the job handle would kill
# every service, and a garbage-collected ctypes callback would crash the
# process the moment Windows calls it.
_job_handle: int | None = None
_console_handler: object | None = None


def console_event_name(event: int) -> str:
    """Readable name of a console control event, e.g. 1 -> "CTRL_BREAK"."""
    return CONSOLE_EVENTS.get(event, f"event {event}")


if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class _BasicLimitInformation(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _ExtendedLimitInformation(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimitInformation),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined,unused-ignore]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    _kernel32.QueryInformationJobObject.restype = wintypes.BOOL
    _kernel32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.LPVOID,
    ]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _HandlerRoutine = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)  # type: ignore[attr-defined,unused-ignore]
    _kernel32.SetConsoleCtrlHandler.restype = wintypes.BOOL
    _kernel32.SetConsoleCtrlHandler.argtypes = [_HandlerRoutine, wintypes.BOOL]
    _kernel32.GenerateConsoleCtrlEvent.restype = wintypes.BOOL
    _kernel32.GenerateConsoleCtrlEvent.argtypes = [wintypes.DWORD, wintypes.DWORD]

    def _last_error() -> str:
        code = ctypes.get_last_error()  # type: ignore[attr-defined,unused-ignore]
        return f"win32 error {code}: {ctypes.FormatError(code).strip()}"  # type: ignore[attr-defined,unused-ignore]


def create_kill_on_close_job() -> tuple[int | None, str]:
    """Create a job object whose members die when its last handle closes.

    Returns ``(handle, "")`` or ``(None, reason)``. Does not assign anything.
    """
    if not IS_WINDOWS:
        return None, "Windows only"
    handle = _kernel32.CreateJobObjectW(None, None)
    if not handle:
        return None, f"CreateJobObject failed ({_last_error()})"
    info = _ExtendedLimitInformation()
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    ok = _kernel32.SetInformationJobObject(
        handle,
        JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
        ctypes.byref(info),
        ctypes.sizeof(info),
    )
    if not ok:
        reason = f"SetInformationJobObject failed ({_last_error()})"
        _kernel32.CloseHandle(handle)
        return None, reason
    return handle, ""


def job_limit_flags(handle: int) -> int:
    """The LimitFlags of a job (used by the tests to verify the setup)."""
    info = _ExtendedLimitInformation()
    ok = _kernel32.QueryInformationJobObject(
        handle,
        JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
        ctypes.byref(info),
        ctypes.sizeof(info),
        None,
    )
    if not ok:
        raise OSError(_last_error())
    return int(info.BasicLimitInformation.LimitFlags)


def assign_pid_to_job(handle: int, pid: int) -> tuple[bool, str]:
    """Put an existing process into the job (used by the tests)."""
    proc = _kernel32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, pid)
    if not proc:
        return False, f"OpenProcess({pid}) failed ({_last_error()})"
    try:
        if not _kernel32.AssignProcessToJobObject(handle, proc):
            return False, f"AssignProcessToJobObject failed ({_last_error()})"
        return True, ""
    finally:
        _kernel32.CloseHandle(proc)


def close_handle(handle: int) -> None:
    """Close a job handle; with kill-on-close this ends all its members."""
    if IS_WINDOWS and handle:
        _kernel32.CloseHandle(handle)


def enable_kill_on_close_job() -> tuple[bool, str]:
    """Put the current process (and so all later children) into a kill-on-close job.

    Call it before any service starts: only processes created afterwards
    inherit the job. Idempotent. Returns ``(True, "")`` or ``(False, reason)``;
    a failure is never fatal, run-all simply carries on without it.
    """
    global _job_handle
    if _job_handle is not None:
        return True, ""
    handle, reason = create_kill_on_close_job()
    if handle is None:
        return False, reason
    if not _kernel32.AssignProcessToJobObject(handle, _kernel32.GetCurrentProcess()):
        reason = f"AssignProcessToJobObject failed ({_last_error()})"
        _kernel32.CloseHandle(handle)
        return False, reason
    _job_handle = handle  # deliberately never closed: the OS closes it at exit
    return True, ""


def install_console_event_logger(log: Callable[[str], None]) -> tuple[bool, str]:
    """Report every console control event, then let the normal handling continue.

    ``log`` receives the event name (see ``console_event_name``). The handler
    returns FALSE, so Python's own Ctrl+C handling (SIGINT) and the default
    termination for the other events run exactly as before.
    """
    global _console_handler
    if not IS_WINDOWS:
        return False, "Windows only"
    if _console_handler is not None:
        return True, ""

    def _handler(event: int) -> bool:
        # Never let logging block the event.
        with contextlib.suppress(Exception):
            log(console_event_name(event))
        return False

    routine = _HandlerRoutine(_handler)
    if not _kernel32.SetConsoleCtrlHandler(routine, True):
        return False, f"SetConsoleCtrlHandler failed ({_last_error()})"
    _console_handler = routine
    return True, ""


def send_console_ctrl_c() -> tuple[bool, str]:
    """Raise Ctrl+C for every process attached to this console, run-all included.

    The same event a key press raises: the services run their clean shutdown and run-all's own
    Ctrl+C handling takes over. Fails without a console (for example under the Task Scheduler);
    returns ``(True, "")`` or ``(False, reason)``.
    """
    if not IS_WINDOWS:
        return False, "Windows only"
    if not _kernel32.GenerateConsoleCtrlEvent(CTRL_C_EVENT, 0):
        return False, f"GenerateConsoleCtrlEvent failed ({_last_error()})"
    return True, ""
