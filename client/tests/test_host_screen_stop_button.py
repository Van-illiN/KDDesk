"""Tests for app/gui/host_screen.py's _stop_button_enabled (project plan,
stage 9Д) - pure function, no QApplication needed.
"""

import pytest

from app.gui.host_screen import _stop_button_enabled


@pytest.mark.parametrize(
    ("password", "status", "expected"),
    [
        # Accepting strangers (password set) - always enabled, regardless
        # of whether anyone has actually connected yet.
        ("s3cret", "waiting", True),
        ("s3cret", "pending", True),
        ("s3cret", "connected", True),
        # Not accepting strangers, but a trusted device is live right now
        # (project plan, stage 9Д - the bug this fixes).
        (None, "connected_trusted", True),
        (None, "connected", True),
        # Not accepting strangers, nothing live either.
        (None, "waiting", False),
        (None, "pending", False),
        (None, "signaling_lost", False),
        (None, "failed", False),
    ],
)
def test_stop_button_enabled(password: str | None, status: str, expected: bool) -> None:
    assert _stop_button_enabled(password, status) is expected
