"""Host screen: shows this device's ID, connection status, and toggles for
allow-control and manual connection confirmation. All the actual WebRTC/
signaling work is done by HostSession (app/webrtc/host_session.py) - this
widget only displays its status and reacts to button clicks.
"""

import asyncio
import concurrent.futures
import logging

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from app.gui.async_bridge import AsyncBridge
from app.gui.confirm_dialog import ConfirmDialog
from app.identity import DeviceIdentity
from app.webrtc.host_session import HostSession

logger = logging.getLogger(__name__)


def _format_for_display(device_id: str) -> str:
    """Groups a 9-digit device ID into 3s for readability - "482915637"
    becomes "482 915 637" (project plan, stage 8А). Purely cosmetic: the
    stored/copied/transmitted ID never has spaces in it."""
    return " ".join(device_id[i : i + 3] for i in range(0, len(device_id), 3))


class HostScreen(QWidget):
    """Registers as a host and displays its status.

    All WebRTC/signaling work (``HostSession``) runs on ``AsyncBridge``'s
    background thread (project plan, stage 7Ф) - button clicks submit
    coroutines to it (``self._bridge.submit(...)``) instead of running
    directly as a slot the way ``qasync.asyncSlot`` used to; status/track/
    confirmation callbacks coming the other way go through Qt signals
    (``self._status_changed.emit`` etc.), since a plain function call
    from the background thread into GUI-thread Qt widgets isn't safe.

    A password is required before hosting can start at all (project plan,
    stage 5) - the "Начать" button stays disabled until the field is
    non-empty, and HostSession isn't even constructed until it's clicked.
    """

    back_requested = Signal()  # user fully stopped and wants the start screen back

    # Re-emissions of HostSession's plain-callable callbacks, so they can be
    # invoked directly from the background thread (self._x.emit) and still
    # land on this (GUI-thread) widget's slots via Qt's thread-safe, auto-
    # queuing signal delivery.
    _status_changed = Signal(str, object)
    _confirm_requested = Signal(str, object)  # sender_id, concurrent.futures.Future[bool]

    def __init__(self, bridge: AsyncBridge, server: str, identity: DeviceIdentity) -> None:
        super().__init__()
        self._bridge = bridge
        self._server = server
        self._identity = identity
        self._session: HostSession | None = None

        self._id_label = QLabel(f"<h1>{_format_for_display(self._identity.device_id)}</h1>")
        copy_button = QPushButton("Скопировать ID")
        copy_button.clicked.connect(self._copy_id)

        self._password_input = QLineEdit()
        self._password_input.setEchoMode(QLineEdit.EchoMode.Password)
        self._password_input.setPlaceholderText("Пароль (обязателен, никуда не сохраняется)")
        self._password_input.textChanged.connect(self._update_start_enabled)
        self._password_input.returnPressed.connect(self._start)

        self._start_button = QPushButton("Начать")
        self._start_button.setEnabled(False)
        self._start_button.setToolTip("Введи пароль, чтобы начать хостинг")
        self._start_button.clicked.connect(self._start)

        self._status_label = QLabel("")

        self._allow_control_checkbox = QCheckBox("Разрешить управление моим компьютером")
        self._allow_control_checkbox.toggled.connect(self._on_allow_control_toggled)
        self._allow_control_checkbox.setEnabled(False)

        self._require_confirmation_checkbox = QCheckBox("Подтверждать подключения вручную")
        self._require_confirmation_checkbox.setChecked(True)
        self._require_confirmation_checkbox.toggled.connect(self._on_require_confirmation_toggled)
        self._require_confirmation_checkbox.setEnabled(False)

        self._stop_button = QPushButton("Остановить")
        self._stop_button.setToolTip(
            "Разрывает текущее подключение, но остаётся видимым для нового"
        )
        self._stop_button.clicked.connect(self._stop_session)
        self._stop_button.setEnabled(False)

        back_button = QPushButton("Назад")
        back_button.clicked.connect(self._go_back)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Твой ID (дай его тому, кто хочет посмотреть на твой экран):"))
        layout.addWidget(self._id_label)
        layout.addWidget(copy_button)
        layout.addWidget(self._password_input)
        layout.addWidget(self._start_button)
        layout.addWidget(self._status_label)
        layout.addWidget(self._allow_control_checkbox)
        layout.addWidget(self._require_confirmation_checkbox)
        layout.addWidget(self._stop_button)
        layout.addWidget(back_button)
        layout.addStretch()

        self._status_changed.connect(self._on_status_change)
        self._confirm_requested.connect(self._show_confirm_dialog)

    def _update_start_enabled(self, text: str) -> None:
        self._start_button.setEnabled(bool(text.strip()) and self._session is None)

    def _start(self) -> None:
        password = self._password_input.text()
        if not password or self._session is not None:
            return

        session = HostSession(
            self._server,
            self._identity.device_id,
            password,
            public_key_fingerprint=self._identity.fingerprint(),
        )
        session.on_status_change = self._status_changed.emit
        session.on_connect_request = self._confirm_connection
        session.require_confirmation = self._require_confirmation_checkbox.isChecked()
        # Bugfix (project plan, stage 7.1): only require_confirmation was
        # synced here - allow_control stayed at its HostSession default
        # (False) every time a fresh session was created, even with the
        # checkbox visibly checked from a previous run, since
        # _on_allow_control_toggled only fires on the *next* toggle, not
        # when a new session is built under an already-checked checkbox.
        session.allow_control = self._allow_control_checkbox.isChecked()
        self._session = session

        self._password_input.setEnabled(False)
        self._start_button.setEnabled(False)
        self._allow_control_checkbox.setEnabled(True)
        self._require_confirmation_checkbox.setEnabled(True)
        self._stop_button.setEnabled(True)

        self._bridge.submit(session.start())

    async def _confirm_connection(self, sender_id: str) -> bool:
        # Called from HostSession._on_offer, running on the background
        # thread - the dialog itself has to be built on the GUI thread, so
        # this hands off through a signal and waits for the GUI thread's
        # answer via a concurrent.futures.Future (thread-safe to resolve
        # from either side), rather than touching Qt directly here.
        future: concurrent.futures.Future[bool] = concurrent.futures.Future()
        self._confirm_requested.emit(sender_id, future)
        return await asyncio.wrap_future(future, loop=self._bridge.loop)

    def _show_confirm_dialog(
        self, sender_id: str, future: "concurrent.futures.Future[bool]"
    ) -> None:
        dialog = ConfirmDialog(sender_id, self)

        def on_answered(allowed: bool) -> None:
            if not future.done():
                future.set_result(allowed)

        dialog.answered.connect(on_answered)
        dialog.open()

    def _on_status_change(self, status: str, detail: str | None) -> None:
        if status == "connected":
            self._status_label.setText(f"Подключён контроллер: {detail}")
        elif status == "pending":
            self._status_label.setText(
                f"Запрос на подключение от {detail} - подтверди во всплывающем окне"
            )
        elif status == "signaling_lost":
            self._status_label.setText("Нет связи с сервером, переподключение...")
        elif status == "failed":
            # Project plan, stage 8А: registration was refused (e.g. this
            # device_id is already live elsewhere) - show the server's
            # message and go back to "not hosting", same buttons as before
            # ever clicking "Начать". No auto-generated new ID - the whole
            # point of this stage is a stable one.
            self._status_label.setText(detail or "Не удалось начать хостинг.")
            self._session = None
            self._password_input.setEnabled(True)
            self._start_button.setEnabled(bool(self._password_input.text().strip()))
            self._allow_control_checkbox.setEnabled(False)
            self._require_confirmation_checkbox.setEnabled(False)
            self._stop_button.setEnabled(False)
        else:
            self._status_label.setText("Ожидание подключения...")

    def _copy_id(self) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self._identity.device_id)

    def _on_allow_control_toggled(self, checked: bool) -> None:
        if self._session is not None:
            self._session.allow_control = checked

    def _on_require_confirmation_toggled(self, checked: bool) -> None:
        if self._session is not None:
            self._session.require_confirmation = checked

    def _stop_session(self) -> None:
        if self._session is not None:
            self._bridge.submit(self._session.stop_session())

    def _go_back(self) -> None:
        if self._session is not None:
            self._bridge.submit(self._session.shutdown())
        self.back_requested.emit()
