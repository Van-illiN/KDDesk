"""Non-blocking "allow this connection?" dialog shown on the host when a
controller's offer arrives and manual confirmation is required (host_screen.py).

Uses ``QDialog.open()`` (application-modal, but does NOT start a nested Qt
event loop) instead of ``exec()`` (which does) - staying consistent with the
rest of the GUI, which never re-enters Qt's event loop from inside a slot.
Pure Qt: the answer is delivered via the ``answered`` signal rather than an
``asyncio.Future`` (project plan, stage 7Ф) - the GUI thread doesn't run an
asyncio loop of its own any more (see app/gui/async_bridge.py), so
``HostScreen`` is the one that bridges this signal back to the awaiting
coroutine on the network thread.
"""

from PySide6.QtCore import QTimer, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QDialog, QLabel, QPushButton, QVBoxLayout, QWidget

_TIMEOUT_SECONDS = 30


class ConfirmDialog(QDialog):
    """Shows for up to 30s, then resolves to ``False`` (deny) if ignored."""

    answered = Signal(bool)

    def __init__(self, sender_id: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Входящее подключение")
        self.setModal(True)

        self._resolved = False
        self._remaining = _TIMEOUT_SECONDS

        message_label = QLabel(f"Разрешить подключение от {sender_id}?")
        self._countdown_label = QLabel(self._countdown_text())

        yes_button = QPushButton("Да")
        yes_button.clicked.connect(lambda: self._resolve(True))
        no_button = QPushButton("Нет")
        no_button.clicked.connect(lambda: self._resolve(False))

        layout = QVBoxLayout(self)
        layout.addWidget(message_label)
        layout.addWidget(self._countdown_label)
        layout.addWidget(yes_button)
        layout.addWidget(no_button)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(1000)

    def _countdown_text(self) -> str:
        return f"Автоматический отказ через {self._remaining} с."

    def _tick(self) -> None:
        self._remaining -= 1
        self._countdown_label.setText(self._countdown_text())
        if self._remaining <= 0:
            self._resolve(False)

    def _resolve(self, allowed: bool) -> None:
        if not self._resolved:
            self._resolved = True
            self.answered.emit(allowed)
        self._timer.stop()
        self.close()

    def closeEvent(self, event: QCloseEvent) -> None:
        self._resolve(False)  # closing the window (e.g. the 'X' button) also counts as "no"
        super().closeEvent(event)
