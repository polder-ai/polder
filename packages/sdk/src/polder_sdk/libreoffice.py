"""An installed LibreOffice as an opt-in for legacy .doc and .xls files (issue #239, ADR 0021).

Polder never ships or downloads LibreOffice (ADR 0019). An administrator can switch on the one
that is already installed; this module finds it, checks it, and keeps the choice where the
filesystem agent reads it. Standard library plus :mod:`polder_sdk.paths` and
:mod:`polder_sdk.profile`; nothing here uses the network.

* **Detection** (:func:`candidate_paths`, :func:`detect`) looks only in the standard places of the
  operating system: ``/Applications`` and ``~/Applications`` on macOS, ``Program Files`` on
  Windows, ``PATH``, ``/usr/lib*/libreoffice`` and ``/opt/libreoffice*`` on Linux. It reads
  nothing but file metadata.
* **Validation** (:func:`check_binary`, :func:`read_version`, :func:`validate`) refuses everything
  but an absolute path to an existing, executable regular file named ``soffice``,
  ``soffice.exe`` or ``soffice.bin``, not on a network share, and (POSIX) not writable by other
  users. :func:`validate` then runs ``soffice --version`` once, in a private temporary profile, as
  an argument list (no shell), with an allowlisted environment (:func:`conversion_env`), with a
  time limit, and ends the whole process tree when it is exceeded (:func:`end_process_tree`). The
  answer must read ``LibreOffice <version>``.
  The static check alone (:func:`check_binary`) is what the agent runs before every conversion; it
  never starts the program.
* **Hardening** (:func:`write_profile_settings`, :func:`conversion_env`, :func:`run_tree`, ADR
  0021): every profile LibreOffice runs with gets a ``registrymodifications.xcu`` that turns
  macros, link updates and formula recalculation off and points every proxy at a closed port on
  this computer; the program gets an allowlisted environment (no proxy variables, no tokens); a
  conversion runs in its own process group and its whole tree is ended on a timeout. On Linux
  and macOS a process that is stopped itself can end the conversions it still runs first
  (:func:`end_live_trees`): their own process group does not get the signal it got. The group
  stays in the session of the caller, where the cleanup after a killed supervisor finds it
  (:mod:`polder_sdk.leftovers`, ADR 0016); only a run from a terminal gets a session of its own
  (:func:`spawn_options`).
* **No network** (:func:`confine`, :func:`confinement_status`, ADR 0022): LibreOffice is never
  started without an operating-system block on its network access, so a document cannot make it
  fetch a linked image, a style sheet or a host name. macOS runs it under ``sandbox-exec`` with a
  profile that denies all network access except local unix sockets (and denies the
  mDNSResponder socket and service, so no host name is looked up, and denies ``open`` and Apple
  events, which would start a program outside the sandbox); Linux runs it under
  ``bwrap --unshare-net``; Windows has no such block, so LibreOffice is not used there. Whether
  the block works is tested once per process with Python as the confined program
  (:func:`confinement_status`); without a working block nothing is started (fail closed).
* **The choice** (:class:`Choice`, :func:`read_choice`, :func:`write_choice`) is a small JSON file
  next to the filesystem agent's ``config.yaml`` (:func:`choice_file`). It is not part of
  ``config.yaml`` on purpose: setup recognizes an untouched config by its bytes (``tools/
  setup_jobs.py``), and an edit of it would make the folder step refuse. ``enabled: true`` makes
  the agent read ``.doc``/``.xls`` through LibreOffice at ``path``; ``enabled: false`` makes it use
  the built-in readers whatever ``config.yaml`` says; no file leaves ``config.yaml`` in charge
  (``parsers.libreoffice_path`` keeps working as before).

Command line, for an administrator without the browser::

    python -m polder_sdk.libreoffice detect [--json]
    python -m polder_sdk.libreoffice status [--json]
    python -m polder_sdk.libreoffice enable /absolute/path/to/soffice
    python -m polder_sdk.libreoffice disable

Messages name paths and versions only, never document content.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import glob as _glob
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Any

from polder_sdk import paths
from polder_sdk.profile import project_root
from polder_sdk.runfile import system_taskkill
from polder_sdk.sigterm import sigterm_after_spawn

#: The only file names accepted for the program (``soffice.bin`` is what some Linux installs run).
BINARY_NAMES: tuple[str, ...] = ("soffice", "soffice.exe", "soffice.bin")
#: The choice file, next to the agent's ``config.yaml``.
CHOICE_FILE_NAME = "libreoffice.json"
CHOICE_SCHEMA_VERSION = 1
#: The agent whose configuration holds the choice, and the variable that names its config file.
AGENT = "filesystem"
ENV_AGENT_CONFIG = "POLDER_FILESYSTEM_CONFIG"
#: Seconds ``soffice --version`` may take before its process tree is ended.
VERSION_TIMEOUT_S = 20.0
#: The most programs :func:`detect` reports (a machine has one or two installations).
MAX_FOUND = 8
MAX_PATH_CHARS = 1024
MAX_CHOICE_BYTES = 4096
#: What ``soffice --version`` prints, for example ``LibreOffice 24.8.2.1 480(Build:1)``.
_VERSION_LINE = re.compile(r"^LibreOffice[ \t]+(\d+(?:\.\d+){1,3})(?![\w.])", re.MULTILINE)
_OUTPUT_CAP = 4096
_KILL_WAIT_S = 5.0
#: Seconds a process group gets to end after ``SIGTERM`` before it gets ``SIGKILL`` (POSIX).
TERM_GRACE_S = 3.0
#: Seconds between two checks of whether a signalled process group has ended.
_GROUP_POLL_S = 0.05
#: Seconds one conversion may take before its process tree is ended.
CONVERT_TIMEOUT_S = 120.0
#: Flags every conversion adds: no crash-recovery dialog, no profile lock check, no start
#: document, no splash screen.
CONVERT_FLAGS: tuple[str, ...] = ("--norestore", "--nolockcheck", "--nodefault", "--nologo")
#: Environment variables the program may inherit (compared upper-case). Everything else,
#: notably ``*_PROXY`` and anything that looks like a token, is dropped.
ENV_ALLOWLIST: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "TMP",
        "TEMP",
        "TMPDIR",
        "LANG",
        "LANGUAGE",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "PATHEXT",
    }
)
ENV_ALLOWLIST_PREFIXES: tuple[str, ...] = ("LC_",)


class LibreOfficeError(ValueError):
    """A path or choice that cannot be used; the message is safe to show to an administrator.

    ``code`` names the reason for a page that says it in its own language (the setup wizard's
    ``setup.job.errors.<code>``), with the values it needs in ``params``; the message stays the
    English text. An error without a code has ``code`` None.
    """

    def __init__(self, message: str, code: str | None = None, **params: Any) -> None:
        super().__init__(message)
        self.code = code
        self.params: dict[str, Any] = params


def _is_windows(system: str) -> bool:
    return system == "Windows"


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------


def candidate_paths(
    system: str | None = None,
    env: Mapping[str, str] | None = None,
    home: str | PurePath | None = None,
    glob: Callable[[str], Sequence[str]] | None = None,
) -> list[str]:
    """Where an installed LibreOffice usually keeps ``soffice``, best first; nothing is read.

    ``system`` is ``platform.system()`` (``Windows``, ``Darwin``, ``Linux``); ``env``, ``home``
    and ``glob`` stand in for the machine, so a test can describe another operating system. Only
    ``/opt/libreoffice*`` needs a directory listing (``glob``). Relative ``PATH`` entries are
    skipped, so the working directory can never supply the program.
    """
    import platform

    system = system or platform.system()
    env = os.environ if env is None else env
    find = glob or (lambda pattern: sorted(_glob.glob(pattern), reverse=True))
    out: list[str] = []

    def add(path: PurePath) -> None:
        text = str(path)
        if text not in out:
            out.append(text)

    if _is_windows(system):
        roots = [
            env.get(name, "").strip()
            for name in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)")
        ]
        for root in dict.fromkeys(r for r in roots if r) or ["C:\\Program Files"]:  # hygiene: allow
            add(PureWindowsPath(root) / "LibreOffice" / "program" / "soffice.exe")
        for entry in env.get("PATH", env.get("Path", "")).split(";"):
            directory = PureWindowsPath(entry.strip().strip('"'))
            if entry.strip() and directory.is_absolute():
                add(directory / "soffice.exe")
        return out[: MAX_FOUND * 4]

    if system == "Darwin":
        app = PurePosixPath("LibreOffice.app") / "Contents" / "MacOS" / "soffice"
        add(PurePosixPath("/Applications") / app)
        if home is not None:
            add(PurePosixPath(str(home)) / "Applications" / app)
        return out

    for entry in env.get("PATH", "").split(":"):
        unix_dir = PurePosixPath(entry)
        if entry and unix_dir.is_absolute():
            add(unix_dir / "soffice")
    for base in ("/usr/lib/libreoffice", "/usr/lib64/libreoffice"):
        add(PurePosixPath(base) / "program" / "soffice")
    for base in find("/opt/libreoffice*"):
        add(PurePosixPath(base) / "program" / "soffice")
    return out


def detect(
    system: str | None = None,
    env: Mapping[str, str] | None = None,
    home: str | PurePath | None = None,
    glob: Callable[[str], Sequence[str]] | None = None,
    check: Callable[[str], Path] | None = None,
) -> list[str]:
    """The candidates that pass :func:`check_binary`, as real paths, without duplicates.

    ``check`` replaces :func:`check_binary` (tests). Nothing is started.
    """
    if home is None:
        with contextlib.suppress(RuntimeError, OSError):
            home = Path.home()
    verify = check or check_binary
    found: list[str] = []
    for candidate in candidate_paths(system, env, home, glob):
        try:
            real = str(verify(candidate))
        except LibreOfficeError:
            continue
        if real not in found:
            found.append(real)
        if len(found) >= MAX_FOUND:
            break
    return found


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _name_ok(name: str) -> bool:
    return (name.lower() if os.name == "nt" else name) in BINARY_NAMES


def _on_network(path: Path) -> bool:
    """True for a UNC path, or (Windows) a file on a mapped network drive."""
    text = str(path).replace("/", "\\")
    if os.name == "nt" and text.startswith("\\\\") and not text.startswith("\\\\?\\"):
        return True
    if os.name == "nt" and text.startswith("\\\\?\\UNC\\"):
        return True
    if sys.platform == "win32":
        import ctypes

        anchor = path.anchor
        if anchor and ctypes.windll.kernel32.GetDriveTypeW(anchor) == 4:  # DRIVE_REMOTE
            return True
    return False


def _owner_ok(info: os.stat_result) -> bool:
    if sys.platform == "win32":
        return True
    return info.st_uid in (0, os.getuid())


def check_binary(raw: str, *, allow_bare: bool = False) -> Path:
    """The real path of the program ``raw`` names; raises :class:`LibreOfficeError` otherwise.

    ``raw`` must be an absolute path to an existing, executable regular file whose name is in
    :data:`BINARY_NAMES`, not on a network share. On macOS and Linux the file must belong to root
    or this user and not be writable by its group or by others, and its folder must not be
    writable by others: another user could swap the program otherwise. ``allow_bare`` also takes
    a bare name (``soffice``) and looks it up on ``PATH``: what ``parsers.libreoffice_path``
    always accepted. The path is resolved (links and junctions followed) before it is judged
    and before anything runs it. Nothing is started.
    """
    if not isinstance(raw, str) or not raw.strip():
        raise LibreOfficeError("no path to LibreOffice is set", "libreoffice_no_path")
    if len(raw) > MAX_PATH_CHARS or any(ord(char) < 32 for char in raw):
        raise LibreOfficeError("that is not a usable path", "libreoffice_unusable_path")
    text = raw.strip()
    if allow_bare and text == Path(text).name and os.sep not in text and "/" not in text:
        found = shutil.which(text)
        if found is None:
            raise LibreOfficeError(
                f"{text!r} was not found on the PATH", "libreoffice_not_on_path", name=text
            )
        text = found
    path = Path(text)
    if not path.is_absolute():
        raise LibreOfficeError(
            "the path to LibreOffice must be absolute", "libreoffice_not_absolute"
        )
    names = ", ".join(BINARY_NAMES)
    if not _name_ok(path.name):
        raise LibreOfficeError(
            f"the program must be named {names}, not {path.name!r}",
            "libreoffice_wrong_name",
            names=names,
            name=path.name,
        )
    if _on_network(path):
        raise LibreOfficeError("LibreOffice on a network share is not used", "libreoffice_on_share")
    try:
        real = Path(os.path.realpath(path))
        info = real.stat()
    except OSError:
        raise LibreOfficeError(
            "no LibreOffice program at that path", "libreoffice_not_found"
        ) from None
    if _on_network(real):
        raise LibreOfficeError("LibreOffice on a network share is not used", "libreoffice_on_share")
    if not _name_ok(real.name):
        raise LibreOfficeError(
            f"the program must be named {names} after its links are followed, not {real.name!r}",
            "libreoffice_wrong_name",
            names=names,
            name=real.name,
        )
    if not stat.S_ISREG(info.st_mode):
        raise LibreOfficeError("that path is not a file", "libreoffice_not_a_file")
    if not os.access(real, os.X_OK):
        raise LibreOfficeError("that file is not executable", "libreoffice_not_executable")
    if sys.platform != "win32":
        folder = real.parent.stat()
        if not (_owner_ok(info) and _owner_ok(folder)):
            raise LibreOfficeError(
                "the program or its folder belongs to another user", "libreoffice_other_owner"
            )
        if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH) or folder.st_mode & stat.S_IWOTH:
            raise LibreOfficeError(
                "the program or its folder can be changed by other users",
                "libreoffice_writable_by_others",
            )
    return real


def parse_version(output: str) -> str:
    """The version in the output of ``soffice --version``; raises when it is not LibreOffice."""
    found = _VERSION_LINE.search(output[:_OUTPUT_CAP])
    if found is None:
        raise LibreOfficeError(
            "the program did not answer like LibreOffice", "libreoffice_not_libreoffice"
        )
    return found.group(1)


def version_tuple(version: str) -> tuple[int, ...]:
    """``"24.8.2.1"`` as ``(24, 8, 2, 1)``, for comparing."""
    return tuple(int(part) for part in version.split(".") if part.isdigit())


def conversion_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment LibreOffice runs with: only the names in :data:`ENV_ALLOWLIST` and ``LC_*``.

    An allowlist rather than a copy with a few names removed: no ``HTTP_PROXY``, ``ALL_PROXY``
    or ``NO_PROXY`` (a document must not make the program reach a proxy), no tokens, and no
    ``PYTHONHOME``/``PYTHONPATH`` (inherited from the agent's virtual environment they make
    LibreOffice's own Python resolve against the wrong prefix).
    """
    source = os.environ if base is None else base
    return {
        name: value
        for name, value in source.items()
        if name.upper() in ENV_ALLOWLIST or name.upper().startswith(ENV_ALLOWLIST_PREFIXES)
    }


def _xcu_item(path: str, name: str, value: str) -> str:
    return (
        f'<item oor:path="/org.openoffice.{path}">'
        f'<prop oor:name="{name}" oor:op="fuse"><value>{value}</value></prop></item>'
    )


#: Where the profile sends every proxied request: a port on this computer that nothing serves
#: (the discard port). Defense in depth only; :func:`confine` is what blocks the network.
PROXY_SINK_HOST = "127.0.0.1"
PROXY_SINK_PORT = "9"

#: (registry path, property, value) written into every profile. Key names come from the
#: documented LibreOffice configuration schema and were NOT verified against a live LibreOffice
#: run (none is available to the tests); the manual check in ADR 0021 still has to confirm them.
#: Link modes: 0 always, 1 on request, 2 never. Recalculation modes: 0 always, 1 never, 2 prompt.
#: ``Inet/Settings`` (ADR 0022): proxy type 1 is "manual"; HTTP and HTTPS go to the closed port
#: above and no host is exempt. The names and types (``xs:int`` for the type and the ports,
#: ``xs:string`` for the rest) match the schema in LibreOffice 26.8's ``main.xcd``, and a live
#: run of 26.8.3 on macOS sent a linked image's and a style sheet's requests to this proxy.
PROFILE_SETTINGS: tuple[tuple[str, str, str], ...] = (
    ("Office.Common/Security/Scripting", "MacroSecurityLevel", "3"),  # very high
    ("Office.Common/Security/Scripting", "DisableMacrosExecution", "true"),
    ("Office.Common/Security/Scripting", "BlockUntrustedRefererLinks", "true"),
    ("Office.Writer/Content/Update", "Link", "2"),  # never update links
    ("Office.Calc/Content/Update", "Link", "2"),  # never update links
    ("Office.Calc/Formula/Load", "OOXMLRecalcMode", "1"),  # never recalculate on load
    ("Office.Calc/Formula/Load", "ODFRecalcMode", "1"),
    ("Inet/Settings", "ooInetProxyType", "1"),  # manual
    ("Inet/Settings", "ooInetHTTPProxyName", PROXY_SINK_HOST),
    ("Inet/Settings", "ooInetHTTPProxyPort", PROXY_SINK_PORT),
    ("Inet/Settings", "ooInetHTTPSProxyName", PROXY_SINK_HOST),
    ("Inet/Settings", "ooInetHTTPSProxyPort", PROXY_SINK_PORT),
    ("Inet/Settings", "ooInetNoProxy", ""),  # no host bypasses the proxy
)


def profile_settings_xml() -> str:
    """The ``registrymodifications.xcu`` text for :data:`PROFILE_SETTINGS`."""
    items = "\n".join(_xcu_item(path, name, value) for path, name, value in PROFILE_SETTINGS)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<oor:items xmlns:oor="http://openoffice.org/2001/registry"'
        ' xmlns:xs="http://www.w3.org/2001/XMLSchema"'
        ' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">\n'
        f"{items}\n</oor:items>\n"
    )


def write_profile_settings(profile: Path) -> Path:
    """Write the hardening settings into ``<profile>/user/registrymodifications.xcu``.

    Call it before LibreOffice first uses ``profile``: it turns macros off, never updates links,
    never recalculates formulas on load, whatever a document asks for, and sends every proxied
    request to a closed port on this computer. Returns the file.
    """
    folder = profile / "user"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / "registrymodifications.xcu"
    target.write_text(profile_settings_xml(), encoding="utf-8")
    return target


def _group_gone(pgid: int) -> bool:
    """True when no process of ours is left in process group ``pgid`` (POSIX)."""
    if sys.platform == "win32":  # no process groups; also lets mypy check this on Windows
        return True
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return True  # the id is someone else's now: never signal it
    return False


def end_process_tree(process: subprocess.Popen[bytes], *, grace_s: float = TERM_GRACE_S) -> None:
    """End ``process`` and everything it started.

    ``process`` must lead a process group of its own (:func:`spawn_options`): on POSIX
    ``process_group=0`` or a session of its own (``start_new_session=True``), on Windows
    ``CREATE_NEW_PROCESS_GROUP``. POSIX sends ``SIGTERM`` to the group, so a process in it can end
    what it started elsewhere (:func:`end_live_trees`), and ``SIGKILL`` to what is left after
    ``grace_s``; Windows runs ``taskkill /T /F``. Only
    ``.pid``, ``.kill()`` and, when present, ``.poll()`` are used, so an
    :class:`asyncio.subprocess.Process` works too. The group is signalled only while it still has
    a member: its id cannot belong to another process then. It is never this process's own group:
    a ``process`` whose id names that group is killed alone.
    """
    if sys.platform == "win32":
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                [system_taskkill(), "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                timeout=_KILL_WAIT_S,
                check=False,
            )
    else:
        pgid = process.pid
        if pgid == os.getpgrp():  # a signal to the group would end this process too
            with contextlib.suppress(OSError):
                process.kill()
            return
        with contextlib.suppress(OSError):
            os.killpg(pgid, signal.SIGTERM)
        poll = getattr(process, "poll", None)  # reaps the leader, so an ended group reads as gone
        deadline = time.monotonic() + max(0.0, grace_s)
        while True:
            if callable(poll):
                poll()
            if _group_gone(pgid):
                return
            if time.monotonic() >= deadline:
                break
            time.sleep(_GROUP_POLL_S)
        with contextlib.suppress(OSError):
            os.killpg(pgid, signal.SIGKILL)
    with contextlib.suppress(OSError):
        process.kill()


#: Programs :func:`run_tree` started that may still run, by process id (POSIX: the id of their
#: process group). Plain dict operations only, so a signal handler can read it at any moment.
_LIVE_TREES: dict[int, subprocess.Popen[bytes]] = {}


def end_live_trees() -> None:
    """Kill the process group of every :func:`run_tree` program of this process that still runs.

    For a ``SIGTERM`` handler on Linux and macOS: each program runs in a process group of its
    own, so the signal that stops this process does not reach it, and after this process is gone
    nothing would end it. Sends ``SIGKILL`` at once (the caller is being stopped and cannot wait)
    to every registered group, also one whose leader was already reaped: a wrapper such as
    ``bwrap`` can end while the program it started still runs in the group, and a group id is not
    given out again while a member lives. A group that is gone (``ESRCH``) or no longer ours
    (``EPERM``) is skipped. Does nothing on Windows, where ``taskkill /T`` and the parse
    processes' job object end the tree.
    """
    if sys.platform == "win32":
        return
    for pgid in tuple(_LIVE_TREES):
        with contextlib.suppress(OSError):  # ProcessLookupError, PermissionError: gone
            os.killpg(pgid, signal.SIGKILL)


def _has_terminal() -> bool:
    """True unless this process's session certainly has no controlling terminal (POSIX)."""
    if sys.platform == "win32":
        return False
    try:
        fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY | os.O_CLOEXEC)
    except OSError as exc:
        return exc.errno != errno.ENXIO  # ENXIO: no controlling terminal
    os.close(fd)
    return True


def spawn_options() -> dict[str, Any]:
    """``Popen`` arguments that make the child lead a process group of its own.

    On POSIX the group stays in this process's session, because the cleanup after a killed
    supervisor (ADR 0016) finds what is left by session. Only when this process has a controlling
    terminal does the child get a session of its own: a program that shares the terminal can put
    typed input into it (``TIOCSTI``) and so run commands outside its network block (ADR 0022).
    That costs the cleanup nothing: it only covers a run-all without a terminal (``polder start``).
    """
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    if _has_terminal():
        return {"start_new_session": True}
    return {"process_group": 0}


@dataclass(frozen=True)
class ProcessResult:
    """What a finished :func:`run_tree` produced."""

    returncode: int
    stdout: bytes
    stderr: bytes


def run_tree(
    argv: Sequence[str],
    *,
    cwd: str | Path | None,
    env: Mapping[str, str],
    timeout_s: float = CONVERT_TIMEOUT_S,
    stderr: int = subprocess.PIPE,
) -> ProcessResult:
    """Run ``argv`` (no shell) in its own process group and capture its output.

    ``stderr=subprocess.STDOUT`` puts both streams in ``stdout``.

    After ``timeout_s`` the whole process tree is ended and :class:`subprocess.TimeoutExpired`
    is raised; an :class:`OSError` means the program could not be started. A process that is
    still alive when this returns or raises is ended too.
    """
    process: subprocess.Popen[bytes] | None = None
    try:
        # Popen takes milliseconds: a SIGTERM in that time waits until end_live_trees() can find
        # the program.
        with sigterm_after_spawn():
            process = subprocess.Popen(
                list(argv),
                cwd=cwd,
                env=dict(env),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=stderr,
                **spawn_options(),
            )
            _LIVE_TREES[process.pid] = process
        try:
            out, err = process.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            end_process_tree(process)
            with contextlib.suppress(subprocess.SubprocessError, OSError):
                process.communicate(timeout=_KILL_WAIT_S)
            raise
    finally:
        if process is not None:
            if process.poll() is None:
                end_process_tree(process)
            _LIVE_TREES.pop(process.pid, None)
    return ProcessResult(process.returncode, out, err or b"")


# ---------------------------------------------------------------------------
# No network (ADR 0022)
# ---------------------------------------------------------------------------

#: What every refusal for lack of a network block starts with; the Administration page shows its
#: own translated text (``confinement`` in the ``find-libreoffice`` result).
NO_CONFINEMENT = "Polder cannot block LibreOffice's network access on this computer"
#: macOS: the sandbox tool that ships with the system.
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
#: The socket and the service macOS resolves host names through: a lookup would carry a name from
#: the document to the DNS server, so both are denied.
MDNS_SOCKET = "/private/var/run/mDNSResponder"
MDNS_SERVICE = "com.apple.dnssd.service"
#: The sandbox profile (SBPL; the last matching rule wins): everything else stays allowed, the
#: network is denied, local unix sockets (LibreOffice's own single-instance pipe) are allowed
#: again, and the name resolver is denied once more. Opening documents or apps through Launch
#: Services (``open``, ``LSOpen``) and sending Apple events are denied too: either would start a
#: program outside the sandbox, which could reach the network. The ``launchservicesd`` lookup
#: itself stays allowed: LibreOffice aborts without it.
MACOS_PROFILE = (
    "(version 1)\n"
    "(allow default)\n"
    "(deny network*)\n"
    "(allow network* (local unix-socket))\n"
    "(allow network* (remote unix-socket))\n"
    f'(deny network* (remote unix-socket (path-literal "{MDNS_SOCKET}")))\n'
    f'(deny mach-lookup (global-name "{MDNS_SERVICE}"))\n'
    "(deny lsopen)\n"
    "(deny appleevent-send)\n"
)
#: Linux: where bubblewrap may be (a distribution package; Polder never installs it).
BWRAP_PATHS: tuple[str, ...] = ("/usr/bin/bwrap", "/bin/bwrap")
#: A new, empty network namespace; the whole file system as it is, a private /dev, and an empty
#: /run (the system resolver and D-Bus sockets live there). No ``--new-session``: the program
#: stays in the process group :func:`end_process_tree` ends.
BWRAP_ARGS: tuple[str, ...] = (
    "--unshare-net",
    "--die-with-parent",
    "--bind",
    "/",
    "/",
    "--dev",
    "/dev",
    "--tmpfs",
    "/run",
)
#: Seconds the self-test of the block may take.
SELF_TEST_TIMEOUT_S = 15.0
#: The program the self-test confines. It tries the loopback port it is given; on macOS
#: (``darwin`` and the resolver socket as further arguments) it also tries the resolver socket
#: and a DNS-SD connection (no query is sent), and asks the sandbox whether the resolver service,
#: ``lsopen`` and ``appleevent-send`` are denied (``sandbox_check``: a policy question, so
#: nothing is launched or registered). It prints ``blocked`` only when every check is refused.
_PROBE = (
    "import socket, sys\n"
    "s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
    "s.settimeout(5)\n"
    "try:\n"
    "    s.connect(('127.0.0.1', int(sys.argv[1])))\n"
    "except OSError:\n"
    "    pass\n"
    "else:\n"
    "    print('open tcp')\n"
    "    sys.exit(0)\n"
    "if len(sys.argv) > 3 and sys.argv[2] == 'darwin':\n"
    "    import ctypes, os\n"
    "    u = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
    "    u.settimeout(5)\n"
    "    try:\n"
    "        u.connect(sys.argv[3])\n"
    "    except OSError:\n"
    "        pass\n"
    "    else:\n"
    "        print('open dns socket')\n"
    "        sys.exit(0)\n"
    "    try:\n"
    "        system = ctypes.CDLL('/usr/lib/libSystem.B.dylib')\n"
    "        box = ctypes.CDLL('/usr/lib/system/libsystem_sandbox.dylib')\n"
    "    except OSError:\n"
    "        print('unchecked')\n"
    "        sys.exit(0)\n"
    "    ref = ctypes.c_void_p()\n"
    "    if system.DNSServiceCreateConnection(ctypes.byref(ref)) == 0:\n"
    "        system.DNSServiceRefDeallocate(ref)\n"
    "        print('open dns-sd')\n"
    "        sys.exit(0)\n"
    "    box.sandbox_check.restype = ctypes.c_int\n"
    "    box.sandbox_check.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]\n"
    "    no_report, global_name = 0x40000000, 2\n"
    "    pid = os.getpid()\n"
    "    service = ctypes.c_char_p(b'com.apple.dnssd.service')\n"
    "    if box.sandbox_check(pid, b'mach-lookup', no_report | global_name, service) != 1:\n"
    "        print('open dns service')\n"
    "        sys.exit(0)\n"
    "    for operation in (b'lsopen', b'appleevent-send'):\n"
    "        if box.sandbox_check(pid, operation, no_report) != 1:\n"
    "            print('open ' + operation.decode())\n"
    "            sys.exit(0)\n"
    "print('blocked')\n"
)


@dataclass(frozen=True)
class Confinement:
    """Whether LibreOffice can run without network on this computer, and how.

    ``method`` is ``sandbox-exec`` (macOS), ``bwrap`` (Linux) or ``none``; ``problem`` says, in
    English, why the block is not enforced, and ``problem_code`` names that reason for a page
    in another language (:data:`CONFINEMENT_PROBLEM_CODES`). ``prefix`` is what
    :func:`confine` puts in front of the command line.
    """

    enforced: bool
    method: str
    problem: str | None = None
    prefix: tuple[str, ...] = field(default=(), repr=False)
    problem_code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """The ``confinement`` field of ``find-libreoffice``.

        ``{enforced, method, problem?, problem_code?}``.
        """
        out: dict[str, Any] = {"enforced": self.enforced, "method": self.method}
        if self.problem:
            out["problem"] = self.problem
        if self.problem and self.problem_code:
            out["problem_code"] = self.problem_code
        return out


#: Why the network block is not enforced (:attr:`Confinement.problem_code`).
CONFINEMENT_PROBLEM_CODES = (
    "sandbox_exec_missing",
    "bwrap_missing",
    "windows",
    "unsupported_system",
    "check_failed",
    "network_reachable",
    "check_did_not_run",
)


_STATUS: Confinement | None = None
_STATUS_LOCK = threading.Lock()


def _trusted_tool(candidates: Sequence[str]) -> str | None:
    """The first of ``candidates`` that is a regular, executable file only root can change."""
    for candidate in candidates:
        try:
            info = os.stat(candidate)
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode) or not os.access(candidate, os.X_OK):
            continue
        if info.st_uid != 0 or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            continue
        return candidate
    return None


def wrapper(platform: str | None = None) -> tuple[str, tuple[str, ...]]:
    """``(method, prefix)`` that runs a program without network here; raises otherwise.

    Raises :class:`LibreOfficeError` when this system has no such block (Windows, another
    system) or its tool is missing. Whether the block really works is :func:`confinement_status`.
    """
    platform = platform or sys.platform
    if platform == "darwin":
        tool = _trusted_tool((SANDBOX_EXEC,))
        if tool is None:
            raise LibreOfficeError(f"{SANDBOX_EXEC} is not available", "sandbox_exec_missing")
        return "sandbox-exec", (tool, "-p", MACOS_PROFILE)
    if platform.startswith("linux"):
        tool = _trusted_tool(BWRAP_PATHS)
        if tool is None:
            raise LibreOfficeError(
                "bubblewrap (bwrap) is not installed from the system's packages", "bwrap_missing"
            )
        return "bwrap", (tool, *BWRAP_ARGS)
    if platform == "win32":
        raise LibreOfficeError(
            "Windows offers no way to start a program without network", "windows"
        )
    raise LibreOfficeError(
        f"no way to start a program without network on {platform}",
        "unsupported_system",
        system=platform,
    )


def _method_for(platform: str) -> str:
    if platform == "darwin":
        return "sandbox-exec"
    if platform.startswith("linux"):
        return "bwrap"
    return "none"


def self_test(platform: str | None = None) -> Confinement:
    """Run Python under :func:`wrapper` and check that it reaches no loopback listener.

    The parent opens a listener on 127.0.0.1; the confined Python tries to connect to it (and, on
    macOS, to the resolver socket). The block counts as enforced only when the program ran,
    said ``blocked``, and the listener has no connection waiting. Never raises.
    """
    platform = platform or sys.platform
    try:
        method, prefix = wrapper(platform)
    except LibreOfficeError as exc:
        return Confinement(False, _method_for(platform), str(exc), problem_code=exc.code)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        argv = [*prefix, sys.executable, "-I", "-c", _PROBE, str(port)]
        if method == "sandbox-exec":
            argv += ["darwin", MDNS_SOCKET]
        with tempfile.TemporaryDirectory(
            prefix="polder-lo-net-", ignore_cleanup_errors=True
        ) as tmp:
            result = run_tree(argv, cwd=tmp, env=conversion_env(), timeout_s=SELF_TEST_TIMEOUT_S)
        listener.setblocking(False)
        try:
            connection, _ = listener.accept()
        except BlockingIOError:
            reached = False
        else:
            connection.close()
            reached = True
    except (OSError, subprocess.SubprocessError) as exc:
        return Confinement(
            False, method, f"the {method} check could not run: {exc}", problem_code="check_failed"
        )
    finally:
        listener.close()
    answer = result.stdout[:_OUTPUT_CAP].decode("utf-8", errors="replace").strip()
    if result.returncode == 0 and answer == "blocked" and not reached:
        return Confinement(True, method, None, prefix)
    if reached or answer.startswith("open"):
        what = answer.removeprefix("open").strip() or "tcp"
        return Confinement(
            False,
            method,
            f"a program started through {method} still had network ({what})",
            problem_code="network_reachable",
        )
    detail = result.stderr[:_OUTPUT_CAP].decode("utf-8", errors="replace").strip()
    first = detail.splitlines()[0][:200] if detail else "no output"
    return Confinement(
        False,
        method,
        f"{method} did not run the check (status {result.returncode}: {first})",
        problem_code="check_did_not_run",
    )


def confinement_status(*, refresh: bool = False) -> Confinement:
    """:func:`self_test`, run once per process (``refresh`` runs it again)."""
    global _STATUS
    with _STATUS_LOCK:
        if _STATUS is None or refresh:
            _STATUS = self_test()
        return _STATUS


def _problem_params(status: Confinement) -> dict[str, Any]:
    """The values of a refusal without a network block: why the block is not enforced."""
    return {"problem_code": status.problem_code} if status.problem_code else {}


def unconfined_message(status: Confinement) -> str:
    """The refusal for ``status`` (not enforced), safe to show to an administrator."""
    return f"{NO_CONFINEMENT} ({status.problem or 'unknown reason'})"


def confine(argv: Sequence[str]) -> list[str]:
    """``argv`` behind the network block; raises :class:`LibreOfficeError` without one.

    Every start of LibreOffice goes through here (the version check, every conversion). Fail
    closed: when :func:`confinement_status` is not enforced, nothing may be started.
    """
    status = confinement_status()
    if not status.enforced:
        raise LibreOfficeError(
            unconfined_message(status) + ", so LibreOffice is not started",
            "libreoffice_unconfined_not_started",
            **_problem_params(status),
        )
    return [*status.prefix, *argv]


def read_version(binary: Path, *, timeout_s: float = VERSION_TIMEOUT_S) -> str:
    """Run ``<binary> --version`` and return the version; raises :class:`LibreOfficeError`.

    Call :func:`check_binary` first. The program runs without network (:func:`confine`; without
    a working block nothing is started), from an empty temporary folder with a
    private, throwaway profile (``-env:UserInstallation``) that carries the hardening settings,
    as an argument list, with an allowlisted environment and its output captured and capped.
    After ``timeout_s`` the whole process tree is ended (its process group on POSIX,
    ``taskkill /T`` on Windows).
    """
    with tempfile.TemporaryDirectory(prefix="polder-lo-check-", ignore_cleanup_errors=True) as tmp:
        profile = Path(tmp) / "profile"
        work = Path(tmp) / "work"
        work.mkdir()
        try:
            write_profile_settings(profile)
        except OSError as exc:
            raise LibreOfficeError(
                f"the check profile could not be written: {exc}", "libreoffice_check_profile"
            ) from None
        argv = confine(
            [
                str(binary),
                f"-env:UserInstallation={profile.as_uri()}",
                "--headless",
                "--version",
            ]
        )
        try:
            result = run_tree(
                argv, cwd=work, env=conversion_env(), timeout_s=timeout_s, stderr=subprocess.STDOUT
            )
        except OSError as exc:
            raise LibreOfficeError(
                f"LibreOffice could not be started: {exc.strerror or exc}",
                "libreoffice_start_failed",
            ) from None
        except subprocess.TimeoutExpired:
            raise LibreOfficeError(
                f"LibreOffice did not answer within {timeout_s:g} s and was stopped",
                "libreoffice_timeout",
                seconds=timeout_s,
            ) from None
        if result.returncode != 0:
            raise LibreOfficeError(
                f"LibreOffice exited with status {result.returncode}",
                "libreoffice_exit_status",
                status=result.returncode,
            )
    return parse_version(result.stdout[:_OUTPUT_CAP].decode("utf-8", errors="replace"))


@dataclass(frozen=True)
class Validated:
    """A program that passed every check: its real path and its version."""

    path: str
    version: str


def validate(
    raw: str, *, timeout_s: float = VERSION_TIMEOUT_S, allow_bare: bool = False
) -> Validated:
    """:func:`check_binary`, the network block, then :func:`read_version`.

    Raises :class:`LibreOfficeError`; without a working network block (:func:`confinement_status`)
    LibreOffice cannot be switched on and is not started.
    """
    real = check_binary(raw, allow_bare=allow_bare)
    status = confinement_status()
    if not status.enforced:
        raise LibreOfficeError(
            unconfined_message(status) + ", so it cannot be switched on",
            "libreoffice_unconfined",
            **_problem_params(status),
        )
    return Validated(str(real), read_version(real, timeout_s=timeout_s))


# ---------------------------------------------------------------------------
# The administrator's choice
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Choice:
    """What the administrator chose: on with a validated program, or off."""

    enabled: bool
    path: str = ""
    version: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": CHOICE_SCHEMA_VERSION,
            "enabled": self.enabled,
            "path": self.path,
            "version": self.version,
        }


def agent_config_path(
    env: Mapping[str, str] | None = None, root: Path | None = None, agent: str = AGENT
) -> Path:
    """Where the filesystem agent's ``config.yaml`` is (or will be), as the agent looks for it.

    ``POLDER_FILESYSTEM_CONFIG``, else ``<data>/config/agents/<agent>/config.yaml`` with
    ``POLDER_DATA_DIR`` set, else ``agents/<agent>/config.yaml`` of the checkout.
    """
    env = os.environ if env is None else env
    named = env.get(ENV_AGENT_CONFIG, "").strip()
    if named:
        return Path(named)
    in_data_dir = paths.agent_config_file(agent, env)
    if in_data_dir is not None:
        return in_data_dir
    return (root or project_root()) / "agents" / agent / paths.AGENT_CONFIG_NAME


def choice_file(config_path: Path) -> Path:
    """The choice file that belongs to the agent config ``config_path`` (its sibling)."""
    return config_path.parent / CHOICE_FILE_NAME


def read_choice(file: Path) -> Choice | None:
    """The stored choice; None without a file. Raises :class:`LibreOfficeError` if damaged."""
    try:
        if not file.is_file():
            return None
        with file.open("rb") as handle:
            raw = handle.read(MAX_CHOICE_BYTES + 1)
    except OSError as exc:
        raise LibreOfficeError(
            f"{file} cannot be read: {exc.strerror or exc}",
            "libreoffice_choice_unreadable",
            path=str(file),
        ) from None
    try:
        if len(raw) > MAX_CHOICE_BYTES:
            raise ValueError("too large")
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or data.get("schema_version") != CHOICE_SCHEMA_VERSION:
            raise ValueError("unknown layout")
        enabled, path, version = data.get("enabled"), data.get("path", ""), data.get("version", "")
        if not isinstance(enabled, bool) or not isinstance(path, str):
            raise ValueError("wrong types")
        if not isinstance(version, str) or (enabled and not path):
            raise ValueError("wrong types")
    except (ValueError, UnicodeDecodeError) as exc:
        raise LibreOfficeError(
            f"{file} is not a valid LibreOffice choice ({exc})",
            "libreoffice_choice_damaged",
            path=str(file),
        ) from None
    return Choice(enabled=enabled, path=path, version=version)


def write_choice(file: Path, choice: Choice) -> None:
    """Store ``choice`` (:func:`write_private_json`)."""
    write_private_json(file, choice.to_dict())


def write_private_json(file: Path, content: Mapping[str, Any]) -> None:
    """Write ``content`` atomically (temporary file in the same folder, ``fsync``, rename).

    The file is readable by this user only (mode 0o600). Also used for the OCR switch
    (:mod:`polder_sdk.ocr_choice`), which lies next to this one.
    """
    if not file.parent.exists():
        paths.ensure_private_dir(file.parent)
    data = (json.dumps(content, indent=2) + "\n").encode("utf-8")
    descriptor, name = tempfile.mkstemp(dir=file.parent, prefix=f".{file.name}.", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            if hasattr(os, "fchmod"):
                os.fchmod(handle.fileno(), 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, file)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(name)
        raise


def enable(file: Path, raw: str, *, timeout_s: float = VERSION_TIMEOUT_S) -> Choice:
    """Validate the program at ``raw`` (an absolute path) and store it as the choice."""
    found = validate(raw, timeout_s=timeout_s)
    choice = Choice(enabled=True, path=found.path, version=found.version)
    write_choice(file, choice)
    return choice


def disable(file: Path) -> Choice:
    """Store "off": the agent reads these files with the built-in readers."""
    choice = Choice(enabled=False)
    write_choice(file, choice)
    return choice


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def _show(data: Any, as_json: bool, text: str) -> None:
    print(json.dumps(data, indent=2) if as_json else text)


def _describe(choice: Choice | None) -> str:
    if choice is None:
        return "not set: config.yaml decides (the built-in readers by default)"
    if not choice.enabled:
        return "off: the built-in readers"
    return f"on: LibreOffice {choice.version} at {choice.path}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m polder_sdk.libreoffice",
        description="Find, check and switch on an installed LibreOffice for .doc and .xls files.",
    )
    parser.add_argument("--config", type=Path, default=None, help="the agent's config.yaml")
    parser.add_argument("--json", action="store_true", help="print JSON")
    steps = parser.add_subparsers(dest="step", required=True)
    steps.add_parser("detect", help="list the installations found in the standard places")
    steps.add_parser("status", help="show the stored choice")
    enable_step = steps.add_parser("enable", help="check a program and switch it on")
    enable_step.add_argument("path", help="absolute path to soffice")
    steps.add_parser("disable", help="use the built-in readers")
    args = parser.parse_args(argv)
    file = choice_file(args.config or agent_config_path())
    try:
        if args.step == "detect":
            installs = []
            for found in detect():
                entry: dict[str, str | None] = {"path": found, "version": None, "error": None}
                try:
                    entry["version"] = read_version(Path(found))
                except LibreOfficeError as exc:
                    entry["error"] = str(exc)
                installs.append(entry)
            lines = [
                f"{e['path']}  "
                + (f"LibreOffice {e['version']}" if e["version"] else str(e["error"]))
                for e in installs
            ]
            status = confinement_status()
            if not status.enforced:
                lines.append(unconfined_message(status) + ": the built-in readers are used")
            _show(
                {"installations": installs, "confinement": status.to_dict()},
                args.json,
                "\n".join(lines) or "none found",
            )
        elif args.step == "status":
            current = read_choice(file)
            _show(current.to_dict() if current else None, args.json, _describe(current))
        elif args.step == "enable":
            chosen = enable(file, args.path)
            _show(chosen.to_dict(), args.json, _describe(chosen) + "\nRestart Polder to use it.")
        else:
            _show(disable(file).to_dict(), args.json, "off: the built-in readers")
    except (LibreOfficeError, paths.DataDirError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
