"""System tray icon (project plan, stage 8В, merged into 8Б).

Without this, "trusted devices can connect any time the app is running"
(stage 8Б) would mean a window has to stay visibly open at all times for
that to be useful - the whole point of merging in 8В's tray/autostart is
that it doesn't have to. Closing the main window (the 'X' button) minimizes
to tray instead of quitting; the only way to actually exit is the tray
menu's "Выход".
"""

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


class SystemTray(QSystemTrayIcon):
    """Wraps ``QSystemTrayIcon`` with KDDesk's context menu. ``window`` is
    shown/raised on double-click and by the "Показать окно" menu item;
    "Выход" is the only path that actually quits the application (see
    ``app/gui/__main__.py`` for the ``aboutToQuit``-driven cleanup that
    triggers)."""

    def __init__(self, app: QApplication, window: QWidget) -> None:
        super().__init__(_default_icon(app), app)
        self._app = app
        self._window = window
        self.setToolTip("KDDesk")

        menu = QMenu()
        show_action = menu.addAction("Показать окно")
        show_action.triggered.connect(self._show_window)
        quit_action = menu.addAction("Выход")
        quit_action.triggered.connect(app.quit)
        self.setContextMenu(menu)

        self.activated.connect(self._on_activated)

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self._show_window()

    def _show_window(self) -> None:
        self._window.show()
        self._window.raise_()
        self._window.activateWindow()
