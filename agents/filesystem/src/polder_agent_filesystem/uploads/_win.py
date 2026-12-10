"""Windows file handles for uploads into the documents folder: no write or delete through a link.

Windows has no ``openat``, so the walk holds a handle on every folder from the root down:

- **The root** is opened following links (as on POSIX, the configured root may be a link), every
  folder below it with ``FILE_FLAG_OPEN_REPARSE_POINT``, so a reparse point (symbolic link,
  junction, or any other) is opened itself, seen in its attributes, and refused.
- **No swap while held.** Each handle has read access, which takes part in the share check, and
  is opened without ``FILE_SHARE_DELETE``, so nobody can rename or delete a held folder (and so
  put a junction in its place) until the walk closes it. The next component is opened by the
  held folder's final path (``GetFinalPathNameByHandleW``), and its own final path must be that
  path plus its name.
- **The file** is created with ``CREATE_NEW`` and ``FILE_FLAG_OPEN_REPARSE_POINT`` (an existing
  file or link is never opened, let alone replaced), its final path is checked through the
  handle, and a failed write deletes it through the same handle.
- **A delete** opens the file without following a link and without sharing write or delete,
  refuses anything but a regular file, checks the final path, hashes the content through the
  handle and deletes through that handle, so the bytes checked are the bytes removed.

- **Local roots only.** On a network share the server, not this machine, keeps the share modes,
  and an SMB server need not, so a root that is a UNC path or a network drive is refused.

Anything unexpected raises; the caller refuses. Only ``ctypes``. Imported on Windows only.
"""

from __future__ import annotations

import ctypes
import io
import msvcrt
import os
import sys
from collections.abc import Sequence
from ctypes import wintypes
from pathlib import Path
from types import TracebackType
from typing import BinaryIO

assert sys.platform == "win32"

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
DELETE = 0x00010000
FILE_SHARE_READ = 0x1
FILE_SHARE_WRITE = 0x2
CREATE_NEW = 1
OPEN_EXISTING = 3
FILE_ATTRIBUTE_DIRECTORY = 0x10
FILE_ATTRIBUTE_NORMAL = 0x80
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
FILE_TYPE_DISK = 0x1
DRIVE_REMOTE = 4
#: ``FILE_INFO_BY_HANDLE_CLASS.FileDispositionInfo``.
FILE_DISPOSITION_INFO_CLASS = 4
ERROR_FILE_NOT_FOUND = 2
ERROR_PATH_NOT_FOUND = 3
ERROR_ALREADY_EXISTS = 183
_MISSING = frozenset({ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND})
#: Longest path ``GetFinalPathNameByHandleW`` can return, in characters.
_MAX_PATH_CHARS = 32768
#: Characters a single component must not hold: a separator or a stream would add a step the
#: walk did not check.
_NOT_IN_A_NAME = frozenset('\\/:*?"<>|\x00')

_INVALID_HANDLE = wintypes.HANDLE(-1).value


class _FileInfo(ctypes.Structure):
    """``BY_HANDLE_FILE_INFORMATION``."""

    _fields_ = [
        ("attributes", wintypes.DWORD),
        ("creation", wintypes.FILETIME),
        ("access", wintypes.FILETIME),
        ("write", wintypes.FILETIME),
        ("volume", wintypes.DWORD),
        ("size_high", wintypes.DWORD),
        ("size_low", wintypes.DWORD),
        ("links", wintypes.DWORD),
        ("index_high", wintypes.DWORD),
        ("index_low", wintypes.DWORD),
    ]


class _Disposition(ctypes.Structure):
    """``FILE_DISPOSITION_INFO``."""

    _fields_ = [("delete_file", wintypes.BOOLEAN)]


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_CreateFileW = _kernel32.CreateFileW
_CreateFileW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.LPVOID,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.HANDLE,
]
_CreateFileW.restype = wintypes.HANDLE

_CreateDirectoryW = _kernel32.CreateDirectoryW
_CreateDirectoryW.argtypes = [wintypes.LPCWSTR, wintypes.LPVOID]
_CreateDirectoryW.restype = wintypes.BOOL

_CloseHandle = _kernel32.CloseHandle
_CloseHandle.argtypes = [wintypes.HANDLE]
_CloseHandle.restype = wintypes.BOOL

_GetFileInformationByHandle = _kernel32.GetFileInformationByHandle
_GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.POINTER(_FileInfo)]
_GetFileInformationByHandle.restype = wintypes.BOOL

_GetFinalPathNameByHandleW = _kernel32.GetFinalPathNameByHandleW
_GetFinalPathNameByHandleW.argtypes = [
    wintypes.HANDLE,
    wintypes.LPWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
]
_GetFinalPathNameByHandleW.restype = wintypes.DWORD

_GetFileType = _kernel32.GetFileType
_GetFileType.argtypes = [wintypes.HANDLE]
_GetFileType.restype = wintypes.DWORD

_GetDriveTypeW = _kernel32.GetDriveTypeW
_GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
_GetDriveTypeW.restype = wintypes.UINT

_SetFileInformationByHandle = _kernel32.SetFileInformationByHandle
_SetFileInformationByHandle.argtypes = [
    wintypes.HANDLE,
    ctypes.c_int,
    wintypes.LPVOID,
    wintypes.DWORD,
]
_SetFileInformationByHandle.restype = wintypes.BOOL


def _error() -> OSError:
    """The last Win32 error as an ``OSError`` (``winerror`` set; the subclass follows errno)."""
    return ctypes.WinError(ctypes.get_last_error())


def _create(
    path: str,
    access: int,
    disposition: int,
    flags: int,
    share: int = FILE_SHARE_READ | FILE_SHARE_WRITE,
) -> int:
    """``CreateFileW``; ``share`` never includes delete. Raises ``OSError``."""
    handle = _CreateFileW(path, access, share, None, disposition, flags, None)
    if handle is None or handle == _INVALID_HANDLE:
        raise _error()
    return int(handle)


def _close(handle: int) -> None:
    _CloseHandle(handle)


def _info(handle: int) -> _FileInfo:
    info = _FileInfo()
    if not _GetFileInformationByHandle(handle, ctypes.byref(info)):
        raise _error()
    return info


def final_path(handle: int) -> str:
    """The handle's normalized final path, with the ``\\\\?\\`` prefix."""
    buffer = ctypes.create_unicode_buffer(_MAX_PATH_CHARS)
    length = int(_GetFinalPathNameByHandleW(handle, buffer, _MAX_PATH_CHARS, 0))
    if length == 0:
        raise _error()
    if length >= _MAX_PATH_CHARS:
        raise OSError("final path too long")
    return buffer.value


def plain_path(final: str) -> str:
    """``final`` without the ``\\\\?\\`` prefix, as ``Path.resolve`` shows it."""
    if final.startswith("\\\\?\\UNC\\"):
        return "\\\\" + final[len("\\\\?\\UNC\\") :]
    if final.startswith("\\\\?\\"):
        return final[len("\\\\?\\") :]
    return final


def join(folder: str, name: str) -> str:
    """``folder`` and ``name`` with one separator, also when ``folder`` is a drive root."""
    return folder.rstrip("\\") + "\\" + name


def remote(path: str) -> bool:
    """True for a network path: a UNC path, or a drive letter Windows maps to a network share.

    Share modes are enforced by the server there, and an SMB server need not keep them, so the
    walk cannot rely on them. ``path`` is a plain path (no ``\\\\?\\`` prefix).
    """
    if path.startswith(("\\\\", "//")):
        return True
    drive, _ = os.path.splitdrive(path)
    return len(drive) == 2 and int(_GetDriveTypeW(drive + "\\")) == DRIVE_REMOTE


def same_path(a: str, b: str) -> bool:
    """True when ``a`` and ``b`` name the same path, ignoring case as NTFS does by default."""
    return os.path.normcase(a) == os.path.normcase(b)


def valid_name(name: str) -> bool:
    """True for a single component the walk may open: no separator, stream, or dot name."""
    return (
        bool(name)
        and name not in (".", "..")
        and not name.endswith((".", " "))
        and not (_NOT_IN_A_NAME & set(name))
    )


class Unavailable(Exception):
    """The folder walk refused; ``reason`` is one of the store's ``TargetUnavailable`` codes."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class Folder:
    """Handles held on the root and each folder below it, down to the target folder."""

    def __init__(self) -> None:
        self._handles: list[int] = []
        #: The held target folder's final path.
        self.path = ""

    @classmethod
    def open(cls, root: Path, parts: Sequence[str], *, create: bool) -> Folder:
        """Walk ``root/parts`` (module docstring); raises :class:`Unavailable`.

        Reasons: ``missing``, ``root_unreachable``, ``remote_root`` (a network share: its
        server, not this machine, keeps the share modes), ``link``, ``not_a_folder``, ``moved``,
        ``not_writable`` (also for a folder someone holds open for delete).
        """
        folder = cls()
        try:
            folder._walk(root, parts, create=create)
        except BaseException:
            folder.close()
            raise
        return folder

    def _walk(self, root: Path, parts: Sequence[str], *, create: bool) -> None:
        flags = FILE_FLAG_BACKUP_SEMANTICS
        try:
            handle = _create(str(root), GENERIC_READ, OPEN_EXISTING, flags)
        except OSError as exc:
            reason = "missing" if exc.winerror in _MISSING else "root_unreachable"
            raise Unavailable(reason) from None
        self._handles.append(handle)
        try:
            if not _info(handle).attributes & FILE_ATTRIBUTE_DIRECTORY:
                raise Unavailable("root_unreachable")
            self.path = final_path(handle)
        except OSError:
            raise Unavailable("root_unreachable") from None
        if remote(plain_path(self.path)):
            raise Unavailable("remote_root")
        for part in parts:
            if not valid_name(part):
                raise Unavailable("not_a_folder")
            child = join(self.path, part)
            if (
                create
                and not _CreateDirectoryW(child, None)
                and ctypes.get_last_error() != ERROR_ALREADY_EXISTS
            ):
                raise Unavailable("not_writable")
            try:
                handle = _create(
                    child, GENERIC_READ, OPEN_EXISTING, flags | FILE_FLAG_OPEN_REPARSE_POINT
                )
            except OSError as exc:
                reason = "missing" if exc.winerror in _MISSING else "not_writable"
                raise Unavailable(reason) from None
            self._handles.append(handle)
            try:
                attributes = _info(handle).attributes
                if attributes & FILE_ATTRIBUTE_REPARSE_POINT:
                    raise Unavailable("link")
                if not attributes & FILE_ATTRIBUTE_DIRECTORY:
                    raise Unavailable("not_a_folder")
                now = final_path(handle)
            except OSError:
                raise Unavailable("not_writable") from None
            if not same_path(now, child):
                raise Unavailable("moved")
            self.path = now

    def still_in_place(self) -> bool:
        """True when the held target folder still has the final path the walk found."""
        try:
            return bool(self._handles) and same_path(final_path(self._handles[-1]), self.path)
        except OSError:
            return False

    def holds(self, file: File, name: str) -> bool:
        """True when ``file`` is ``name`` directly in this folder, and the folder is in place."""
        try:
            now = final_path(file.handle)
        except OSError:
            return False
        return same_path(now, join(self.path, name)) and self.still_in_place()

    def create_file(self, name: str) -> File:
        """Create ``name`` exclusively; raises ``FileExistsError`` when the name is taken."""
        if not valid_name(name):
            raise OSError("invalid file name")
        path = join(self.path, name)
        try:
            handle = _create(
                path,
                GENERIC_WRITE | DELETE,
                CREATE_NEW,
                FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OPEN_REPARSE_POINT,
                share=FILE_SHARE_READ,
            )
        except PermissionError:
            # CREATE_NEW on a folder or junction answers "access denied", not "exists": only
            # the next name is tried, nothing is opened.
            if os.path.lexists(path):
                raise FileExistsError(name) from None
            raise
        return File(handle, os.O_WRONLY, created=True)

    def open_file(self, name: str) -> File:
        """Open ``name`` to hash and delete it, not following a link; nobody may write it meanwhile.

        Raises ``FileNotFoundError`` when it is gone.
        """
        if not valid_name(name):
            raise OSError("invalid file name")
        handle = _create(
            join(self.path, name),
            GENERIC_READ | DELETE,
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
            share=FILE_SHARE_READ,
        )
        return File(handle, os.O_RDONLY, created=False)

    def close(self) -> None:
        while self._handles:
            _close(self._handles.pop())

    def __enter__(self) -> Folder:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()


class File:
    """An open file: a C runtime descriptor that owns the Windows handle."""

    def __init__(self, handle: int, flags: int, *, created: bool) -> None:
        self.handle = handle
        try:
            self.fd = msvcrt.open_osfhandle(handle, flags | os.O_BINARY)
        except BaseException:
            if created:
                _set_delete(handle)
            _close(handle)
            raise

    def is_regular(self) -> bool:
        """True for a regular file on disk: no reparse point, folder, pipe, or device."""
        attributes = _info(self.handle).attributes
        return (
            not attributes & (FILE_ATTRIBUTE_REPARSE_POINT | FILE_ATTRIBUTE_DIRECTORY)
            and int(_GetFileType(self.handle)) == FILE_TYPE_DISK
        )

    def writer(self) -> BinaryIO:
        """A buffered writer on the descriptor; closing it leaves the descriptor open."""
        return io.BufferedWriter(io.FileIO(self.fd, "wb", closefd=False))

    def reader(self) -> BinaryIO:
        """A buffered reader on the descriptor; closing it leaves the descriptor open."""
        return io.BufferedReader(io.FileIO(self.fd, "rb", closefd=False))

    def delete(self) -> None:
        """Mark the file for deletion through the handle; it goes when the handle closes."""
        _set_delete(self.handle)

    def close(self) -> None:
        os.close(self.fd)

    def __enter__(self) -> File:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()


def _set_delete(handle: int) -> None:
    disposition = _Disposition(True)
    if not _SetFileInformationByHandle(
        handle,
        FILE_DISPOSITION_INFO_CLASS,
        ctypes.byref(disposition),
        ctypes.sizeof(disposition),
    ):
        raise _error()
