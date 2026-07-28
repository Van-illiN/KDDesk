"""Tests for client/app/autostart.py (project plan, stage 8В, merged into 8Б).

Windows-only (winreg), same skip pattern as test_keyboard_hook.py. Uses a
test-only registry value name (monkeypatched) under the real HKCU Run key -
exercises the actual winreg calls, but never touches the real "KDDesk"
autostart entry a genuine install might have set.
"""

import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only (winreg)")

if sys.platform == "win32":
    import winreg

    from app import autostart


@pytest.fixture(autouse=True)
def _isolated_value_name(monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.platform == "win32":
        monkeypatch.setattr(autostart, "_VALUE_NAME", "KDDeskTest")


def test_disabled_by_default() -> None:
    autostart.disable_autostart()  # clean slate regardless of prior test runs
    assert autostart.is_autostart_enabled() is False


def test_enable_then_is_enabled() -> None:
    autostart.enable_autostart()
    try:
        assert autostart.is_autostart_enabled() is True
    finally:
        autostart.disable_autostart()


def test_disable_after_enable() -> None:
    autostart.enable_autostart()
    autostart.disable_autostart()
    assert autostart.is_autostart_enabled() is False


def test_disable_when_never_enabled_does_not_raise() -> None:
    autostart.disable_autostart()
    autostart.disable_autostart()  # idempotent


def test_sync_rewrites_a_stale_command(monkeypatch: pytest.MonkeyPatch) -> None:
    # project plan, stage 8Г: a reinstall into a different folder (or a
    # move from a manual `uv run` launch to an installed build) leaves the
    # registry pointing at a command that no longer matches _command().
    monkeypatch.setattr(autostart, "_command", lambda: "stale-command")
    autostart.enable_autostart()
    try:
        monkeypatch.setattr(autostart, "_command", lambda: "fresh-command")
        autostart.sync_autostart_command()
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, autostart._RUN_KEY_PATH) as key:
            value, _ = winreg.QueryValueEx(key, autostart._VALUE_NAME)
        assert value == "fresh-command"
    finally:
        autostart.disable_autostart()


def test_sync_when_disabled_does_nothing() -> None:
    autostart.disable_autostart()
    autostart.sync_autostart_command()  # must not raise, must not (re-)enable
    assert autostart.is_autostart_enabled() is False
