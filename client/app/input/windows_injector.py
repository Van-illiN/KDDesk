"""Windows input injection via ``ctypes.windll.user32.SendInput``.

Chosen over pynput on Windows for lower injection latency (direct syscall,
no extra abstraction layer).
"""

import ctypes
from ctypes import wintypes

from app.input.base import InputInjector

# SendInput constants (winuser.h)
_INPUT_MOUSE = 0
_INPUT_KEYBOARD = 1

_MOUSEEVENTF_MOVE = 0x0001
_MOUSEEVENTF_ABSOLUTE = 0x8000
_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSEEVENTF_RIGHTDOWN = 0x0008
_MOUSEEVENTF_RIGHTUP = 0x0010
_MOUSEEVENTF_MIDDLEDOWN = 0x0020
_MOUSEEVENTF_MIDDLEUP = 0x0040
_MOUSEEVENTF_WHEEL = 0x0800

_KEYEVENTF_KEYUP = 0x0002
_KEYEVENTF_SCANCODE = 0x0008
_KEYEVENTF_EXTENDEDKEY = 0x0001

_WHEEL_DELTA = 120

_MOUSE_BUTTON_DOWN_FLAGS = {
    "left": _MOUSEEVENTF_LEFTDOWN,
    "right": _MOUSEEVENTF_RIGHTDOWN,
    "middle": _MOUSEEVENTF_MIDDLEDOWN,
}
_MOUSE_BUTTON_UP_FLAGS = {
    "left": _MOUSEEVENTF_LEFTUP,
    "right": _MOUSEEVENTF_RIGHTUP,
    "middle": _MOUSEEVENTF_MIDDLEUP,
}

# key name -> virtual-key code (see client/app/input/factory.py's module
# docstring / project plan for the full name table). Letters and digits are
# handled separately below since VK codes equal their uppercase ASCII value.
_NAMED_KEY_VK = {
    "Enter": 0x0D,
    "Backspace": 0x08,
    "Escape": 0x1B,
    "Space": 0x20,
    "Tab": 0x09,
    "Delete": 0x2E,
    "Left": 0x25,
    "Up": 0x26,
    "Right": 0x27,
    "Down": 0x28,
    "Shift": 0x10,
    "Ctrl": 0x11,
    "Alt": 0x12,
}


def _key_to_vk(key: str) -> int | None:
    if key in _NAMED_KEY_VK:
        return _NAMED_KEY_VK[key]
    if len(key) == 1 and (key.isalpha() or key.isdigit()):
        # VK codes for 'A'-'Z' (0x41-0x5A) and '0'-'9' (0x30-0x39) equal
        # their uppercase ASCII codes.
        return ord(key.upper())
    return None


class _MouseInput(ctypes.Structure):
    _fields_ = (
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(wintypes.ULONG)),
    )


class _KeyboardInput(ctypes.Structure):
    _fields_ = (
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(wintypes.ULONG)),
    )


class _InputUnion(ctypes.Union):
    _fields_ = (("mi", _MouseInput), ("ki", _KeyboardInput))


class _Input(ctypes.Structure):
    _fields_ = (("type", wintypes.DWORD), ("union", _InputUnion))


class WindowsInputInjector(InputInjector):
    """Injects input via the Win32 ``SendInput`` API.

    Mouse movement uses ``MOUSEEVENTF_ABSOLUTE``, whose 0-65535 coordinate
    space is mapped to the primary monitor by Windows itself - so normalized
    0.0-1.0 coordinates map directly onto it without needing to know the
    screen's actual pixel resolution (unlike the pynput fallback, which
    works in real pixel coordinates).

    :meth:`key_down_scan`/:meth:`key_up_scan` (project plan, stage 7К) inject
    by hardware scan code (``KEYEVENTF_SCANCODE``) rather than by virtual-key
    - a deliberate, positional choice (the same default AnyDesk uses): the
    *position* of the key travels over the wire, and the host's own active
    keyboard layout decides what character that position produces. This is
    what makes a Cyrillic-layout controller typing on a Latin-layout host
    (or vice versa) still produce the character the user sees highlighted on
    the host's own keyboard, instead of whatever the controller's layout
    would have mapped that VK code to.
    """

    def _send_mouse(self, dx: int = 0, dy: int = 0, flags: int = 0, data: int = 0) -> None:
        mi = _MouseInput(dx=dx, dy=dy, mouseData=data, dwFlags=flags, time=0, dwExtraInfo=None)
        inp = _Input(type=_INPUT_MOUSE, union=_InputUnion(mi=mi))
        ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp))

    def _send_key(self, vk: int, key_up: bool) -> None:
        flags = _KEYEVENTF_KEYUP if key_up else 0
        ki = _KeyboardInput(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=None)
        inp = _Input(type=_INPUT_KEYBOARD, union=_InputUnion(ki=ki))
        ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp))

    def move_mouse(self, x: float, y: float) -> None:
        # Absolute coordinates are specified as 0-65535 mapped to the screen.
        abs_x = int(x * 65535)
        abs_y = int(y * 65535)
        self._send_mouse(dx=abs_x, dy=abs_y, flags=_MOUSEEVENTF_MOVE | _MOUSEEVENTF_ABSOLUTE)

    def mouse_down(self, button: str) -> None:
        flag = _MOUSE_BUTTON_DOWN_FLAGS.get(button)
        if flag is not None:
            self._send_mouse(flags=flag)

    def mouse_up(self, button: str) -> None:
        flag = _MOUSE_BUTTON_UP_FLAGS.get(button)
        if flag is not None:
            self._send_mouse(flags=flag)

    def key_down(self, key: str) -> None:
        vk = _key_to_vk(key)
        if vk is not None:
            self._send_key(vk, key_up=False)

    def key_up(self, key: str) -> None:
        vk = _key_to_vk(key)
        if vk is not None:
            self._send_key(vk, key_up=True)

    def _send_key_scan(self, scan_code: int, extended: bool, key_up: bool) -> None:
        flags = _KEYEVENTF_SCANCODE
        if extended:
            flags |= _KEYEVENTF_EXTENDEDKEY
        if key_up:
            flags |= _KEYEVENTF_KEYUP
        # wVk=0: KEYEVENTF_SCANCODE tells SendInput to key off wScan instead -
        # this is what makes the injection positional (see class docstring).
        ki = _KeyboardInput(wVk=0, wScan=scan_code, dwFlags=flags, time=0, dwExtraInfo=None)
        inp = _Input(type=_INPUT_KEYBOARD, union=_InputUnion(ki=ki))
        ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp))

    def key_down_scan(self, scan_code: int, extended: bool, virtual_key: int | None) -> None:
        self._send_key_scan(scan_code, extended, key_up=False)

    def key_up_scan(self, scan_code: int, extended: bool, virtual_key: int | None) -> None:
        self._send_key_scan(scan_code, extended, key_up=True)

    def scroll(self, dy: float) -> None:
        self._send_mouse(flags=_MOUSEEVENTF_WHEEL, data=int(dy * _WHEEL_DELTA))
