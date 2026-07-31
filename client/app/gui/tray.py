"""System tray icon (project plan, stage 8В, merged into 8Б).

Without this, "trusted devices can connect any time the app is running"
(stage 8Б) would mean a window has to stay visibly open at all times for
that to be useful - the whole point of merging in 8В's tray/autostart is
that it doesn't have to. Closing the main window (the 'X' button) minimizes
to tray instead of quitting; the only way to actually exit is the tray
menu's "Выход".
"""

from collections.abc import Callable

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMenu, QStyle, QSystemTrayIcon, QWidget

from app.paths import app_resource_path


def _default_icon(app: QApplication) -> QIcon:
    # Project plan, stage 8Г: uses a real icon if one has been dropped into
    # client/assets/ (see that directory's README.md) - falls back to a
    # standard Qt icon otherwise (same placeholder client/kddesk.spec's own
    # "icon=None" uses - see its comment), so this never breaks just
    # because no one has designed an icon yet.
    icon_path = app_resource_path("assets", "kddesk.ico")
    if icon_path.exists():
        return QIcon(str(icon_path))
    style = app.style()
    if style is not None:
        return style.standardIcon(QStyle.StandardPixmap.SP_ComputerIcon)
    return QIcon()


def _disconnect_menu_text(device_id: str | None) -> str:
    if device_id is None:
        return "Разорвать подключение"
    return f"Разорвать подключение ({device_id})"


def _disconnect_menu_enabled(device_id: str | None) -> bool:
    return device_id is not None


def _tray_tooltip(device_id: str | None) -> str:
    if device_id is None:
        return "KDDesk"
    return f"KDDesk — активна сессия: {device_id}"


class SystemTray(QSystemTrayIcon):
    """Wraps ``QSystemTrayIcon`` with KDDesk's context menu. ``window`` is
    shown/raised on double-click and by the "Показать окно" menu item;
    "Выход" is the only path that actually quits the application (see
    ``app/gui/__main__.py`` for the ``aboutToQuit``-driven cleanup that
    triggers).

    Project plan, stage 9Д: also exposes "Разорвать подключение" so a live
    session (stranger or trusted device) can be ended without opening the
    window - the tray doesn't know about ``HostSession``/``AsyncBridge``
    itself (``on_disconnect`` is a plain callback assembled in
    ``app/gui/__main__.py``, which has both in scope), and doesn't
    subscribe to session status on its own either - ``MainWindow`` calls
    :meth:`set_active_session` from its own status subscription instead
    (see its docstring for why subscriptions live there: it's the object
    that outlives screen switches, not a widget that gets destroyed and
    recreated).
    """

    def __init__(
        self, app: QApplication, window: QWidget, on_disconnect: Callable[[], None] | None = None
    ) -> None:
        super().__init__(_default_icon(app), app)
        self._app = app
        self._window = window
        self._on_disconnect = on_disconnect
        self.setToolTip(_tray_tooltip(None))

        menu = QMenu()
        show_action = menu.addAction("Показать окно")
        show_action.triggered.connect(self._show_window)
        self._disconnect_action = menu.addAction(_disconnect_menu_text(None))
        self._disconnect_action.setEnabled(_disconnect_menu_enabled(None))
        self._disconnect_action.triggered.connect(self._on_disconnect_triggered)
        quit_action = menu.addAction("Выход")
        quit_action.triggered.connect(app.quit)
        self.setContextMenu(menu)

        self.activated.connect(self._on_activated)

    def set_active_session(self, device_id: str | None) -> None:
        """Called by ``MainWindow`` whenever the host session's status
        changes - ``device_id`` is the connected device's ID while a
        session is live (``"connected"``/``"connected_trusted"``), or
        ``None`` otherwise."""
        self._disconnect_action.setText(_disconnect_menu_text(device_id))
        self._disconnect_action.setEnabled(_disconnect_menu_enabled(device_id))
        self.setToolTip(_tray_tooltip(device_id))

    def _on_disconnect_triggered(self) -> None:
        if self._on_disconnect is not None:
            self._on_disconnect()

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self._show_window()

    def _show_window(self) -> None:
        self._window.show()
        self._window.raise_()
        self._window.activateWindow()
