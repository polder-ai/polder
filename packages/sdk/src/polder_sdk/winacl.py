"""Owner-only admin token files on Windows, for the API gateway (#453).

The gateway keeps its admin token in a file only the current user may read. Node.js cannot set a
security descriptor when it creates a file, and no in-box Windows tool but PowerShell prints a
file's owner, so the gateway asks the installation's own Python (``POLDER_PYTHON``, set by
``tools/run-all.py``) instead. Both commands work in-process through the Windows API (ctypes)::

    python -I -m polder_sdk.winacl read <path>
    python -I -m polder_sdk.winacl write <path>      (the token on stdin)
    python -I -m polder_sdk.winacl replace <path>    (the token on stdin)

``read`` prints one JSON line about an existing file and exits 0::

    {"owner": "S-1-5-21-...", "dacl": "D:P(A;;FA;;;S-1-5-21-...)", "grants_others": false,
     "sid": "S-1-5-21-...", "volume": "2882400001", "file_id": "1125899906842710"}

``owner`` is the file's owner as a SID string (never an SDDL alias; the gateway applies its owner
rule to it), ``dacl`` the access list in SDDL (for messages; it may use aliases such as ``LA``),
``grants_others`` whether an allow entry names anyone but this account, compared by SID through
the Windows API (so the built-in Administrator, which SDDL writes as ``LA``, needs no guessing),
and ``sid`` the account this process runs as, so the gateway can check that it is its own.
``volume`` and ``file_id`` say which file all of that was read from: the volume serial number
(``dwVolumeSerialNumber``, 32 bits) and the file index (``nFileIndexHigh << 32 |
nFileIndexLow``, 64 bits) of ``GetFileInformationByHandle``, as decimal strings (a JSON number
above 2**53 would lose digits in JavaScript). ``write`` and ``replace`` print the first four keys
only.

``write`` and ``replace`` put the token read from stdin (one line of at least 32 characters of
A-Z a-z 0-9 _ -) into ``<path>`` without a moment in which another account could open it:

1. a temporary file next to ``<path>`` (``.<name>.<random>.tmp``) is created with ``CREATE_NEW``,
   no sharing, and a security descriptor that makes this account its owner and grants only this
   account (``O:<sid>D:P(A;;FA;;;<sid>)``): the file never has any other access list;
2. it is marked for deletion at once, so a crash or a kill before the rename leaves nothing
   (only one in the instant between clearing the mark and the rename can leave the owner-only
   file behind; the gateway removes such leftovers at a later start);
3. its owner and access list are read back through the handle and checked (owner this account,
   no allow entry for anyone else) before the token is written;
4. the token is written and flushed, the deletion mark is cleared, and the file is renamed to
   ``<path>`` (its full path) through the same handle (``SetFileInformationByHandle``):
   ``write`` fails when ``<path>`` exists (exit 3: never overwritten), ``replace`` replaces it
   (exit 4 on ERROR_SHARING_VIOLATION only; ERROR_ACCESS_DENIED, which a target held open by another
   process typically yields too, is exit 2 like any other failure, since it may as well be
   permissions that refuse the rename).

Every step after the create works on the one handle from step 1, so the file that is checked is
the file that is written and renamed, whatever happens to names in the folder meanwhile; and
there is no staging folder that another account could rename away through a handle it opened
earlier. On success ``write``/``replace`` print the JSON line of ``read`` without ``volume`` and
``file_id``, for the file written.

``read`` opens ``<path>`` once (``CreateFileW`` with ``READ_CONTROL | FILE_READ_ATTRIBUTES``,
sharing read, write and delete, ``OPEN_EXISTING`` and ``FILE_FLAG_OPEN_REPARSE_POINT``) and reads
everything through that handle: attributes, volume and file index first, then owner and access
list (``GetSecurityInfo``). The last component of ``<path>`` is never followed: a symbolic link,
junction or any other reparse point there is opened as itself and refused, and so is a folder
(opening one needs ``FILE_FLAG_BACKUP_SEMANTICS``, which is not passed). Folders above it resolve
as usual. The handle reads no content and blocks no other process. The gateway reads the token
only when ``volume`` and ``file_id`` equal what Node.js reports for the path before it asks
(lstat) and for the descriptor it then reads the token from (fstat): libuv fills ``st_dev`` with
the same 32-bit volume serial number and ``st_ino`` with the same file index.

On any error, and on every system but Windows, the command prints a diagnosis to stderr (one line
per step with its win32 error code, and the temporary file's owner and access list as read back)
and exits 2 (3 and 4 as above); the gateway then keeps the token in memory and logs the diagnosis.
Neither the token nor the file's content is ever printed; nothing is logged.
"""

from __future__ import annotations

import contextlib
import json
import re
import secrets
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import PureWindowsPath
from typing import BinaryIO, Protocol, TextIO

from polder_sdk import runfile

EXIT_OK = 0
EXIT_ERROR = 2
#: ``write``: the target exists (the gateway reads that file instead).
EXIT_EXISTS = 3
#: ``replace``: the target cannot be replaced because another process holds it open in a way that
#: conflicts (ERROR_SHARING_VIOLATION only; ERROR_ACCESS_DENIED is a plain failure, exit 2).
EXIT_IN_USE = 4
USAGE = "usage: python -I -m polder_sdk.winacl read|write|replace <absolute path>"

#: What the gateway accepts as a token (admin-token.ts: ADMIN_TOKEN_MIN_LENGTH, TOKEN_PATTERN).
_TOKEN = re.compile(r"[A-Za-z0-9_-]{32,512}")
#: The most stdin is read for a token (a longer input is refused).
_MAX_INPUT = 1024

#: ACE types (winnt.h). The DACL of a token file may hold only these two; any other allow form
#: (object, callback, conditional) fails closed, and other deny forms grant nothing.
ACCESS_ALLOWED_ACE_TYPE = 0
ACCESS_DENIED_ACE_TYPE = 1
_DENY_ACE_TYPES = frozenset({ACCESS_DENIED_ACE_TYPE, 6, 10, 12})

#: File attributes (winnt.h) that ``read`` refuses: a folder, or a reparse point of any kind.
FILE_ATTRIBUTE_DIRECTORY = 0x10
FILE_ATTRIBUTE_REPARSE_POINT = 0x400

#: Win32 error codes the write steps map to their own exit codes (ERROR_ACCESS_DENIED: exit 2).
ERROR_ACCESS_DENIED = 5
ERROR_SHARING_VIOLATION = 32
ERROR_FILE_EXISTS = 80
ERROR_ALREADY_EXISTS = 183


class Win32Error(OSError):
    """A failed Win32 call; ``code`` is its error code (GetLastError or the returned value)."""

    def __init__(self, what: str, code: int) -> None:
        super().__init__(f"{what} failed (win32 error {code})")
        self.code = code


@dataclass(frozen=True)
class Security:
    """Owner and DACL of a file, read through a handle (``write`` and ``read``).

    ``aces`` lists ``(ACE type, trustee SID string)`` per entry, the SID ``None`` for an ACE
    type whose trustee is not read (not 0 or 1); ``aces`` is None for a null DACL (everyone).
    ``sddl`` is the descriptor in SDDL, for diagnosis only.
    """

    owner: str
    aces: tuple[tuple[int, str | None], ...] | None
    sddl: str


@dataclass(frozen=True)
class FileIdentity:
    """What ``GetFileInformationByHandle`` says about an open file.

    ``volume`` is ``dwVolumeSerialNumber``, ``file_id`` is ``nFileIndexHigh << 32 |
    nFileIndexLow``, ``attributes`` is ``dwFileAttributes``.
    """

    volume: int
    file_id: int
    attributes: int


def identity_problem(identity: FileIdentity) -> str:
    """Why the file ``read`` opened is not a plain file, or "" when it is."""
    if identity.attributes & FILE_ATTRIBUTE_REPARSE_POINT:
        return "a reparse point (a symbolic link, a junction or another kind), not a plain file"
    if identity.attributes & FILE_ATTRIBUTE_DIRECTORY:
        return "a folder, not a file"
    return ""


def dacl_problem(security: Security, sid: str) -> str:
    """Why ``security`` is not owner-only for ``sid``, or "" when it is.

    Owner-only: owned by ``sid``, a DACL (not null) whose allow entries all name ``sid``, and no
    entry of a type other than ACCESS_ALLOWED or a deny type (fail closed on object, callback or
    conditional entries).
    """
    if security.owner.upper() != sid.upper():
        return f"owned by {security.owner}, not by {sid}"
    if security.aces is None:
        return "a null DACL lets everyone in"
    for ace_type, trustee in security.aces:
        if ace_type in _DENY_ACE_TYPES:
            continue
        if ace_type != ACCESS_ALLOWED_ACE_TYPE:
            return f"an entry of type {ace_type} cannot be checked"
        if (trustee or "").upper() != sid.upper():
            return f"an allow entry for {trustee}"
    return ""


def grants_others(aces: tuple[tuple[int, str | None], ...] | None, sid: str) -> bool:
    """True when ``aces`` (Security.aces) let in anyone but ``sid``; a null DACL does."""
    problem = dacl_problem(Security(owner=sid, aces=aces, sddl=""), sid)
    return problem != ""


class Api(Protocol):
    """The Windows calls ``write``/``replace``/``read`` need; WindowsApi is the real one."""

    def current_sid(self) -> str: ...

    def create_private(self, path: PureWindowsPath, sid: str) -> int: ...

    def set_delete(self, handle: int, delete: bool) -> None: ...

    def security_of_handle(self, handle: int) -> Security: ...

    def write_all(self, handle: int, data: bytes) -> None: ...

    def flush(self, handle: int) -> None: ...

    def rename(self, handle: int, target: PureWindowsPath, replace: bool) -> None: ...

    def close(self, handle: int) -> None: ...

    def open_existing(self, path: PureWindowsPath) -> int: ...

    def identity_of_handle(self, handle: int) -> FileIdentity: ...


@dataclass
class Steps:
    """The diagnosis of one command: one line per step, written to stderr on failure."""

    lines: list[str] = field(default_factory=list)

    def run[T](self, name: str, call: Callable[[], T]) -> T:
        """Run ``call`` as step ``name`` and record its outcome (never its value)."""
        try:
            result = call()
        except OSError as exc:
            self.lines.append(f"step {name}: {exc}")
            raise
        self.lines.append(f"step {name}: ok")
        return result

    def note(self, line: str) -> None:
        self.lines.append(line)


class StepFailed(Exception):
    """A write step failed; ``exit_code`` is what the command returns."""

    def __init__(self, exit_code: int) -> None:
        super().__init__(exit_code)
        self.exit_code = exit_code


def _answer(
    security: Security, sid: str, identity: FileIdentity | None = None
) -> dict[str, object]:
    dacl_at = security.sddl.find("D:")
    answer: dict[str, object] = {
        "owner": security.owner,
        "dacl": security.sddl[dacl_at:] if dacl_at >= 0 else "",
        "grants_others": grants_others(security.aces, sid),
        "sid": sid,
    }
    if identity is not None:
        answer["volume"] = str(identity.volume)
        answer["file_id"] = str(identity.file_id)
    return answer


def read(path: PureWindowsPath, api: Api, steps: Steps) -> dict[str, object]:
    """The JSON answer of ``read`` for ``path`` (see the module docstring).

    Everything is read through one handle that does not follow a reparse point at ``path``.

    Raises:
        StepFailed: ``path`` is a reparse point or a folder (exit 2).
        OSError: the file cannot be opened, or its identity, owner or access list cannot be read.
    """
    sid = steps.run("account", api.current_sid)
    handle = steps.run(
        "open (READ_CONTROL, no reparse point followed)", lambda: api.open_existing(path)
    )
    try:
        identity = steps.run(
            "read attributes, volume and file id", lambda: api.identity_of_handle(handle)
        )
        problem = identity_problem(identity)
        if problem:
            steps.note(f"step check plain file: {problem}; refused")
            raise StepFailed(EXIT_ERROR)
        steps.note("step check plain file: ok")
        security = steps.run("read owner and access list", lambda: api.security_of_handle(handle))
        if not security.sddl.startswith("O:") or "D:" not in security.sddl:
            raise OSError("the security descriptor is not in the expected form")
        return _answer(security, sid, identity)
    finally:
        with contextlib.suppress(OSError):
            steps.run("close", lambda: api.close(handle))


def write(
    path: PureWindowsPath, token: str, api: Api, steps: Steps, *, replace: bool
) -> dict[str, object]:
    """Write ``token`` to ``path`` owner-only (see the module docstring); the JSON answer.

    Raises:
        StepFailed: a step failed (its diagnosis is in ``steps``); ``exit_code`` says how.
    """
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        sid = steps.run("account", api.current_sid)
        handle = steps.run(
            f"create {temporary.name} owner-only (CREATE_NEW, no sharing)",
            lambda: api.create_private(temporary, sid),
        )
    except OSError as exc:
        raise StepFailed(EXIT_ERROR) from exc
    renamed = False
    try:
        steps.run("mark for deletion", lambda: api.set_delete(handle, True))
        security = steps.run(
            "read back owner and access list", lambda: api.security_of_handle(handle)
        )
        steps.note(f"temporary file: {security.sddl}")
        problem = dacl_problem(security, sid)
        if problem:
            steps.note(f"step check owner-only: {problem}")
            raise StepFailed(EXIT_ERROR)
        steps.note("step check owner-only: ok")
        steps.run("write", lambda: api.write_all(handle, f"{token}\n".encode("ascii")))
        steps.run("flush", lambda: api.flush(handle))
        steps.run("clear the deletion mark", lambda: api.set_delete(handle, False))
        verb = "replace" if replace else "rename to (never over an existing file)"
        try:
            steps.run(f"{verb} {path.name}", lambda: api.rename(handle, path, replace))
        except Win32Error as exc:
            if not replace and exc.code in (ERROR_FILE_EXISTS, ERROR_ALREADY_EXISTS):
                raise StepFailed(EXIT_EXISTS) from exc
            # Only a sharing violation says "held open"; ERROR_ACCESS_DENIED may as well be
            # permissions that refuse the rename, so it stays a plain failure (exit 2).
            if replace and exc.code == ERROR_SHARING_VIOLATION:
                raise StepFailed(EXIT_IN_USE) from exc
            raise
        renamed = True
        return _answer(security, sid)
    except OSError as exc:
        raise StepFailed(EXIT_ERROR) from exc
    finally:
        # Not renamed into place: delete it (the mark takes effect when the handle closes).
        _close(handle, api, steps, delete=not renamed)


def _close(handle: int, api: Api, steps: Steps, *, delete: bool) -> None:
    """Close the handle; when ``delete``, mark the file for deletion first (best effort)."""
    if delete:
        with contextlib.suppress(OSError):
            steps.run("mark for deletion (cleanup)", lambda: api.set_delete(handle, True))
    with contextlib.suppress(OSError):
        steps.run("close", lambda: api.close(handle))


def _read_token(stdin: BinaryIO) -> str | None:
    raw = stdin.read(_MAX_INPUT + 1)
    if len(raw) > _MAX_INPUT:
        return None
    try:
        text = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        return None
    return text if _TOKEN.fullmatch(text) else None


def _absolute(raw: str) -> PureWindowsPath | None:
    """``raw`` as a path when it is absolute with a drive letter (``C:\\…``), else None."""
    pure = PureWindowsPath(raw)
    if not raw or not pure.drive or len(pure.drive) != 2 or not pure.is_absolute():
        return None
    if ".." in pure.parts or pure.name in ("", ".", ".."):
        return None
    return pure


def main(
    argv: Sequence[str] | None = None,
    *,
    windows: bool | None = None,
    api: Api | None = None,
    stdin: BinaryIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Run one command (see the module docstring); returns the exit code.

    ``windows``, ``api``, ``stdin``, ``stdout`` and ``stderr`` replace the platform check, the
    Windows calls and the streams (tests only).
    """
    args = list(sys.argv[1:] if argv is None else argv)
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    command = args[0] if args else ""
    path = _absolute(args[1]) if len(args) == 2 else None
    if command not in ("read", "write", "replace") or path is None:
        print(USAGE, file=err)
        return EXIT_ERROR
    if not (sys.platform == "win32" if windows is None else windows):
        print("winacl: owners and access lists are read on Windows only", file=err)
        return EXIT_ERROR
    calls = api if api is not None else WindowsApi()
    steps = Steps()
    try:
        if command == "read":
            answer = read(path, calls, steps)
        else:
            token = _read_token(stdin if stdin is not None else sys.stdin.buffer)
            if token is None:
                print("winacl: stdin holds no valid token", file=err)
                return EXIT_ERROR
            answer = write(path, token, calls, steps, replace=command == "replace")
    except StepFailed as exc:
        _diagnose(command, steps, err)
        return exc.exit_code
    except OSError as exc:
        steps.note(f"error: {exc}")
        _diagnose(command, steps, err)
        return EXIT_ERROR
    print(json.dumps(answer, separators=(",", ":")), file=out)
    return EXIT_OK


def _diagnose(command: str, steps: Steps, err: TextIO) -> None:
    """The steps of a failed command, one line each (SIDs, SDDL and win32 codes; no content)."""
    for line in steps.lines:
        print(f"winacl {command}: {line}", file=err)


# ---------------------------------------------------------------------------
# The Windows calls (ctypes)
# ---------------------------------------------------------------------------

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _DELETE = 0x00010000
    _READ_CONTROL = 0x00020000
    _FILE_READ_ATTRIBUTES = 0x0080
    _GENERIC_WRITE = 0x40000000
    _FILE_SHARE_ALL = 0x1 | 0x2 | 0x4  # read, write and delete
    _CREATE_NEW = 1
    _OPEN_EXISTING = 3
    _FILE_ATTRIBUTE_NORMAL = 0x80
    _FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    _FILE_RENAME_INFO = 3
    _FILE_DISPOSITION_INFO = 4
    _SE_FILE_OBJECT = 1
    _OWNER_SECURITY_INFORMATION = 0x1
    _DACL_SECURITY_INFORMATION = 0x4
    _SDDL_REVISION_1 = 1
    _ACL_SIZE_INFORMATION = 2

    class _SecurityAttributes(ctypes.Structure):
        _fields_ = (
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", wintypes.BOOL),
        )

    class _FileDispositionInfo(ctypes.Structure):
        _fields_ = (("DeleteFile", wintypes.BOOLEAN),)

    class _ByHandleFileInformation(ctypes.Structure):
        _fields_ = (
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        )

    class _AclSizeInformation(ctypes.Structure):
        _fields_ = (
            ("AceCount", wintypes.DWORD),
            ("AclBytesInUse", wintypes.DWORD),
            ("AclBytesFree", wintypes.DWORD),
        )

    class _AceHeader(ctypes.Structure):
        _fields_ = (
            ("AceType", ctypes.c_ubyte),
            ("AceFlags", ctypes.c_ubyte),
            ("AceSize", wintypes.WORD),
        )

    #: The SID of ACCESS_ALLOWED_ACE and ACCESS_DENIED_ACE follows the header and the mask.
    _ACE_SID_OFFSET = ctypes.sizeof(_AceHeader) + ctypes.sizeof(wintypes.DWORD)

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _adv = ctypes.WinDLL("advapi32", use_last_error=True)
    _k32.CreateFileW.restype = wintypes.HANDLE
    _k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _k32.SetFileInformationByHandle.restype = wintypes.BOOL
    _k32.SetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _k32.WriteFile.restype = wintypes.BOOL
    _k32.WriteFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    _k32.GetFileInformationByHandle.restype = wintypes.BOOL
    _k32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_ByHandleFileInformation),
    ]
    _k32.FlushFileBuffers.restype = wintypes.BOOL
    _k32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.restype = wintypes.BOOL
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.LocalFree.restype = ctypes.c_void_p
    _k32.LocalFree.argtypes = [ctypes.c_void_p]
    _adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    _adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
    ]
    _adv.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL
    _adv.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(wintypes.ULONG),
    ]
    _adv.GetSecurityInfo.restype = wintypes.DWORD
    _adv.GetSecurityInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _adv.GetAclInformation.restype = wintypes.BOOL
    _adv.GetAclInformation.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_int,
    ]
    _adv.GetAce.restype = wintypes.BOOL
    _adv.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    _adv.ConvertSidToStringSidW.restype = wintypes.BOOL
    _adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]

    def _last_error(what: str) -> Win32Error:
        return Win32Error(what, ctypes.get_last_error())

    def _sid_string(sid: int | None) -> str:
        text = wintypes.LPWSTR()
        if not _adv.ConvertSidToStringSidW(sid, ctypes.byref(text)):
            raise _last_error("ConvertSidToStringSid")
        try:
            return str(text.value or "")
        finally:
            _k32.LocalFree(ctypes.cast(text, ctypes.c_void_p))

    def _security(
        read: Callable[[ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p], int], what: str
    ) -> Security:
        """Owner, DACL entries and SDDL from GetSecurityInfo."""
        owner = ctypes.c_void_p()
        dacl = ctypes.c_void_p()
        descriptor = ctypes.c_void_p()
        code = read(owner, dacl, descriptor)
        if code != 0:
            raise Win32Error(what, code)
        try:
            text = wintypes.LPWSTR()
            if not _adv.ConvertSecurityDescriptorToStringSecurityDescriptorW(
                descriptor,
                _SDDL_REVISION_1,
                _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
                ctypes.byref(text),
                None,
            ):
                raise _last_error("ConvertSecurityDescriptorToStringSecurityDescriptor")
            try:
                sddl = str(text.value or "")
            finally:
                _k32.LocalFree(ctypes.cast(text, ctypes.c_void_p))
            aces: tuple[tuple[int, str | None], ...] | None = None
            if dacl.value:
                size = _AclSizeInformation()
                if not _adv.GetAclInformation(
                    dacl, ctypes.byref(size), ctypes.sizeof(size), _ACL_SIZE_INFORMATION
                ):
                    raise _last_error("GetAclInformation")
                entries: list[tuple[int, str | None]] = []
                for index in range(size.AceCount):
                    ace = ctypes.c_void_p()
                    if not _adv.GetAce(dacl, index, ctypes.byref(ace)):
                        raise _last_error("GetAce")
                    header = _AceHeader.from_address(ace.value or 0)
                    trustee: str | None = None
                    if header.AceType in (ACCESS_ALLOWED_ACE_TYPE, ACCESS_DENIED_ACE_TYPE):
                        trustee = _sid_string((ace.value or 0) + _ACE_SID_OFFSET)
                    entries.append((int(header.AceType), trustee))
                aces = tuple(entries)
            return Security(owner=_sid_string(owner.value), aces=aces, sddl=sddl)
        finally:
            _k32.LocalFree(descriptor)

    class WindowsApi:
        """The real Windows calls behind :class:`Api`."""

        def current_sid(self) -> str:
            return runfile.current_user_sid()

        def create_private(self, path: PureWindowsPath, sid: str) -> int:
            descriptor = ctypes.c_void_p()
            if not _adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                f"O:{sid}D:P(A;;FA;;;{sid})", _SDDL_REVISION_1, ctypes.byref(descriptor), None
            ):
                raise _last_error("ConvertStringSecurityDescriptorToSecurityDescriptor")
            try:
                attributes = _SecurityAttributes(
                    ctypes.sizeof(_SecurityAttributes), descriptor.value, False
                )
                handle = _k32.CreateFileW(
                    str(path),
                    _GENERIC_WRITE | _DELETE | _READ_CONTROL,
                    0,  # no sharing: nobody else can open it while the handle is open
                    ctypes.byref(attributes),
                    _CREATE_NEW,
                    _FILE_ATTRIBUTE_NORMAL | _FILE_FLAG_OPEN_REPARSE_POINT,
                    None,
                )
                if handle is None or handle == _INVALID_HANDLE_VALUE:
                    raise _last_error("CreateFileW")
                return int(handle)
            finally:
                _k32.LocalFree(descriptor)

        def set_delete(self, handle: int, delete: bool) -> None:
            info = _FileDispositionInfo(delete)
            if not _k32.SetFileInformationByHandle(
                handle, _FILE_DISPOSITION_INFO, ctypes.byref(info), ctypes.sizeof(info)
            ):
                raise _last_error("SetFileInformationByHandle(FileDispositionInfo)")

        def security_of_handle(self, handle: int) -> Security:
            def call(owner: ctypes.c_void_p, dacl: ctypes.c_void_p, sd: ctypes.c_void_p) -> int:
                return int(
                    _adv.GetSecurityInfo(
                        handle,
                        _SE_FILE_OBJECT,
                        _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
                        ctypes.byref(owner),
                        None,
                        ctypes.byref(dacl),
                        None,
                        ctypes.byref(sd),
                    )
                )

            return _security(call, "GetSecurityInfo")

        def write_all(self, handle: int, data: bytes) -> None:
            written = wintypes.DWORD()
            if not _k32.WriteFile(handle, data, len(data), ctypes.byref(written), None):
                raise _last_error("WriteFile")
            if written.value != len(data):
                raise Win32Error("WriteFile (short write)", 0)

        def flush(self, handle: int) -> None:
            if not _k32.FlushFileBuffers(handle):
                raise _last_error("FlushFileBuffers")

        def rename(self, handle: int, target: PureWindowsPath, replace: bool) -> None:
            # The full path (as Rust's std::fs::rename passes it): a bare name could be read
            # relative to the working directory, not to the file's folder.
            name = str(target)
            units = len(name.encode("utf-16-le")) // 2

            class _FileRenameInfo(ctypes.Structure):
                _fields_ = (
                    ("ReplaceIfExists", wintypes.DWORD),  # a BOOLEAN in a DWORD union
                    ("RootDirectory", wintypes.HANDLE),
                    ("FileNameLength", wintypes.DWORD),
                    ("FileName", ctypes.c_wchar * (units + 1)),
                )

            info = _FileRenameInfo(1 if replace else 0, None, units * 2, name)
            if not _k32.SetFileInformationByHandle(
                handle, _FILE_RENAME_INFO, ctypes.byref(info), ctypes.sizeof(info)
            ):
                raise _last_error("SetFileInformationByHandle(FileRenameInfo)")

        def close(self, handle: int) -> None:
            if not _k32.CloseHandle(handle):
                raise _last_error("CloseHandle")

        def open_existing(self, path: PureWindowsPath) -> int:
            # READ_CONTROL for the owner and access list, FILE_READ_ATTRIBUTES for the identity:
            # no content, and every sharing mode, so this never blocks the gateway or a writer.
            # FILE_FLAG_OPEN_REPARSE_POINT opens a link or junction itself (read() refuses it);
            # without FILE_FLAG_BACKUP_SEMANTICS a folder does not open at all.
            handle = _k32.CreateFileW(
                str(path),
                _READ_CONTROL | _FILE_READ_ATTRIBUTES,
                _FILE_SHARE_ALL,
                None,
                _OPEN_EXISTING,
                _FILE_FLAG_OPEN_REPARSE_POINT,
                None,
            )
            if handle is None or handle == _INVALID_HANDLE_VALUE:
                raise _last_error("CreateFileW")
            return int(handle)

        def identity_of_handle(self, handle: int) -> FileIdentity:
            info = _ByHandleFileInformation()
            if not _k32.GetFileInformationByHandle(handle, ctypes.byref(info)):
                raise _last_error("GetFileInformationByHandle")
            return FileIdentity(
                volume=int(info.dwVolumeSerialNumber),
                file_id=(int(info.nFileIndexHigh) << 32) | int(info.nFileIndexLow),
                attributes=int(info.dwFileAttributes),
            )

else:

    class WindowsApi:
        """Off Windows every call fails; main() refuses before it gets here."""

        def _fail(self) -> OSError:
            return OSError("owners and access lists are read on Windows only")

        def current_sid(self) -> str:
            raise self._fail()

        def create_private(self, path: PureWindowsPath, sid: str) -> int:
            raise self._fail()

        def set_delete(self, handle: int, delete: bool) -> None:
            raise self._fail()

        def security_of_handle(self, handle: int) -> Security:
            raise self._fail()

        def write_all(self, handle: int, data: bytes) -> None:
            raise self._fail()

        def flush(self, handle: int) -> None:
            raise self._fail()

        def rename(self, handle: int, target: PureWindowsPath, replace: bool) -> None:
            raise self._fail()

        def close(self, handle: int) -> None:
            raise self._fail()

        def open_existing(self, path: PureWindowsPath) -> int:
            raise self._fail()

        def identity_of_handle(self, handle: int) -> FileIdentity:
            raise self._fail()


if __name__ == "__main__":
    raise SystemExit(main())
