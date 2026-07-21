"""Tests for HostSession._dispatch_input_event's key_down/key_up branching
(project plan, stage 7К): a positional event (scan_code present) must go
through the *_scan injector methods, not the name-based ones, and vice versa
- getting this branch wrong would silently break either the hook path or the
non-Windows/fallback path.
"""

from protocol import InputEvent

from app.input.base import InputInjector
from app.webrtc.host_session import _dispatch_input_event


class _RecordingInjector(InputInjector):
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    def move_mouse(self, x: float, y: float) -> None:
        self.calls.append(("move_mouse", (x, y)))

    def mouse_down(self, button: str) -> None:
        self.calls.append(("mouse_down", button))

    def mouse_up(self, button: str) -> None:
        self.calls.append(("mouse_up", button))

    def key_down(self, key: str) -> None:
        self.calls.append(("key_down", key))

    def key_up(self, key: str) -> None:
        self.calls.append(("key_up", key))

    def key_down_scan(self, scan_code: int, extended: bool, virtual_key: int | None) -> None:
        self.calls.append(("key_down_scan", (scan_code, extended, virtual_key)))

    def key_up_scan(self, scan_code: int, extended: bool, virtual_key: int | None) -> None:
        self.calls.append(("key_up_scan", (scan_code, extended, virtual_key)))

    def scroll(self, dy: float) -> None:
        self.calls.append(("scroll", dy))


def test_positional_key_down_uses_scan_injection() -> None:
    injector = _RecordingInjector()
    event = InputEvent(type="key_down", scan_code=0x1E, virtual_key=0x41, extended=False)
    _dispatch_input_event(event, injector)
    assert injector.calls == [("key_down_scan", (0x1E, False, 0x41))]


def test_positional_key_up_uses_scan_injection() -> None:
    injector = _RecordingInjector()
    event = InputEvent(type="key_up", scan_code=0x4D, virtual_key=0x27, extended=True)
    _dispatch_input_event(event, injector)
    assert injector.calls == [("key_up_scan", (0x4D, True, 0x27))]


def test_name_based_key_down_falls_back_to_key_injection() -> None:
    injector = _RecordingInjector()
    event = InputEvent(type="key_down", key="A")
    _dispatch_input_event(event, injector)
    assert injector.calls == [("key_down", "A")]


def test_name_based_key_up_falls_back_to_key_injection() -> None:
    injector = _RecordingInjector()
    event = InputEvent(type="key_up", key="A")
    _dispatch_input_event(event, injector)
    assert injector.calls == [("key_up", "A")]


def test_scan_code_takes_priority_over_key_if_both_present() -> None:
    injector = _RecordingInjector()
    event = InputEvent(type="key_down", key="A", scan_code=0x1E, virtual_key=0x41, extended=False)
    _dispatch_input_event(event, injector)
    assert injector.calls == [("key_down_scan", (0x1E, False, 0x41))]


def test_key_event_with_neither_field_dispatches_nothing() -> None:
    injector = _RecordingInjector()
    _dispatch_input_event(InputEvent(type="key_down"), injector)
    _dispatch_input_event(InputEvent(type="key_up"), injector)
    assert injector.calls == []
