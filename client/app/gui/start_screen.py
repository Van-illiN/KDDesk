"""Start screen: choose a mode (share screen / connect).

Project plan, stage 7Г: the signaling server address and this device's ID
used to be plain text fields here (left over from stage 4, before a VPS
existed) - a production, AnyDesk-like build shouldn't show either to a
regular user at all. Both are decided by app/config.py now (env-var
overrides for developers only); see MainWindow for where they're actually
resolved and handed to HostScreen/ConnectScreen.
"""

from PySide6.QtCore import QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QLabel, QPushButton, QVBoxLayout, QWidget

from app.logging_config import log_directory


class StartScreen(QWidget):
    """First screen shown. Emits one of two Qt "signals" depending on which
    button the user clicks.

    A Qt signal is just a named event a widget can "emit" (fire) with some
    data attached; other code "connects" a function to it to react - this
    is how Qt widgets talk to the rest of the app without needing to know
    who's listening. Here, MainWindow connects to both signals to decide
    which screen to show next.
    """

    host_requested = Signal()
    connect_requested = Signal()

    def __init__(self) -> None:
        super().__init__()

        host_button = QPushButton("Поделиться экраном")
        host_button.clicked.connect(self.host_requested.emit)

        connect_button = QPushButton("Подключиться")
        connect_button.clicked.connect(self.connect_requested.emit)

        logs_button = QPushButton("Папка логов")
        logs_button.setToolTip("Открыть папку с файлом лога - пригодится, если что-то не работает")
        logs_button.clicked.connect(self._open_logs_folder)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("<h2>KDDesk</h2>"))
        layout.addWidget(host_button)
        layout.addWidget(connect_button)
        layout.addWidget(logs_button)
        layout.addStretch()

    def _open_logs_folder(self) -> None:
        directory = log_directory()
        directory.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))
