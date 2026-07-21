"""Tests for AsyncBridge (project plan, stage 7Ф).

The second test is a regression test for the underlying bug class behind
"Task was destroyed but it is pending!" (app/gui/main_window.py's old
_stop_active_session, fixed alongside this module) - a fire-and-forget
bridge.submit() call, with nobody holding onto the returned future, must
still surface an exception raised inside the coroutine instead of letting
it disappear silently.
"""

import logging
import threading
import time

import pytest

from app.gui.async_bridge import AsyncBridge

_WAIT_TIMEOUT_SECONDS = 5.0


def test_submit_runs_coroutine_and_returns_result() -> None:
    bridge = AsyncBridge()
    try:

        async def add(a: int, b: int) -> int:
            return a + b

        result = bridge.submit(add(1, 2)).result(timeout=_WAIT_TIMEOUT_SECONDS)
        assert result == 3
    finally:
        bridge.stop()


def test_submit_logs_unretrieved_exception(caplog: pytest.LogCaptureFixture) -> None:
    bridge = AsyncBridge()
    try:

        async def fail() -> None:
            raise ValueError("boom")

        with caplog.at_level(logging.ERROR, logger="app.gui.async_bridge"):
            bridge.submit(fail())  # discarded on purpose, mirrors a fire-and-forget call site

            deadline = time.monotonic() + _WAIT_TIMEOUT_SECONDS
            while time.monotonic() < deadline and not caplog.records:
                time.sleep(0.01)

        messages = [r.message for r in caplog.records]
        assert any("Unhandled error in background task" in message for message in messages)
    finally:
        bridge.stop()


def test_call_soon_runs_on_background_thread() -> None:
    bridge = AsyncBridge()
    try:
        seen_ident: list[int] = []
        done = threading.Event()

        def record() -> None:
            seen_ident.append(threading.get_ident())
            done.set()

        bridge.call_soon(record)
        assert done.wait(timeout=_WAIT_TIMEOUT_SECONDS)
        assert seen_ident == [bridge._thread.ident]
    finally:
        bridge.stop()


def test_stop_joins_the_background_thread() -> None:
    bridge = AsyncBridge()
    bridge.stop()
    assert not bridge._thread.is_alive()
