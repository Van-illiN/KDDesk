"""Windows-only global low-level keyboard hook (``WH_KEYBOARD_LL``).

Project plan, stage 7К: while the controller's viewer window is the active
window, this swallows every keyboard event system-wide (including Alt+Tab,
Win, Ctrl+Esc - combinations Windows would otherwise handle locally, before
Qt ever sees them) and reports it positionally (scan code + virtual key +
extended flag), so ``ViewerWindow`` can forward it to the host instead. This
is the only way to intercept those system combinations at all: Qt's own key
event handlers (``keyPressEvent``/``keyReleaseEvent``) never receive them -
the OS consumes them for its own window-switching/start-menu handling before
they'd ever reach a normal window's message queue.

Ctrl+Alt+Del cannot be intercepted by any hook, low-level or otherwise - the
Secure Attention Sequence is handled at the winlogon level, below anything a
hook (or any other user-mode code) can observe. Documented Windows
limitation, not a bug in this module.
"""

import atexit
import ctypes
import logging
from collections.abc import Callable
from ctypes import wintypes
from dataclasses import dataclass

logger = logging.getLogger(__name__)

_WH_KEYBOARD_LL = 13

_WM_KEYDOWN = 0x0100
_WM_KEYUP = 0x0101
_WM_SYSKEYDOWN = 0x0104
_WM_SYSKEYUP = 0x0105

_LLKHF_EXTENDED = 0x01

_LRESULT = ctypes.c_ssize_t
_HOOKPROC = ctypes.WINFUNCTYPE(_LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.SetWindowsHookExW.restype = wintypes.HHOOK
_user32.SetWindowsHookExW.argtypes = (
    ctypes.c_int,
    _HOOKPROC,
    wintypes.HINSTANCE,
    wintypes.DWORD,
)
_user32.CallNextHookEx.restype = _LRESULT
_user32.CallNextHookEx.argtypes = (wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
_user32.UnhookWindowsHookEx.restype = wintypes.BOOL
_user32.UnhookWindowsHookEx.argtypes = (wintypes.HHOOK,)


class _KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = (
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(wintypes.ULONG)),
    )


@dataclass(frozen=True)
class RawKeyEvent:
    """A single keyboard event, exactly as reported by ``WH_KEYBOARD_LL`` -
    see ``InputEvent`` (shared/protocol.py) for how this maps onto the wire.
    """

    scan_code: int
    virtual_key: int
    extended: bool
    key_up: bool


def _decode(wparam: int, info: _KBDLLHOOKSTRUCT) -> RawKeyEvent | None:
    """Pure decode, no ctypes/Win32 calls beyond reading already-unpacked
    struct fields - kept separate from the hook proc itself so it's
    testable without a real system hook installed."""
    if wparam in (_WM_KEYDOWN, _WM_SYSKEYDOWN):
        key_up = False
    elif wparam in (_WM_KEYUP, _WM_SYSKEYUP):
        key_up = True
    else:
        return None
    return RawKeyEvent(
        scan_code=info.scanCode,
        virtual_key=info.vkCode,
        extended=bool(info.flags & _LLKHF_EXTENDED),
        key_up=key_up,
    )


class LowLevelKeyboardHook:
    """Installs/removes a ``WH_KEYBOARD_LL`` hook.

    Must be installed from - and is only ever called back on - a thread
    running a Win32 message loop (the Qt/GUI thread; ``AsyncBridge``'s
    background thread has no such loop and cannot host this hook). Safe to
    construct on any platform (nothing Windows-specific happens until
    :meth:`install`); callers are still expected to guard the import itself
    with a ``sys.platform == "win32"`` check, the same convention
    ``app/input/factory.py`` already uses for ``WindowsInputInjector``.
    """

    def __init__(self, on_event: Callable[[RawKeyEvent], None]) -> None:
        self._on_event = on_event
        self._hook: int | None = None
        # Kept alive for as long as the hook might fire - if this were
        # garbage-collected while still installed, Windows would call into
        # freed memory the next time a key was pressed (process crash).
        self._proc = _HOOKPROC(self._hook_proc)
        # Crash/unclean-shutdown safety net (project plan, stage 7К) - a
        # leaked global keyboard hook would break the controller user's
        # keyboard system-wide until they reboot. Idempotent, so this is
        # harmless even if the hook was already removed normally.
        atexit.register(self.uninstall)

    @property
    def is_installed(self) -> bool:
        return self._hook is not None

    def install(self) -> None:
        if self._hook is not None:
            return
        hook = _user32.SetWindowsHookExW(_WH_KEYBOARD_LL, self._proc, None, 0)
        if not hook:
            logger.warning(
                "Failed to install the low-level keyboard hook (error %d) - "
                "falling back to plain Qt key events (no system combo capture).",
                ctypes.get_last_error(),
            )
            return
        self._hook = hook

    def uninstall(self) -> None:
        if self._hook is None:
            return
        _user32.UnhookWindowsHookEx(self._hook)
        self._hook = None

    def _hook_proc(self, code: int, wparam: int, lparam: int) -> int:
        if code >= 0:
            info = ctypes.cast(lparam, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
            event = _decode(wparam, info)
            if event is not None:
                self._on_event(event)
            return 1  # swallow: nothing else on the system sees this key
        # Mandatory per the Win32 docs whenever code < 0 - this event isn't
        # ours to swallow, must be passed along unmodified.
        result: int = _user32.CallNextHookEx(self._hook, code, wparam, lparam)
        return result
