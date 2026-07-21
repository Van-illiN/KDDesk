"""Tests for the pure decode logic behind LowLevelKeyboardHook (project plan,
stage 7К). Only ``_decode`` is exercised here - it's deliberately kept free
of any ctypes/Win32 calls (SetWindowsHookExW etc.) precisely so it's
testable without a real system hook installed; see keyboard_hook.py's
docstring on ``_decode``.

Windows-only, same as the module under test (app/input/windows_injector.py's
tests would be, if it had any) - ``ctypes.wintypes``/``ctypes.WinDLL`` are
only meaningful on Windows.
"""

import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only ctypes module")

if sys.platform == "win32":
    from app.input.keyboard_hook import (
        _KBDLLHOOKSTRUCT,
        _WM_KEYDOWN,
        _WM_KEYUP,
        _WM_SYSKEYDOWN,
        _WM_SYSKEYUP,
        RawKeyEvent,
        _decode,
    )

_SCAN_CODE_A = 0x1E
_VK_A = 0x41
_SCAN_CODE_RIGHT_ARROW = 0x4D
_VK_RIGHT = 0x27


def _info(vk_code: int, scan_code: int, extended: bool) -> "_KBDLLHOOKSTRUCT":
    flags = 0x01 if extended else 0x00  # LLKHF_EXTENDED
    return _KBDLLHOOKSTRUCT(
        vkCode=vk_code, scanCode=scan_code, flags=flags, time=0, dwExtraInfo=None
    )


def test_key_down_decodes_to_key_up_false() -> None:
    event = _decode(_WM_KEYDOWN, _info(_VK_A, _SCAN_CODE_A, extended=False))
    assert event == RawKeyEvent(
        scan_code=_SCAN_CODE_A, virtual_key=_VK_A, extended=False, key_up=False
    )


def test_key_up_decodes_to_key_up_true() -> None:
    event = _decode(_WM_KEYUP, _info(_VK_A, _SCAN_CODE_A, extended=False))
    assert event == RawKeyEvent(
        scan_code=_SCAN_CODE_A, virtual_key=_VK_A, extended=False, key_up=True
    )


def test_syskeydown_is_treated_like_keydown() -> None:
    # WM_SYSKEYDOWN/UP fire instead of the plain WM_KEY* variants whenever
    # Alt is held (e.g. Alt+Tab) - both must decode the same way, or
    # Alt-combinations would silently stop being forwarded.
    event = _decode(_WM_SYSKEYDOWN, _info(_VK_A, _SCAN_CODE_A, extended=False))
    assert event is not None
    assert event.key_up is False


def test_syskeyup_is_treated_like_keyup() -> None:
    event = _decode(_WM_SYSKEYUP, _info(_VK_A, _SCAN_CODE_A, extended=False))
    assert event is not None
    assert event.key_up is True


def test_extended_flag_is_decoded() -> None:
    # Arrow keys, right Ctrl/Alt, etc. - Windows marks these E0-prefixed
    # scan codes with LLKHF_EXTENDED; losing this bit would make
    # WindowsInputInjector.key_down_scan() inject the wrong physical key.
    event = _decode(_WM_KEYDOWN, _info(_VK_RIGHT, _SCAN_CODE_RIGHT_ARROW, extended=True))
    assert event is not None
    assert event.extended is True


def test_unknown_message_decodes_to_none() -> None:
    assert _decode(0x9999, _info(_VK_A, _SCAN_CODE_A, extended=False)) is None
