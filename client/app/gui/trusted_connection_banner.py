"""Non-blocking "a trusted device just connected" banner (project plan,
stage 8Б), shown on the host screen when a controller connects via the
trust path (no password/popup - see HostSession's "connected_trusted"
status).

Deliberately NOT a ``QDialog`` (unlike ``confirm_dialog.py``) - the whole
point is that the session is already live and the screen is already being
shared; this only offers a few seconds to notice and reject it, it never
blocks anything. Auto-accepts (just hides) after a timeout - a plain
``QTimer`` countdown, same non-blocking pattern ``ConfirmDialog`` already
uses, no nested Qt event loop on top of qasync/AsyncBridge.
"""

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

_TIMEOUT_SECONDS = 5


class TrustedConnectionBanner(QWidget):
    """Hidden by default - call :meth:`show_for` when a trusted device
    connects. ``rejected`` fires if the user clicks "Отклонить" before the
    countdown runs out; letting the countdown expire just hides the banner
    without firing anything (the session keeps running either way - see
    HostScreen for what "rejected" actually does, this widget only reports
    the click).
    """

    rejected = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._remaining = _TIMEOUT_SECONDS
        self._device_id = ""

        self._message_label = QLabel("")
        reject_button = QPushButton("Отклонить")
        reject_button.clicked.connect(self._on_reject_clicked)

        layout = QHBoxLayout(self)
        layout.addWidget(self._message_label)
        layout.addWidget(reject_button)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)

        self.hide()

    def show_for(self, device_id: str) -> None:
        """(Re)starts the countdown for a newly-connected trusted device -
        safe to call again while already showing (a fresh connection
        replacing a just-closed one), just restarts the timer."""
        self._remaining = _TIMEOUT_SECONDS
        self._update_text(device_id)
        self._device_id = device_id
        self._timer.start(1000)
        self.show()

    def _update_text(self, device_id: str) -> None:
        self._message_label.setText(
            f"Подключилось доверенное устройство {device_id} "
            f"(автоматически, без пароля) - {self._remaining} с."
        )

    def _tick(self) -> None:
        self._remaining -= 1
        if self._remaining <= 0:
            self._timer.stop()
            self.hide()
            return
        self._update_text(self._device_id)

    def _on_reject_clicked(self) -> None:
        self._timer.stop()
        self.hide()
        self.rejected.emit()
