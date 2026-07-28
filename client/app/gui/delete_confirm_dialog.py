"""Non-blocking "delete this connection?" confirmation (project plan, stage
8Е.3). Deliberately follows ``password_dialog.py``'s pattern, not
``confirm_dialog.py``'s: ``QDialog.open()``, buttons call the built-in
``accept()``/``reject()`` rather than emitting ``answered`` directly, so a
programmatic ``.close()`` (e.g. the "Подключения" screen being torn down
while this dialog is still open) converges on the same ``rejected`` path a
"Отмена" click would - built-in ``QDialog`` behavior for a not-yet-resolved
dialog, not code this file has to write itself.
"""

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QDialog, QLabel, QPushButton, QVBoxLayout, QWidget


class DeleteConnectionDialog(QDialog):
    """``answered`` fires exactly once: ``True`` if the user confirmed
    deletion, ``False`` if cancelled (button or programmatic close)."""

    answered = Signal(bool)

    def __init__(self, device_id: str, revokes_trust: bool, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Удалить запись")
        self.setModal(True)
        self._resolved = False

        message = f"Удалить запись о подключении с устройством {device_id}?"
        if revokes_trust:
            message += " Доверие к этому устройству будет отозвано."

        delete_button = QPushButton("Удалить")
        delete_button.clicked.connect(self.accept)
        cancel_button = QPushButton("Отмена")
        cancel_button.clicked.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(message))
        layout.addWidget(delete_button)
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
