"""Tests for app/gui/tray.py's pure text/state helpers (project plan,
stage 9Д). ``QSystemTrayIcon`` itself isn't exercised here - a real tray
icon may not be available on an offscreen CI platform at all, and none of
the logic worth pinning down needs one: ``SystemTray.set_active_session``
is a thin wrapper that just calls these three functions and applies the
result to Qt widgets.
"""

from app.gui.tray import _disconnect_menu_enabled, _disconnect_menu_text, _tray_tooltip


def test_disconnect_menu_text_no_session() -> None:
    assert _disconnect_menu_text(None) == "Разорвать подключение"


def test_disconnect_menu_text_with_device_id() -> None:
    assert _disconnect_menu_text("482915637") == "Разорвать подключение (482915637)"


def test_disconnect_menu_enabled_only_with_live_session() -> None:
    assert _disconnect_menu_enabled(None) is False
    assert _disconnect_menu_enabled("482915637") is True


def test_tray_tooltip_no_session() -> None:
    assert _tray_tooltip(None) == "KDDesk"


def test_tray_tooltip_with_device_id() -> None:
    assert _tray_tooltip("482915637") == "KDDesk — активна сессия: 482915637"
