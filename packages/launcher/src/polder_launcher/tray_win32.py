"""The Windows tray icon: ``Shell_NotifyIconW`` and a hidden window, through ``ctypes`` (#236).

Run it with ``pythonw.exe -I -m polder_launcher.tray_win32`` (``polder tray`` does), so no
console window opens. Everything it shows comes from :mod:`polder_launcher.tray`; this module only
draws views and passes menu choices on.

- One tray per user and installation: a named mutex keyed by the run file's path.
- A worker thread polls the status every few seconds and posts the new view to the window; menu
  actions run in their own threads, so the icon never hangs on a slow supervisor.
- The tray outlives a stopped Polder and then offers Start. Quit asks whether Polder stops too.
- A hidden top-level window (not a message-only one) hears ``TaskbarCreated``, so the icon comes
  back after Explorer restarts.
- The icon starts from the uploaded logo when there is one (:class:`tray.LogoWatch`, checked at
  most once a minute by the worker), else from ``polder.ico``. The process is DPI-aware, so
  Windows does not stretch a 16-pixel icon on a high-DPI screen.
- "Use this folder for the shortcut and autostart" is enabled when the Start menu shortcut or
  the Run value still starts an older install folder (:func:`tray.other_folders`, read only).
  The worker looks at each poll and keeps the answer under the lock; opening the menu reads no
  file. Choosing the item points both here and wakes the worker to look again (#453).
- Notifications (#412) are balloons of the same icon (``NIF_INFO``), which Windows 10 and later
  show as its own notifications. :class:`tray.EventWatch` decides which; the worker queues them
  and the window thread shows them.
"""

from __future__ import annotations

import sys

if sys.platform != "win32":  # pragma: no cover - imported only on Windows
    raise ImportError("the Polder tray runs only on Windows")

import contextlib
import ctypes
import hashlib
import threading
import winreg
from ctypes import wintypes
from pathlib import Path

from polder_launcher import tray
from polder_launcher.client import find_supervisor
from polder_launcher.layout import Installation, LauncherError, load_installation
from polder_launcher.shortcut import ICON_NAME

user32 = ctypes.WinDLL("user32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(
    LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
)

WM_DESTROY, WM_CLOSE, WM_COMMAND, WM_NULL = 0x0002, 0x0010, 0x0111, 0x0000
WM_LBUTTONDBLCLK, WM_RBUTTONUP, WM_CONTEXTMENU = 0x0203, 0x0205, 0x007B
WM_APP = 0x8000
WM_TRAY = WM_APP + 1  # the icon's callback message
WM_VIEW = WM_APP + 2  # the worker has a new view
WM_LOGO = WM_APP + 3  # the worker found another logo (or none any more)
WM_NOTICE = WM_APP + 4  # the worker queued a notification
NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 0x1, 0x2, 0x4, 0x10
NIIF_WARNING, NIIF_RESPECT_QUIET_TIME = 0x2, 0x80
MF_STRING, MF_GRAYED, MF_CHECKED, MF_SEPARATOR = 0x0, 0x1, 0x8, 0x800
TPM_RIGHTBUTTON, TPM_RETURNCMD, TPM_NONOTIFY = 0x2, 0x100, 0x80
MB_YESNOCANCEL, MB_ICONQUESTION, IDYES, IDNO = 0x3, 0x20, 6, 7
MB_ICONERROR, MB_ICONINFORMATION = 0x10, 0x40
IMAGE_ICON, LR_LOADFROMFILE, DI_NORMAL = 1, 0x10, 0x3
ERROR_ALREADY_EXISTS = 183
SM_CXSMICON = 49
#: ``DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2``, a pseudo handle.
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
ICON_ID = 1


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", ctypes.c_byte * 16),
        ("hBalloonIcon", wintypes.HICON),
    ]


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class ICONINFO(ctypes.Structure):
    _fields_ = [
        ("fIcon", wintypes.BOOL),
        ("xHotspot", wintypes.DWORD),
        ("yHotspot", wintypes.DWORD),
        ("hbmMask", wintypes.HBITMAP),
        ("hbmColor", wintypes.HBITMAP),
    ]


def _sig(fn: ctypes._CFuncPtr, res: object, *args: object) -> None:  # type: ignore[name-defined]
    fn.restype = res
    fn.argtypes = list(args)


H, P, U, N = wintypes.HANDLE, ctypes.c_void_p, wintypes.UINT, ctypes.c_int
_sig(user32.DefWindowProcW, LRESULT, wintypes.HWND, U, wintypes.WPARAM, wintypes.LPARAM)
_sig(user32.RegisterClassExW, wintypes.ATOM, ctypes.POINTER(WNDCLASSEXW))
_sig(user32.CreateWindowExW, wintypes.HWND, wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
     wintypes.DWORD, N, N, N, N, wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, P)  # fmt: skip
_sig(user32.DestroyWindow, wintypes.BOOL, wintypes.HWND)
_sig(user32.PostMessageW, wintypes.BOOL, wintypes.HWND, U, wintypes.WPARAM, wintypes.LPARAM)
_sig(user32.GetMessageW, wintypes.BOOL, ctypes.POINTER(wintypes.MSG), wintypes.HWND, U, U)
_sig(user32.TranslateMessage, wintypes.BOOL, ctypes.POINTER(wintypes.MSG))
_sig(user32.DispatchMessageW, LRESULT, ctypes.POINTER(wintypes.MSG))
_sig(user32.PostQuitMessage, None, N)
_sig(user32.RegisterWindowMessageW, U, wintypes.LPCWSTR)
_sig(user32.CreatePopupMenu, wintypes.HMENU)
_sig(user32.AppendMenuW, wintypes.BOOL, wintypes.HMENU, U, ctypes.c_size_t, wintypes.LPCWSTR)
_sig(user32.TrackPopupMenu, wintypes.BOOL, wintypes.HMENU, U, N, N, N, wintypes.HWND, P)
_sig(user32.DestroyMenu, wintypes.BOOL, wintypes.HMENU)
_sig(user32.SetForegroundWindow, wintypes.BOOL, wintypes.HWND)
_sig(user32.GetCursorPos, wintypes.BOOL, ctypes.POINTER(wintypes.POINT))
_sig(user32.MessageBoxW, N, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, U)
_sig(user32.LoadImageW, H, wintypes.HINSTANCE, wintypes.LPCWSTR, U, N, N, U)
_sig(user32.DrawIconEx, wintypes.BOOL, wintypes.HDC, N, N, wintypes.HICON, N, N, U,
     wintypes.HBRUSH, U)  # fmt: skip
_sig(user32.CreateIconIndirect, wintypes.HICON, ctypes.POINTER(ICONINFO))
_sig(user32.DestroyIcon, wintypes.BOOL, wintypes.HICON)
_sig(user32.GetSystemMetrics, N, N)
_sig(shell32.Shell_NotifyIconW, wintypes.BOOL, wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW))
_sig(gdi32.CreateCompatibleDC, wintypes.HDC, wintypes.HDC)
_sig(gdi32.DeleteDC, wintypes.BOOL, wintypes.HDC)
_sig(gdi32.CreateDIBSection, wintypes.HBITMAP, wintypes.HDC, ctypes.POINTER(BITMAPINFOHEADER), U,
     ctypes.POINTER(P), H, wintypes.DWORD)  # fmt: skip
_sig(gdi32.CreateBitmap, wintypes.HBITMAP, N, N, U, U, P)
_sig(gdi32.SelectObject, H, wintypes.HDC, H)
_sig(gdi32.DeleteObject, wintypes.BOOL, H)
_sig(kernel32.CreateMutexW, H, P, wintypes.BOOL, wintypes.LPCWSTR)
_sig(kernel32.GetModuleHandleW, wintypes.HMODULE, wintypes.LPCWSTR)


def mutex_name(installation: Installation) -> str:
    """One tray per user session and installation (keyed by its run file)."""
    key = str(installation.run_file).lower().encode("utf-8")
    return "Local\\PolderTray-" + hashlib.sha256(key).hexdigest()[:16]


def _dib(size: int) -> tuple[int, int]:
    """A top-down 32-bit DIB section of ``size`` x ``size``: (bitmap, pointer to its pixels)."""
    header = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), size, -size, 1, 32, 0)
    bits = ctypes.c_void_p()
    bitmap = gdi32.CreateDIBSection(None, ctypes.byref(header), 0, ctypes.byref(bits), None, 0)
    if not bitmap or not bits.value:
        raise OSError("CreateDIBSection failed")
    return bitmap, bits.value


def dpi_aware() -> None:
    """Make this process DPI-aware before any window exists.

    Otherwise Windows draws the icon at 96 DPI and stretches it on a high-DPI screen, which
    blurs it. Per-monitor (v2) where Windows has it (10, version 1703 and later), else the
    older system-wide switch. A process that is DPI-aware already (by its manifest) keeps that.
    """
    try:
        set_context = user32.SetProcessDpiAwarenessContext
    except AttributeError:  # older Windows
        set_context = None
    if set_context is not None:
        _sig(set_context, wintypes.BOOL, H)
        if set_context(H(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)):
            return
    with contextlib.suppress(AttributeError):
        user32.SetProcessDPIAware()


def icon_pixels(path: Path, size: int) -> bytearray | None:
    """An ``.ico`` file drawn at ``size`` x ``size`` as BGRA pixels; None when Windows cannot
    load it or it draws nothing."""
    icon = user32.LoadImageW(None, str(path), IMAGE_ICON, size, size, LR_LOADFROMFILE)
    if not icon:
        return None
    try:
        bitmap, bits = _dib(size)
    except OSError:
        user32.DestroyIcon(icon)
        return None
    dc = gdi32.CreateCompatibleDC(None)
    old = gdi32.SelectObject(dc, bitmap)
    try:
        user32.DrawIconEx(dc, 0, 0, icon, size, size, 0, None, DI_NORMAL)
        pixels = bytearray(ctypes.string_at(bits, size * size * 4))
    finally:
        gdi32.SelectObject(dc, old)
        gdi32.DeleteDC(dc)
        gdi32.DeleteObject(bitmap)
        user32.DestroyIcon(icon)
    return pixels if any(pixels[3::4]) else None


def base_pixels(installation: Installation, size: int, logo: Path | None = None) -> bytearray:
    """The uploaded logo's icon (``logo``), else the bundle's ``polder.ico``, as BGRA pixels;
    the plain mark when neither can be drawn."""
    for path in (logo, installation.root / ICON_NAME):
        if path is not None and path.is_file():
            pixels = icon_pixels(path, size)
            if pixels is not None:
                return pixels
    return tray.default_mark(size)


def make_icon(pixels: bytearray, size: int) -> int:
    """An HICON from BGRA pixels with their alpha channel."""
    color, bits = _dib(size)
    ctypes.memmove(bits, bytes(pixels), len(pixels))
    mask = gdi32.CreateBitmap(size, size, 1, 1, None)
    try:
        info = ICONINFO(True, 0, 0, mask, color)
        icon = user32.CreateIconIndirect(ctypes.byref(info))
    finally:
        gdi32.DeleteObject(mask)
        gdi32.DeleteObject(color)
    if not icon:
        raise OSError("CreateIconIndirect failed")
    return int(icon)


class WinRegistry:
    """The tray's value under the user's ``Run`` key (HKEY_CURRENT_USER only)."""

    def get(self) -> str | None:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, tray.RUN_KEY) as key:
                value, _kind = winreg.QueryValueEx(key, tray.RUN_VALUE)
        except OSError:
            return None
        return str(value)

    def set(self, command: str) -> None:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, tray.RUN_KEY) as key:
            winreg.SetValueEx(key, tray.RUN_VALUE, 0, winreg.REG_SZ, command)

    def delete(self) -> None:
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, tray.RUN_KEY, 0, winreg.KEY_SET_VALUE
            ) as k:
                winreg.DeleteValue(k, tray.RUN_VALUE)
        except FileNotFoundError:
            pass


class TrayApp:
    """The hidden window, the icon, the menu, and the polling thread."""

    def __init__(self, installation: Installation) -> None:
        self.installation = installation
        self.actions = tray.TrayActions(installation)
        self.autostart = tray.Autostart(WinRegistry(), installation)
        self.view = tray.TrayView(tray.TrayState.STOPPED)
        #: Whether "Use this folder for the shortcut and autostart" has something to do; the
        #: worker sets it, the window thread reads it, both under ``self.lock``.
        self.offered = False
        self.settings = tray.TraySettings.load(tray.settings_path(installation))
        self.events = tray.EventWatch()  # the worker's only
        self.notices: list[tray.Notice] = []  # to show, under self.lock
        self.size = max(16, user32.GetSystemMetrics(SM_CXSMICON))
        self.logo = tray.LogoWatch(installation.data_dir)
        self.logo.check()
        self.logo_icon = self.logo.current  # what the window thread draws; under self.lock
        self.base = base_pixels(installation, self.size, self.logo_icon)
        self.icons: dict[tray.TrayState, int] = {}
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.done = threading.Event()
        self.hwnd: int = 0
        self._proc = WNDPROC(self._wndproc)  # keep a reference: Windows calls it
        self.taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")

    def icon(self, state: tray.TrayState) -> int:
        if state not in self.icons:
            self.icons[state] = make_icon(tray.decorate(self.base, self.size, state), self.size)
        return self.icons[state]

    def _notify(self, message: int) -> bool:
        data = NOTIFYICONDATAW()
        data.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        data.hWnd = self.hwnd
        data.uID = ICON_ID
        data.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        data.uCallbackMessage = WM_TRAY
        with self.lock:
            view = self.view
        data.hIcon = self.icon(view.state)
        data.szTip = view.tooltip
        return bool(shell32.Shell_NotifyIconW(message, ctypes.byref(data)))

    def _show_notices(self) -> None:
        """Show the queued notifications (window thread only); none while they are off."""
        with self.lock:
            notices, self.notices = self.notices, []
        if not self.settings.notifications:
            return
        for notice in notices:
            data = NOTIFYICONDATAW()
            data.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            data.hWnd = self.hwnd
            data.uID = ICON_ID
            data.uFlags = NIF_INFO
            data.szInfoTitle = notice.title
            data.szInfo = notice.text
            data.dwInfoFlags = NIIF_WARNING | NIIF_RESPECT_QUIET_TIME
            shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(data))

    def _poll_loop(self) -> None:
        while not self.done.is_set():
            try:
                view = tray.poll(self.installation, find_supervisor, self.events)
            except Exception as exc:  # one bad poll must not freeze the icon
                view = tray.TrayView(
                    tray.TrayState.PROBLEM,
                    f"cannot read the status: {type(exc).__name__}",
                    "",
                    frozenset(
                        {
                            tray.Action.LOGS,
                            tray.Action.DOCTOR,
                            tray.Action.DIAGNOSTICS,
                            tray.Action.QUIT,
                        }
                    ),
                )
            # Off the window thread: the shortcut file, the Run value, the old folder's marker.
            try:
                found = tray.other_folders(self.installation, lambda: self.autostart.registry)
                offered = bool(found)
            except Exception:  # the item is extra; the poll goes on
                offered = False
            with self.lock:
                changed = view != self.view
                self.view = view
                self.offered = offered
                self.notices += self.events.take()
                notify = bool(self.notices)
            if changed:
                user32.PostMessageW(self.hwnd, WM_VIEW, 0, 0)
            if notify:
                user32.PostMessageW(self.hwnd, WM_NOTICE, 0, 0)
            if self.logo.check():  # at most once a minute; never raises
                with self.lock:
                    self.logo_icon = self.logo.current
                user32.PostMessageW(self.hwnd, WM_LOGO, 0, 0)
            self.wake.wait(tray.POLL_EVERY_S)
            self.wake.clear()

    def _new_logo(self) -> None:
        """Redraw the icons from the logo the worker found (window thread only)."""
        with self.lock:
            path = self.logo_icon
        old, self.icons = self.icons, {}
        self.base = base_pixels(self.installation, self.size, path)
        if not self._notify(NIM_MODIFY):
            self._notify(NIM_ADD)
        for icon in old.values():  # the shell keeps its own copy of the icon it shows
            user32.DestroyIcon(icon)

    def _in_background(self, action: tray.Action, view: tray.TrayView) -> None:
        def work() -> None:
            with contextlib.suppress(OSError):
                self.actions.run(action, view)
            self.wake.set()

        threading.Thread(target=work, daemon=True).start()

    def _menu(self) -> None:
        with self.lock:
            view = self.view
            offered = self.offered  # the worker's last look; no file is read here
        items = tray.menu("win32")
        menu = user32.CreatePopupMenu()
        user32.AppendMenuW(menu, MF_STRING | MF_GRAYED, 0, view.tooltip)
        user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
        for number, action in enumerate(items, start=1):
            if action is None:
                user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
                continue
            enabled = offered if action is tray.Action.USE_THIS_FOLDER else action in view.enabled
            enabled = enabled or action is tray.Action.NOTIFICATIONS
            flags = MF_STRING if enabled else MF_STRING | MF_GRAYED
            if action is tray.Action.AUTOSTART and self.autostart.enabled():
                flags |= MF_CHECKED
            if action is tray.Action.NOTIFICATIONS and self.settings.notifications:
                flags |= MF_CHECKED
            user32.AppendMenuW(menu, flags, number, action.value)
        point = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(point))
        user32.SetForegroundWindow(self.hwnd)
        flags = TPM_RIGHTBUTTON | TPM_RETURNCMD | TPM_NONOTIFY
        chosen = user32.TrackPopupMenu(menu, flags, point.x, point.y, 0, self.hwnd, None)
        user32.PostMessageW(self.hwnd, WM_NULL, 0, 0)
        user32.DestroyMenu(menu)
        if chosen:
            self._choose(items[chosen - 1], view)

    def _choose(self, action: tray.Action | None, view: tray.TrayView) -> None:
        if action is None:
            return
        if action is tray.Action.AUTOSTART:
            self.autostart.toggle()
        elif action is tray.Action.NOTIFICATIONS:
            try:
                self.settings.toggle()
            except OSError as exc:  # say it; the setting stays as it was
                text = f"Polder could not save the setting for notifications:\n\n{exc}"
                user32.MessageBoxW(self.hwnd, text, tray.PRODUCT, MB_ICONERROR)
        elif action is tray.Action.USE_THIS_FOLDER:
            self._use_this_folder()
        elif action is tray.Action.QUIT:
            self._quit(view)
        else:
            self._in_background(action, view)

    def _use_this_folder(self) -> None:
        """Point the shortcut and the autostart here, as the user chose; say how it went."""
        try:
            moved = tray.use_this_folder(self.installation, self.autostart.registry, "win32")
        except Exception as exc:  # say it; the icon keeps running
            text = f"Polder could not use this folder for the shortcut and autostart:\n\n{exc}"
            user32.MessageBoxW(self.hwnd, text, tray.PRODUCT, MB_ICONERROR)
            return
        finally:
            self.wake.set()  # the worker looks again, so the item reflects what is left
        text = tray.moved_text(moved, self.installation.root)
        user32.MessageBoxW(self.hwnd, text, tray.PRODUCT, MB_ICONINFORMATION)

    def _quit(self, view: tray.TrayView) -> None:
        if view.state is not tray.TrayState.STOPPED:
            answer = user32.MessageBoxW(
                self.hwnd,
                "Stop Polder as well?\n\nYes: stop Polder and close this icon.\n"
                "No: close only this icon; Polder keeps running.",
                tray.PRODUCT,
                MB_YESNOCANCEL | MB_ICONQUESTION,
            )
            if answer == IDYES:
                self.actions.run(tray.Action.STOP, view)
            elif answer != IDNO:
                return
        user32.DestroyWindow(self.hwnd)

    def _wndproc(self, hwnd: int, message: int, wparam: int, lparam: int) -> int:
        if message == WM_TRAY:
            event = lparam & 0xFFFF
            if event in (WM_RBUTTONUP, WM_CONTEXTMENU):
                self._menu()
            elif event == WM_LBUTTONDBLCLK:
                with self.lock:
                    view = self.view
                if tray.Action.OPEN in view.enabled:
                    self._in_background(tray.Action.OPEN, view)
                else:
                    self._menu()
            return 0
        if message == WM_VIEW:
            if not self._notify(NIM_MODIFY):
                self._notify(NIM_ADD)  # the icon was gone (Explorer busy or restarted)
            return 0
        if message == WM_NOTICE:
            self._show_notices()
            return 0
        if message == WM_LOGO:
            self._new_logo()
            return 0
        if message == self.taskbar_created and self.taskbar_created:
            self._notify(NIM_ADD)
            return 0
        if message == WM_CLOSE:
            user32.DestroyWindow(hwnd)
            return 0
        if message == WM_DESTROY:
            self.done.set()
            self.wake.set()
            self._notify(NIM_DELETE)
            user32.PostQuitMessage(0)
            return 0
        return int(user32.DefWindowProcW(hwnd, message, wparam, lparam))

    def run(self) -> int:
        instance = kernel32.GetModuleHandleW(None)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._proc
        wc.hInstance = instance
        wc.lpszClassName = "PolderTrayWindow"
        if not user32.RegisterClassExW(ctypes.byref(wc)):
            raise ctypes.WinError(ctypes.get_last_error())
        self.hwnd = user32.CreateWindowExW(
            0, wc.lpszClassName, tray.PRODUCT, 0, 0, 0, 0, 0, None, None, instance, None
        )
        if not self.hwnd:
            raise ctypes.WinError(ctypes.get_last_error())
        self._notify(NIM_ADD)
        threading.Thread(target=self._poll_loop, daemon=True).start()
        message = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(message))
            user32.DispatchMessageW(ctypes.byref(message))
        for icon in self.icons.values():
            user32.DestroyIcon(icon)
        return 0


def main() -> int:
    """Start the tray unless one already runs for this installation; 0 either way."""
    dpi_aware()
    try:
        installation = load_installation()
    except LauncherError as exc:
        user32.MessageBoxW(None, f"Polder cannot show its icon: {exc}", tray.PRODUCT, 0x10)
        return 1
    mutex = kernel32.CreateMutexW(None, False, mutex_name(installation))
    if not mutex or ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        return 0  # one tray is enough; the mutex is released when that process ends
    return TrayApp(installation).run()


if __name__ == "__main__":
    raise SystemExit(main())
