"""Start screen: choose a mode (share screen / connect / see history).

Project plan, stage 7Г: the signaling server address and this device's ID
used to be plain text fields here (left over from stage 4, before a VPS
existed) - a production, AnyDesk-like build shouldn't show either to a
regular user at all. Both are decided by app/config.py now (env-var
overrides for developers only); see MainWindow for where they're actually
resolved and handed to HostScreen/ConnectScreen.
"""

import sys

from PySide6.QtCore import QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QCheckBox, QLabel, QPushButton, QVBoxLayout, QWidget

from app.logging_config import log_directory
from app.version import __version__


class StartScreen(QWidget):
    """First screen shown. Emits one of three Qt "signals" depending on
    which button the user clicks.

    A Qt signal is just a named event a widget can "emit" (fire) with some
    data attached; other code "connects" a function to it to react - this
    is how Qt widgets talk to the rest of the app without needing to know
    who's listening. Here, MainWindow connects to all three signals to
    decide which screen to show next.
    """

    host_requested = Signal()
    connect_requested = Signal()
    connections_requested = Signal()  # project plan, stage 8Б - trust/history screen

    def __init__(self) -> None:
        super().__init__()

        host_button = QPushButton("Поделиться экраном")
        host_button.clicked.connect(self.host_requested.emit)

        connect_button = QPushButton("Подключиться")
        connect_button.clicked.connect(self.connect_requested.emit)

        connections_button = QPushButton("Подключения")
        connections_button.setToolTip("История подключений и доверенные устройства")
        connections_button.clicked.connect(self.connections_requested.emit)

        logs_button = QPushButton("Папка логов")
        logs_button.setToolTip("Открыть папку с файлом лога - пригодится, если что-то не работает")
        logs_button.clicked.connect(self._open_logs_folder)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("<h2>KDDesk</h2>"))
        layout.addWidget(host_button)
        layout.addWidget(connect_button)
        layout.addWidget(connections_button)
        layout.addWidget(logs_button)

        # Project plan, stage 8В: only meaningful on Windows (winreg) - no
        # settings screen exists yet, so this is the least-bad place for a
        # single checkbox until one does.
        if sys.platform == "win32":
            from app.autostart import is_autostart_enabled

            autostart_checkbox = QCheckBox("Запускать с Windows")
            autostart_checkbox.setChecked(is_autostart_enabled())
            autostart_checkbox.toggled.connect(self._on_autostart_toggled)
            layout.addWidget(autostart_checkbox)

        layout.addStretch()

        version_label = QLabel(f"v{__version__}")
        version_label.setStyleSheet("color: gray;")
        layout.addWidget(version_label)

    def _on_autostart_toggled(self, checked: bool) -> None:
        from app.autostart import disable_autostart, enable_autostart

        if checked:
            enable_autostart()
        else:
            disable_autostart()

    def _open_logs_folder(self) -> None:
        directory = log_directory()
        directory.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))
