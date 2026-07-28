"""Non-blocking "the host wants a password" dialog (project plan, stage 8Е).

Uses ``QDialog.open()`` (not ``exec()``, which would nest a second Qt event
loop on top of qasync - same convention as ``confirm_dialog.py``). Answers
via built-in ``accept()``/``reject()`` rather than emitting ``answered``
directly from button clicks - this is the one thing that differs from
``ConfirmDialog``, and deliberately so: ``QDialog.close()`` called
*programmatically* (see ``MainWindow._on_connect_session_status_change`` -
the session ended while this dialog was still open) triggers ``reject()``
on its own (built-in ``QDialog`` behavior for a not-yet-accepted/rejected
dialog), so a programmatic close and the "Отмена" button converge on the
exact same path (``rejected`` -> ``answered.emit(None)``) instead of the
programmatic path silently never resolving ``answered`` at all.
"""

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QDialog, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget


class PasswordPromptDialog(QDialog):
    """``answered`` carries the password to try, or ``None`` if cancelled."""

    answered = Signal(object)  # str | None

    def __init__(
        self, attempts_remaining: int | None, is_retry: bool, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Требуется пароль")
        self.setModal(True)
        self._resolved = False

        message = "Хост запрашивает пароль."
        if is_retry:
            message = "Неверный пароль. " + message
        if attempts_remaining is not None:
            message += f" Осталось попыток: {attempts_remaining}."

        self._password_input = QLineEdit()
        self._password_input.setEchoMode(QLineEdit.EchoMode.Password)
        self._password_input.returnPressed.connect(self.accept)

        connect_button = QPushButton("Подключиться")
        connect_button.clicked.connect(self.accept)
        cancel_button = QPushButton("Отмена")
        cancel_button.clicked.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(message))
        layout.addWidget(self._password_input)
        layout.addWidget(connect_button)
        layout.addWidget(cancel_button)

        self.accepted.connect(self._on_accepted)
        self.rejected.connect(self._on_rejected)

    def _on_accepted(self) -> None:
        if not self._resolved:
            self._resolved = True
            self.answered.emit(self._password_input.text())

    def _on_rejected(self) -> None:
        if not self._resolved:
            self._resolved = True
            self.answered.emit(None)
