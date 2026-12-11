"""The macOS menu bar icon: AppKit through ``ctypes`` and the Objective-C runtime (#236).

Run it with ``python3 -I -m polder_launcher.tray_macos`` (``polder tray`` and a successful
``polder start`` of a bundle do). Everything it shows comes from :mod:`polder_launcher.tray`; this
module only draws views and passes menu choices on, as :mod:`polder_launcher.tray_win32` does on
Windows. No framework beyond the ones macOS ships is loaded, no binary is compiled, no port opens.

- One icon per user and installation: an exclusive ``flock`` on ``tray.lock`` next to the run
  file. A second icon ends at once.
- No Dock icon and no menu of its own (activation policy *accessory*).
- The icon is a template image (:mod:`polder_launcher.glyph`): macOS tints it for a light, a
  dark, or a highlighted menu bar. Its accessibility description and tooltip name the state.
- AppKit runs on the main thread only. A worker thread polls the status every few seconds and
  asks the main thread to redraw (``performSelectorOnMainThread:``); menu actions run in threads
  of their own, so the menu bar never hangs on a slow supervisor.
- Every callback from AppKit catches and logs its errors (``<data>/logs/tray/tray.log``); an
  error never ends the icon. An error before the icon shows is shown in an alert.
- Quit while Polder runs asks whether Polder stops too. "Open at Login" is the per-user
  LaunchAgent of :class:`polder_launcher.tray.LaunchAgent`.
"""

from __future__ import annotations

import sys

if sys.platform != "darwin":  # pragma: no cover - imported only on macOS
    raise ImportError("the Polder menu bar icon runs only on macOS")

import ctypes
import logging
import logging.handlers
import signal
import subprocess
import threading
from collections.abc import Callable, Sequence
from enum import Enum
from pathlib import Path
from typing import Any

from polder_launcher import glyph, tray
from polder_launcher.client import find_supervisor
from polder_launcher.layout import Installation, LauncherError, load_installation
from polder_sdk import paths

log = logging.getLogger(__name__)

_objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
# Loading AppKit registers its classes with the runtime; Foundation comes with it.
_appkit = ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")

_objc.objc_getClass.restype = ctypes.c_void_p
_objc.objc_getClass.argtypes = [ctypes.c_char_p]
_objc.sel_registerName.restype = ctypes.c_void_p
_objc.sel_registerName.argtypes = [ctypes.c_char_p]
_objc.objc_allocateClassPair.restype = ctypes.c_void_p
_objc.objc_allocateClassPair.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t]
_objc.objc_registerClassPair.restype = None
_objc.objc_registerClassPair.argtypes = [ctypes.c_void_p]
_objc.class_addMethod.restype = ctypes.c_bool
_objc.class_addMethod.argtypes = [
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.c_char_p,
]
_objc.objc_autoreleasePoolPush.restype = ctypes.c_void_p
_objc.objc_autoreleasePoolPush.argtypes = []
_objc.objc_autoreleasePoolPop.restype = None
_objc.objc_autoreleasePoolPop.argtypes = [ctypes.c_void_p]

#: ``objc_msgSend`` is called through a prototype per signature: never as a variadic function
#: (arm64 passes variadic arguments differently), and never for a method that returns a struct.
_MSG_SEND = ctypes.cast(_objc.objc_msgSend, ctypes.c_void_p).value or 0
_PROTOTYPES: dict[tuple[Any, tuple[Any, ...]], Any] = {}
_SELECTORS: dict[str, int] = {}

# AppKit's constants (NSInteger and NSUInteger values).
ACTIVATION_POLICY_ACCESSORY = 1
VARIABLE_STATUS_ITEM_LENGTH = -1.0
CONTROL_STATE_ON, CONTROL_STATE_OFF = 1, 0
ALERT_FIRST, ALERT_SECOND, ALERT_THIRD = 1000, 1001, 1002
ALERT_STYLE_WARNING, ALERT_STYLE_CRITICAL = 0, 2
EVENT_TYPE_APPLICATION_DEFINED = 15
#: The name the icon's Objective-C class is registered under (once per process).
TARGET_CLASS = b"PolderStatusIconTarget"
#: The icon's own log, next to run-all's: errors in callbacks, never document contents.
LOG_COMPONENT = "tray"
LOG_NAME = "tray.log"
LOG_MAX_BYTES = 256 * 1024


class NSSize(ctypes.Structure):
    _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]


class NSPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


def sel(name: str) -> int:
    """The selector called ``name``."""
    found = _SELECTORS.get(name)
    if found is None:
        found = int(_objc.sel_registerName(name.encode("ascii")))
        _SELECTORS[name] = found
    return found


def cls(name: str) -> int:
    """The class called ``name``; raises when the runtime does not know it."""
    found = _objc.objc_getClass(name.encode("ascii"))
    if not found:
        raise OSError(f"the Objective-C class {name} is missing")
    return int(found)


def send(
    receiver: int | None,
    selector: str,
    *args: Any,
    restype: Any = ctypes.c_void_p,
    argtypes: Sequence[Any] | None = None,
) -> Any:
    """``[receiver selector args...]`` with C types: ``argtypes`` default to object pointers.

    Use ``ctypes.c_bool`` for BOOL, ``ctypes.c_long`` for NSInteger, ``ctypes.c_ulong`` for
    NSUInteger, ``ctypes.c_double`` for CGFloat, and :class:`NSSize` or :class:`NSPoint` for
    those structs as arguments. An object comes back as an int (None for nil).
    """
    types = tuple(argtypes) if argtypes is not None else (ctypes.c_void_p,) * len(args)
    if len(types) != len(args):
        raise TypeError(f"{selector}: {len(args)} arguments for {len(types)} types")
    key = (restype, types)
    prototype = _PROTOTYPES.get(key)
    if prototype is None:
        prototype = ctypes.CFUNCTYPE(restype, ctypes.c_void_p, ctypes.c_void_p, *types)(_MSG_SEND)
        _PROTOTYPES[key] = prototype
    return prototype(receiver, sel(selector), *args)


def nsstring(text: str) -> int:
    """An (autoreleased) NSString of ``text``; what UTF-8 cannot hold (a lone surrogate)
    becomes a replacement character instead of an error."""
    data = text.replace("\x00", "").encode("utf-8", errors="replace")
    made = send(cls("NSString"), "stringWithUTF8String:", data, argtypes=[ctypes.c_char_p])
    if not made:
        raise OSError("AppKit could not make a string")
    return int(made)


def text_of(nsstring_object: int | None) -> str:
    """The text of an NSString ("" for nil)."""
    if not nsstring_object:
        return ""
    raw = send(nsstring_object, "UTF8String", restype=ctypes.c_char_p)
    return raw.decode("utf-8") if raw else ""


class AutoreleasePool:
    """``@autoreleasepool { ... }`` for code that runs outside AppKit's own run loop."""

    def __enter__(self) -> None:
        self._pool = _objc.objc_autoreleasePoolPush()

    def __exit__(self, *_exc: object) -> None:
        _objc.objc_autoreleasePoolPop(self._pool)


# ---------------------------------------------------------------------------
# The icon's images and menu
# ---------------------------------------------------------------------------


def template_image(state: tray.TrayState) -> int:
    """An NSImage (owned: +1) of the glyph for ``state``: 18 points, 1x and 2x, a template."""
    point = float(glyph.POINT_SIZE)
    image = send(send(cls("NSImage"), "alloc"), "initWithSize:", NSSize(point, point),
                 argtypes=[NSSize])  # fmt: skip
    if not image:
        raise OSError("AppKit could not make an image")
    for size in glyph.PIXEL_SIZES:
        data = glyph.png(state, size)
        nsdata = send(cls("NSData"), "dataWithBytes:length:", data, len(data),
                      argtypes=[ctypes.c_char_p, ctypes.c_ulong])  # fmt: skip
        rep = send(cls("NSBitmapImageRep"), "imageRepWithData:", nsdata)
        if not rep:
            send(image, "release", restype=None)
            raise OSError("AppKit could not read the icon")
        send(rep, "setSize:", NSSize(point, point), restype=None, argtypes=[NSSize])
        send(image, "addRepresentation:", rep, restype=None)
    send(image, "setTemplate:", True, restype=None, argtypes=[ctypes.c_bool])
    return int(image)


def _add_entry(menu: int, line: int, entry: tray.MenuEntry | None, target: int) -> None:
    """Add one line of the menu; an item's tag is its line + 1."""
    if entry is None:
        send(menu, "addItem:", send(cls("NSMenuItem"), "separatorItem"), restype=None)
        return
    title, empty = nsstring(entry.title), nsstring("")  # made before the item, so no leak
    action = sel("menuItemChosen:") if entry.action is not None else None
    item = send(send(cls("NSMenuItem"), "alloc"), "initWithTitle:action:keyEquivalent:",
                title, action, empty)  # fmt: skip
    if not item:
        raise OSError("AppKit could not make a menu item")
    try:
        send(item, "setTag:", line + 1, restype=None, argtypes=[ctypes.c_long])
        if entry.action is not None:
            send(item, "setTarget:", target, restype=None)
        send(item, "setEnabled:", entry.enabled, restype=None, argtypes=[ctypes.c_bool])
        state = CONTROL_STATE_ON if entry.checked else CONTROL_STATE_OFF
        send(item, "setState:", state, restype=None, argtypes=[ctypes.c_long])
        send(menu, "addItem:", item, restype=None)
    finally:
        send(item, "release", restype=None)  # the menu holds it now


def fill_menu(menu: int, entries: Sequence[tray.MenuEntry | None], target: int) -> None:
    """Replace the items of ``menu`` with ``entries``; an item's tag is its line + 1.

    A line that cannot be made is logged and left out; the others, Quit among them, stay.
    """
    send(menu, "removeAllItems", restype=None)
    for line, entry in enumerate(entries):
        try:
            _add_entry(menu, line, entry, target)
        except Exception:
            log.exception("menu line %d could not be made", line)


def new_menu(target: int) -> int:
    """An empty NSMenu (owned: +1) that ``target`` fills each time it opens."""
    menu = send(send(cls("NSMenu"), "alloc"), "initWithTitle:", nsstring(tray.PRODUCT))
    if not menu:
        raise OSError("AppKit could not make a menu")
    # The items say themselves whether they are enabled; AppKit must not decide that.
    send(menu, "setAutoenablesItems:", False, restype=None, argtypes=[ctypes.c_bool])
    send(menu, "setDelegate:", target, restype=None)
    return int(menu)


# ---------------------------------------------------------------------------
# The target object AppKit calls, and how its calls reach Python
# ---------------------------------------------------------------------------

_Callback = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
#: The one icon of this process; the callbacks below reach it through this.
_ICON: StatusIcon | None = None


def _dispatch(name: str, work: Callable[[StatusIcon, int | None], None], arg: int | None) -> None:
    """Run ``work`` for AppKit's call ``name``; an error is logged, never raised into AppKit."""
    icon = _ICON
    if icon is None:
        return
    try:
        work(icon, arg)
    except Exception:
        log.exception("the menu bar icon failed in %s", name)


def _menu_item_chosen(_self: int, _cmd: int, sender: int | None) -> None:
    _dispatch("menuItemChosen:", lambda icon, arg: icon.chosen(arg), sender)


def _menu_needs_update(_self: int, _cmd: int, menu: int | None) -> None:
    _dispatch("menuNeedsUpdate:", lambda icon, arg: icon.fill(arg), menu)


def _refresh(_self: int, _cmd: int, _arg: int | None) -> None:
    _dispatch("refresh:", lambda icon, _arg: icon.redraw(), None)


#: The callbacks stay referenced for the life of the process: AppKit holds their addresses.
_CALLBACKS = (
    ("menuItemChosen:", _Callback(_menu_item_chosen)),
    ("menuNeedsUpdate:", _Callback(_menu_needs_update)),
    ("refresh:", _Callback(_refresh)),
)


def target_class() -> int:
    """The Objective-C class of the icon's target, registered on first use."""
    existing = _objc.objc_getClass(TARGET_CLASS)
    if existing:
        return int(existing)
    made = _objc.objc_allocateClassPair(cls("NSObject"), TARGET_CLASS, 0)
    if not made:
        raise OSError("the runtime refused the icon's class")
    for name, callback in _CALLBACKS:
        imp = ctypes.cast(callback, ctypes.c_void_p)
        if not _objc.class_addMethod(made, sel(name), imp, b"v@:@"):
            raise OSError(f"the runtime refused the method {name}")
    _objc.objc_registerClassPair(made)
    return int(made)


# ---------------------------------------------------------------------------
# The icon
# ---------------------------------------------------------------------------


class QuitAnswer(Enum):
    STOP = "stop"  # stop Polder, then close the icon
    KEEP = "keep"  # close only the icon
    CANCEL = "cancel"


def ask_quit() -> QuitAnswer:
    """Ask whether Quit stops Polder too, in an alert in front of the other windows."""
    answer = alert(
        "Quit the Polder icon?",
        "Polder keeps running in the background unless you stop it as well.",
        ("Stop Polder", "Keep Polder running", "Cancel"),
    )
    return {ALERT_FIRST: QuitAnswer.STOP, ALERT_SECOND: QuitAnswer.KEEP}.get(
        answer, QuitAnswer.CANCEL
    )


def accessory() -> None:
    """No Dock icon and no menu of its own: an accessory, also for an alert before the icon."""
    app = send(cls("NSApplication"), "sharedApplication")
    send(app, "setActivationPolicy:", ACTIVATION_POLICY_ACCESSORY, restype=ctypes.c_bool,
         argtypes=[ctypes.c_long])  # fmt: skip


def _activate() -> None:
    """Bring this process's alert in front: it has no window or Dock icon of its own."""
    app = send(cls("NSApplication"), "sharedApplication")
    if send(app, "respondsToSelector:", sel("activate"), restype=ctypes.c_bool):
        send(app, "activate", restype=None)  # macOS 14 and later
    else:
        send(app, "activateIgnoringOtherApps:", True, restype=None, argtypes=[ctypes.c_bool])


def alert(
    message: str, detail: str, buttons: Sequence[str] = ("OK",), critical: bool = False
) -> int:
    """Show an alert and wait for a button; returns ALERT_FIRST, ALERT_SECOND, ..."""
    with AutoreleasePool():
        _activate()
        box = send(send(cls("NSAlert"), "alloc"), "init")
        send(box, "setMessageText:", nsstring(message), restype=None)
        send(box, "setInformativeText:", nsstring(detail), restype=None)
        style = ALERT_STYLE_CRITICAL if critical else ALERT_STYLE_WARNING
        send(box, "setAlertStyle:", style, restype=None, argtypes=[ctypes.c_ulong])
        for title in buttons:
            send(box, "addButtonWithTitle:", nsstring(title))
        answer = int(send(box, "runModal", restype=ctypes.c_long))
        send(box, "release", restype=None)
    return answer


class StatusIcon:
    """The status item in the menu bar, its menu, and the polling thread."""

    def __init__(
        self,
        installation: Installation,
        *,
        actions: tray.TrayActions | None = None,
        autostart: tray.Autostart | None = None,
        ask: Callable[[], QuitAnswer] = ask_quit,
        show_error: Callable[[str, str], object] | None = None,
    ) -> None:
        self.installation = installation
        self.actions = actions or tray.TrayActions(installation)
        self.autostart = autostart or tray.Autostart(
            tray.LaunchAgent(installation), installation, platform="darwin"
        )
        self.ask = ask
        self.show_error = show_error or (lambda message, detail: alert(message, detail))
        self.view = tray.TrayView(tray.TrayState.STOPPED)
        self.menu_view = self.view  # the view the open menu was filled from
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.done = threading.Event()
        self.images: dict[tray.TrayState, int] = {}
        self.target: int | None = None
        self.item: int | None = None
        self.menu: int | None = None

    # -- main thread ------------------------------------------------------------------------

    def image(self, state: tray.TrayState) -> int:
        if state not in self.images:
            self.images[state] = template_image(state)
        return self.images[state]

    def redraw(self) -> None:
        """Show the latest view: its image, and its state in words for the tooltip and
        VoiceOver."""
        with self.lock:
            view = self.view
        if self.item is None:
            return
        button = send(self.item, "button")
        image = self.image(view.state)
        send(image, "setAccessibilityDescription:", nsstring(view.tooltip), restype=None)
        send(button, "setImage:", image, restype=None)
        send(button, "setToolTip:", nsstring(view.tooltip), restype=None)

    def entries(self) -> list[tray.MenuEntry | None]:
        """The menu for the latest view; remembers that view for the item the user picks."""
        with self.lock:
            view = self.view
        self.menu_view = view
        try:
            autostart_on = self.autostart.enabled()
        except OSError:
            autostart_on = False
        return tray.menu_entries(view, autostart_on, "darwin")

    def fill(self, menu: int | None) -> None:
        """Fill the menu as it opens (``menuNeedsUpdate:``)."""
        if menu and self.target is not None:
            fill_menu(menu, self.entries(), self.target)

    def chosen(self, sender: int | None) -> None:
        """A menu item was chosen (``menuItemChosen:``)."""
        if not sender:
            return
        line = int(send(sender, "tag", restype=ctypes.c_long)) - 1
        entries = tray.menu_entries(self.menu_view, False, "darwin")
        if 0 <= line < len(entries):
            entry = entries[line]
            if entry is not None and entry.action is not None:
                self.choose(entry.action, self.menu_view)

    def choose(self, action: tray.Action, view: tray.TrayView) -> None:
        if action is tray.Action.AUTOSTART:
            try:
                self.autostart.toggle()
            except OSError as exc:
                self.show_error("Polder could not change Open at Login.", str(exc))
        elif action is tray.Action.QUIT:
            self.quit_asked(view)
        else:
            self.in_background(action, view)

    def quit_asked(self, view: tray.TrayView) -> None:
        """Quit; while Polder is not stopped, first ask whether it stops too."""
        if view.state is not tray.TrayState.STOPPED:
            answer = self.ask()
            if answer is QuitAnswer.CANCEL:
                return
            if answer is QuitAnswer.STOP:
                # Not waited for: `polder stop` finishes on its own after the icon is gone.
                try:
                    self.actions.cli("stop", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except OSError as exc:  # the user asked: say why, then close as asked
                    stop = self.installation.polder_command("stop")
                    self.show_error(
                        "Polder could not be stopped.", f"{exc}\n\nStop it with `{stop}`."
                    )
        self.quit()

    def quit(self) -> None:
        """Remove the icon and end the run loop."""
        self.done.set()
        self.wake.set()
        if self.item is not None:
            bar = send(cls("NSStatusBar"), "systemStatusBar")
            send(bar, "removeStatusItem:", self.item, restype=None)
        app = send(cls("NSApplication"), "sharedApplication")
        send(app, "stop:", None, restype=None)
        # stop: takes effect after the next event: post one, so the run loop ends now.
        event = send(
            cls("NSEvent"),
            "otherEventWithType:location:modifierFlags:timestamp:windowNumber:context:subtype:"
            "data1:data2:",
            EVENT_TYPE_APPLICATION_DEFINED, NSPoint(0.0, 0.0), 0, 0.0, 0, None, 0, 0, 0,
            argtypes=[ctypes.c_ulong, NSPoint, ctypes.c_ulong, ctypes.c_double, ctypes.c_long,
                      ctypes.c_void_p, ctypes.c_short, ctypes.c_long, ctypes.c_long],
        )  # fmt: skip
        if event:
            send(app, "postEvent:atStart:", event, True, restype=None,
                 argtypes=[ctypes.c_void_p, ctypes.c_bool])  # fmt: skip

    # -- other threads ----------------------------------------------------------------------

    def in_background(self, action: tray.Action, view: tray.TrayView) -> None:
        def work() -> None:
            try:
                self.actions.run(action, view)
            except Exception:
                log.exception("the menu action %s failed", action.name)
            self.wake.set()

        threading.Thread(target=work, daemon=True).start()

    def poll_once(self) -> bool:
        """Read the status once; True when the view changed."""
        try:
            view = tray.poll(self.installation, find_supervisor)
        except Exception as exc:  # one bad poll must not freeze the icon
            log.exception("reading the status failed")
            # The items that need no status stay: the log, the doctor, Open at Login, Quit.
            view = tray._view(
                tray.TrayState.PROBLEM, f"cannot read the status: {type(exc).__name__}"
            )
        with self.lock:
            changed = view != self.view
            self.view = view
        return changed

    def _poll_loop(self) -> None:
        while not self.done.is_set():
            if self.poll_once() and self.target is not None:
                with AutoreleasePool():
                    send(self.target, "performSelectorOnMainThread:withObject:waitUntilDone:",
                         sel("refresh:"), None, False,
                         argtypes=[ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool],
                         restype=None)  # fmt: skip
            self.wake.wait(tray.POLL_EVERY_S)
            self.wake.clear()

    # -- the run loop -----------------------------------------------------------------------

    def run(self) -> int:
        """Show the icon and run AppKit's loop until Quit (main thread only)."""
        global _ICON
        _ICON = self
        app = send(cls("NSApplication"), "sharedApplication")
        accessory()
        self.target = int(send(send(target_class(), "alloc"), "init"))
        self.menu = new_menu(self.target)
        bar = send(cls("NSStatusBar"), "systemStatusBar")
        item = send(bar, "statusItemWithLength:", VARIABLE_STATUS_ITEM_LENGTH,
                    argtypes=[ctypes.c_double])  # fmt: skip
        if not item:
            raise OSError("macOS did not give Polder a place in the menu bar")
        self.item = int(send(item, "retain"))  # the status bar does not keep it alive
        send(self.item, "setMenu:", self.menu, restype=None)
        self.fill(self.menu)  # filled again each time it opens
        self.redraw()
        threading.Thread(target=self._poll_loop, daemon=True).start()
        send(app, "run", restype=None)
        self.done.set()
        self.wake.set()
        _ICON = None
        return 0


def _log_to_file(installation: Installation) -> None:
    """Errors of the icon go to ``<data>/logs/tray/tray.log`` (it has no console)."""
    try:
        folder = paths.logs_dir(LOG_COMPONENT, installation.env)
        if folder is None:
            folder = installation.run_file.parent / "logs" / LOG_COMPONENT
        folder.mkdir(mode=paths.PRIVATE_MODE, parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            Path(folder) / LOG_NAME, maxBytes=LOG_MAX_BYTES, backupCount=1, encoding="utf-8"
        )
    except (OSError, paths.DataDirError):
        return
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)


def main() -> int:
    """Show the icon unless one already runs for this installation, or there is no desktop
    session to show it in (a login over SSH); 0 in those cases."""
    signal.signal(signal.SIGINT, signal.SIG_DFL)  # Ctrl-C ends it when run from a terminal
    if not tray.gui_session():
        return 0  # nobody could see an icon or an alert; no lock taken, nothing written
    with AutoreleasePool():
        accessory()  # before any alert: never a Python icon in the Dock
        try:
            installation = load_installation()
        except LauncherError as exc:
            alert("Polder cannot show its icon.", str(exc), critical=True)
            return 1
        _log_to_file(installation)
        try:
            held = tray.hold_instance_lock(tray.lock_path(installation))
        except OSError as exc:
            alert("Polder cannot show its icon.", str(exc), critical=True)
            return 1
        if held is None:
            return 0  # one icon is enough; the lock goes when that process ends
        try:
            return StatusIcon(installation).run()
        except Exception as exc:
            log.exception("the menu bar icon could not start")
            alert("Polder cannot show its icon.", str(exc) or type(exc).__name__, critical=True)
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
