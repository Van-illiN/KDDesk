"""Cross-platform input injection via pynput.

Used as the fallback on non-Windows hosts (or if a faster,
platform-specific injector is unavailable).
"""

import logging

from pynput.keyboard import Controller as KeyboardController
from pynput.keyboard import Key, KeyCode
from pynput.mouse import Button
from pynput.mouse import Controller as MouseController

from app.input._screen import get_primary_screen_size
from app.input.base import InputInjector

logger = logging.getLogger(__name__)

_MOUSE_BUTTONS = {
    "left": Button.left,
    "right": Button.right,
    "middle": Button.middle,
}

# key name -> pynput key (see client/app/input/windows_injector.py's
# _NAMED_KEY_VK for the equivalent Windows table - keep both in sync).
_NAMED_KEYS: dict[str, Key] = {
    "Enter": Key.enter,
    "Backspace": Key.backspace,
    "Escape": Key.esc,
    "Space": Key.space,
    "Tab": Key.tab,
    "Delete": Key.delete,
    "Left": Key.left,
    "Up": Key.up,
    "Right": Key.right,
    "Down": Key.down,
    "Shift": Key.shift,
    "Ctrl": Key.ctrl,
    "Alt": Key.alt,
}


def _key_to_pynput(key: str) -> Key | KeyCode | None:
    if key in _NAMED_KEYS:
        return _NAMED_KEYS[key]
    if len(key) == 1:
        return KeyCode.from_char(key.lower())
    return None


class PynputInputInjector(InputInjector):
    """Injects input via ``pynput``, using real pixel coordinates."""

    def __init__(self) -> None:
        self._width, self._height = get_primary_screen_size()
        self._mouse = MouseController()
        self._keyboard = KeyboardController()

    def move_mouse(self, x: float, y: float) -> None:
        self._mouse.position = (x * self._width, y * self._height)

    def mouse_down(self, button: str) -> None:
        pynput_button = _MOUSE_BUTTONS.get(button)
        if pynput_button is not None:
            self._mouse.press(pynput_button)

    def mouse_up(self, button: str) -> None:
        pynput_button = _MOUSE_BUTTONS.get(button)
        if pynput_button is not None:
            self._mouse.release(pynput_button)

    def key_down(self, key: str) -> None:
        pynput_key = _key_to_pynput(key)
        if pynput_key is not None:
            self._keyboard.press(pynput_key)

    def key_up(self, key: str) -> None:
        pynput_key = _key_to_pynput(key)
        if pynput_key is not None:
            self._keyboard.release(pynput_key)

    def key_down_scan(self, scan_code: int, extended: bool, virtual_key: int | None) -> None:
        # Best-effort only (project plan, stage 7К): scan codes are a
        # Windows-specific, hardware-positional concept with no portable
        # equivalent - pynput's from_vk() at least gets the *identity* of
        # the key across to a non-Windows host, even without the positional
        # guarantee WindowsInputInjector.key_down_scan() provides.
        if virtual_key is None:
            logger.debug("Positional key event with no virtual_key fallback, ignoring.")
            return
        self._keyboard.press(KeyCode.from_vk(virtual_key))

    def key_up_scan(self, scan_code: int, extended: bool, virtual_key: int | None) -> None:
        if virtual_key is None:
            logger.debug("Positional key event with no virtual_key fallback, ignoring.")
            return
        self._keyboard.release(KeyCode.from_vk(virtual_key))

    def scroll(self, dy: float) -> None:
        self._mouse.scroll(0, int(dy))
