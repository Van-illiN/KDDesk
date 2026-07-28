"""Non-blocking "an active session will be dropped" confirmation, shown
when the user clicks "Обновить" while a session (incoming or outgoing) is
live (project plan, stage 8Д.1).

Follows ``app/gui/delete_confirm_dialog.py``'s pattern (``QDialog.open()``,
buttons call the built-in ``accept()``/``reject()`` rather than emitting
``answered`` directly, so a programmatic ``.close()`` converges on the same
``rejected`` path a "Отмена" click would).
"""

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QDialog, QLabel, QPushButton, QVBoxLayout, QWidget


class UpdateConfirmDialog(QDialog):
    """``answered`` fires exactly once: ``True`` if the user confirmed
    proceeding with the update, ``False`` if cancelled (button or
    programmatic close)."""

    answered = Signal(bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Обновление KDDesk")
        self.setModal(True)
        self._resolved = False

        message = QLabel(
            "Активное подключение будет разорвано, чтобы установить обновление. Продолжить?"
        )

        update_button = QPushButton("Обновить")
        update_button.clicked.connect(self.accept)
        cancel_button = QPushButton("Отмена")
        cancel_button.clicked.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(message)
        layout.addWidget(update_button)
        layout.addWidget(cancel_button)

        self.accepted.connect(self._on_accepted)
        self.rejected.connect(self._on_rejected)

    def _on_accepted(self) -> None:
        if not self._resolved:
            self._resolved = True
            self.answered.emit(True)

    def _on_rejected(self) -> None:
        if not self._resolved:
            self._resolved = True
            self.answered.emit(False)
