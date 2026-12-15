"""Write ``Polder.lnk`` in this process through the Shell's ``IShellLinkW`` COM object (#453).

:mod:`polder_launcher.shortcut` imports this module only on Windows, when it writes a shortcut.
It creates the ``ShellLink`` object in process (``CoCreateInstance`` with
``CLSCTX_INPROC_SERVER``), sets the target, working folder, description, and icon, and saves the
file through ``IPersistFile``: the same object Explorer uses, reached through ``ctypes``, without
starting another program. Every ``HRESULT`` is checked; a failure raises
:class:`~polder_launcher.layout.LauncherError` with the code in hex.

The method numbers are the slots in the interfaces' vtables, in the order ``ShObjIdl_core.h`` and
``ObjIdl.h`` of the Windows SDK declare the methods:

- ``IUnknown``: ``QueryInterface`` 0, ``AddRef`` 1, ``Release`` 2.
- ``IShellLinkW``: ``GetPath`` 3, ``GetIDList`` 4, ``SetIDList`` 5, ``GetDescription`` 6,
  ``SetDescription`` 7, ``GetWorkingDirectory`` 8, ``SetWorkingDirectory`` 9, ``GetArguments`` 10,
  ``SetArguments`` 11, ``GetHotkey`` 12, ``SetHotkey`` 13, ``GetShowCmd`` 14, ``SetShowCmd`` 15,
  ``GetIconLocation`` 16, ``SetIconLocation`` 17, ``SetRelativePath`` 18, ``Resolve`` 19,
  ``SetPath`` 20.
- ``IPersistFile`` (after ``IPersist::GetClassID`` 3): ``IsDirty`` 4, ``Load`` 5, ``Save`` 6,
  ``SaveCompleted`` 7, ``GetCurFile`` 8.
"""

from __future__ import annotations

import sys

if sys.platform != "win32":  # pragma: no cover - imported only on Windows
    raise ImportError("the Start menu shortcut is written only on Windows")

import ctypes
import uuid
from collections.abc import Callable
from ctypes import wintypes
from typing import Any

from polder_launcher.layout import LauncherError
from polder_launcher.shortcut import Shortcut

ole32 = ctypes.WinDLL("ole32", use_last_error=True)

HRESULT = ctypes.c_long
COINIT_APARTMENTTHREADED = 0x2
CLSCTX_INPROC_SERVER = 0x1
S_OK, S_FALSE = 0, 1
#: COM runs on this thread already, in the other apartment: use it, and leave it initialized.
RPC_E_CHANGED_MODE = 0x80010106

# IUnknown
QUERY_INTERFACE, RELEASE = 0, 2
# IShellLinkW
SET_DESCRIPTION, SET_WORKING_DIRECTORY, SET_ICON_LOCATION, SET_PATH = 7, 9, 17, 20
# IPersistFile
SAVE = 6


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _guid(text: str) -> GUID:
    return GUID.from_buffer_copy(uuid.UUID(text).bytes_le)


CLSID_SHELL_LINK = _guid("00021401-0000-0000-C000-000000000046")
IID_ISHELL_LINK_W = _guid("000214F9-0000-0000-C000-000000000046")
IID_IPERSIST_FILE = _guid("0000010B-0000-0000-C000-000000000046")

ole32.CoInitializeEx.restype = HRESULT
ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
ole32.CoUninitialize.restype = None
ole32.CoUninitialize.argtypes = []
ole32.CoCreateInstance.restype = HRESULT
ole32.CoCreateInstance.argtypes = [
    ctypes.POINTER(GUID),
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(GUID),
    ctypes.POINTER(ctypes.c_void_p),
]


def _hex(code: int) -> str:
    return f"0x{code & 0xFFFFFFFF:08X}"


def _check(code: int, what: str) -> None:
    if code < 0:
        raise LauncherError(f"the Start menu shortcut could not be written: {what} ({_hex(code)})")


def _method(obj: ctypes.c_void_p, index: int, restype: Any, *argtypes: Any) -> Callable[..., Any]:
    """Method ``index`` of the COM object ``obj``, bound to ``obj``."""
    vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    prototype = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    function = prototype(vtable[index])
    return lambda *args: function(obj, *args)


def _release(obj: ctypes.c_void_p) -> None:
    if obj.value:
        _method(obj, RELEASE, ctypes.c_ulong)()


def _save(link: ctypes.c_void_p, shortcut: Shortcut) -> None:
    """Set the shortcut's fields on ``link`` (an ``IShellLinkW``) and save it to its path."""
    _check(_method(link, SET_PATH, HRESULT, wintypes.LPCWSTR)(str(shortcut.target)), "SetPath")
    set_dir = _method(link, SET_WORKING_DIRECTORY, HRESULT, wintypes.LPCWSTR)
    _check(set_dir(str(shortcut.working_dir)), "SetWorkingDirectory")
    set_description = _method(link, SET_DESCRIPTION, HRESULT, wintypes.LPCWSTR)
    _check(set_description(shortcut.description), "SetDescription")
    if shortcut.icon is not None:
        set_icon = _method(link, SET_ICON_LOCATION, HRESULT, wintypes.LPCWSTR, ctypes.c_int)
        _check(set_icon(str(shortcut.icon), 0), "SetIconLocation")
    persist = ctypes.c_void_p()
    query = _method(
        link, QUERY_INTERFACE, HRESULT, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)
    )
    _check(query(ctypes.byref(IID_IPERSIST_FILE), ctypes.byref(persist)), "IPersistFile")
    try:
        save = _method(persist, SAVE, HRESULT, wintypes.LPCWSTR, wintypes.BOOL)
        _check(save(str(shortcut.path), True), "Save")
    finally:
        _release(persist)


def write_shortcut(shortcut: Shortcut) -> None:
    """Write ``shortcut`` to ``shortcut.path`` (replacing a file there) with ``IShellLinkW``.

    Raises:
        LauncherError: a COM call failed; the message names it and its ``HRESULT``.
    """
    started = ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED)
    if started < 0 and started & 0xFFFFFFFF != RPC_E_CHANGED_MODE:
        _check(started, "CoInitializeEx")
    try:
        link = ctypes.c_void_p()
        created = ole32.CoCreateInstance(
            ctypes.byref(CLSID_SHELL_LINK),
            None,
            CLSCTX_INPROC_SERVER,
            ctypes.byref(IID_ISHELL_LINK_W),
            ctypes.byref(link),
        )
        _check(created, "CoCreateInstance(ShellLink)")
        try:
            _save(link, shortcut)
        finally:
            _release(link)
    finally:
        if started in (S_OK, S_FALSE):  # each successful CoInitializeEx needs its CoUninitialize
            ole32.CoUninitialize()
