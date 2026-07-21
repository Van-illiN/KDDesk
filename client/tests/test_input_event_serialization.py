"""Round-trip tests for InputEvent's key_down/key_up wire format (project
plan, stage 7К) - both the positional (scan_code/virtual_key/extended, from
the controller's low-level keyboard hook) and the older name-based (key)
forms must survive a JSON round trip unchanged, since one or the other is
what actually crosses the WebRTC input DataChannel.
"""

from protocol import InputEvent


def test_positional_key_down_round_trips() -> None:
    event = InputEvent(type="key_down", scan_code=0x1E, virtual_key=0x41, extended=False)
    restored = InputEvent.model_validate_json(event.model_dump_json())
    assert restored == event
    assert restored.key is None


def test_positional_key_up_with_extended_flag_round_trips() -> None:
    event = InputEvent(type="key_up", scan_code=0x4D, virtual_key=0x27, extended=True)
    restored = InputEvent.model_validate_json(event.model_dump_json())
    assert restored == event
    assert restored.extended is True


def test_name_based_key_event_round_trips_without_positional_fields() -> None:
    # The fallback path (non-Windows controller, or hook install failure) -
    # scan_code/virtual_key/extended must stay None, not get defaulted to
    # something host_session.py's _dispatch_input_event would misread as a
    # positional event.
    event = InputEvent(type="key_down", key="A")
    restored = InputEvent.model_validate_json(event.model_dump_json())
    assert restored == event
    assert restored.scan_code is None
    assert restored.virtual_key is None
    assert restored.extended is None


def test_mouse_event_unaffected_by_new_key_fields() -> None:
    event = InputEvent(type="mouse_move", x=0.5, y=0.25)
    restored = InputEvent.model_validate_json(event.model_dump_json())
    assert restored == event
