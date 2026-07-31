"""Host screen: shows this device's ID, connection status, and toggles for
allow-control and manual connection confirmation.

Project plan, stage 8Б (merged with 8В): ``HostSession`` is now owned and
started by ``MainWindow`` once, for the whole app run (registered with the
signaling server at launch) - this widget is a *view* into that shared,
already-running session, not its owner any more. "Начать"/"Остановить"
just toggle whether strangers (password) are admitted; trusted devices
connect independent of either and independent of whether this screen is
even showing. Status updates and the confirmation popup are wired on
``MainWindow`` instead of here now too - see its docstring for why a
transient screen (destroyed on "Назад") can't safely own a callback a
persistent session might invoke at any time, including while this screen
doesn't exist.
"""

import logging

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from app.gui.async_bridge import AsyncBridge
from app.gui.trusted_connection_banner import TrustedConnectionBanner
from app.identity import DeviceIdentity
from app.webrtc.host_session import HostSession

logger = logging.getLogger(__name__)


def _format_for_display(device_id: str) -> str:
    """Groups a 9-digit device ID into 3s for readability - "482915637"
    becomes "482 915 637" (project plan, stage 8А). Purely cosmetic: the
    stored/copied/transmitted ID never has spaces in it."""
    return " ".join(device_id[i : i + 3] for i in range(0, len(device_id), 3))


def _stop_button_enabled(password: str | None, status: str) -> bool:
    """Whether "Остановить" should be clickable (project plan, stage 9Д).

    Bugfix: this used to be the same flag as "are we accepting new
    strangers" (``password is not None``) - but a trusted device (stage
    8Б) connects with no password at all, which left the button disabled
    exactly when it was needed most (no way for the host to end a trusted
    session without exiting the whole app). The two questions are
    independent: "accepting strangers" genuinely is about the password,
    but "is there a live session to stop" is about ``current_status``.
    """
    return password is not None or status in ("connected", "connected_trusted")


class HostScreen(QWidget):
    # Just navigation now - the session keeps running (see class docstring).
    back_requested = Signal()

    def __init__(
        self, bridge: AsyncBridge, host_session: HostSession, identity: DeviceIdentity
    ) -> None:
        super().__init__()
        self._bridge = bridge
        self._host_session = host_session
        self._identity = identity

        self._id_label = QLabel(f"<h1>{_format_for_display(identity.device_id)}</h1>")
        copy_button = QPushButton("Скопировать ID")
        copy_button.clicked.connect(self._copy_id)

        self._banner = TrustedConnectionBanner(self)
        self._banner.rejected.connect(self._on_banner_rejected)

        # Project plan, stage 8Ж: generated once for this process's whole
        # lifetime (see HostSession.session_password's docstring) - shown
        # read-only, not typed. Manual entry of a persistent password isn't
        # offered any more; permanent access is what trusted devices (8Б)
        # are for.
        self._password_label = QLabel(f"<h2>{host_session.session_password}</h2>")
        copy_password_button = QPushButton("Скопировать пароль")
        copy_password_button.clicked.connect(self._copy_password)

        self._start_button = QPushButton("Начать")
        self._start_button.setToolTip(
            "Начать приём подключений от незнакомцев с паролем, показанным выше"
        )
        self._start_button.clicked.connect(self._start)

        self._status_label = QLabel("")

        self._allow_control_checkbox = QCheckBox("Разрешить управление моим компьютером")
        self._allow_control_checkbox.setChecked(host_session.allow_control)
        self._allow_control_checkbox.toggled.connect(self._on_allow_control_toggled)

        self._require_confirmation_checkbox = QCheckBox("Подтверждать подключения вручную")
        self._require_confirmation_checkbox.setChecked(host_session.require_confirmation)
        self._require_confirmation_checkbox.toggled.connect(self._on_require_confirmation_toggled)

        self._stop_button = QPushButton("Остановить")
        self._stop_button.setToolTip(
            "Перестаёт принимать новых незнакомцев и завершает текущее "
            "подключение - доверенные устройства продолжают работать"
        )
        self._stop_button.clicked.connect(self._stop_session)

        back_button = QPushButton("Назад")
        back_button.clicked.connect(self.back_requested.emit)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Твой ID (дай его тому, кто хочет посмотреть на твой экран):"))
        layout.addWidget(self._id_label)
        layout.addWidget(copy_button)
        layout.addWidget(self._banner)
        layout.addWidget(
            QLabel(
                "Пароль для незнакомцев (сгенерирован автоматически, "
                "действует до перезапуска приложения):"
            )
        )
        layout.addWidget(self._password_label)
        layout.addWidget(copy_password_button)
        layout.addWidget(self._start_button)
        layout.addWidget(self._status_label)
        layout.addWidget(self._allow_control_checkbox)
        layout.addWidget(self._require_confirmation_checkbox)
        layout.addWidget(self._stop_button)
        layout.addWidget(back_button)
        layout.addStretch()

        self.apply_status(*host_session.current_status)

    def _sync_controls_to_session(self) -> None:
        accepting = self._host_session.password is not None
        self._start_button.setEnabled(not accepting)
        self._allow_control_checkbox.setEnabled(accepting)
        self._require_confirmation_checkbox.setEnabled(accepting)
        self._stop_button.setEnabled(
            _stop_button_enabled(self._host_session.password, self._host_session.current_status[0])
        )

    def _start(self) -> None:
        if self._host_session.password is not None:
            return
        self._host_session.password = self._host_session.session_password
        self._sync_controls_to_session()

    def _copy_password(self) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self._host_session.session_password)

    def apply_status(self, status: str, detail: str | None) -> None:
        """Called by ``MainWindow`` (project plan, stage 8Б) whenever the
        shared ``HostSession``'s status changes and this screen happens to
        be the one currently shown - see the class docstring for why the
        subscription itself lives there instead of here."""
        if status in ("connected", "connected_trusted"):
            self._status_label.setText(f"Подключён контроллер: {detail}")
            if status == "connected_trusted" and detail is not None:
                self._banner.show_for(detail)
        elif status == "pending":
            self._status_label.setText(
                f"Запрос на подключение от {detail} - подтверди во всплывающем окне"
            )
        elif status == "signaling_lost":
            self._status_label.setText("Нет связи с сервером, переподключение...")
        elif status == "failed":
            # Registration itself was refused (project plan, stage 8А) -
            # rare (this device_id is somehow live under a different key)
            # and, unlike before stage 8Б, not specific to this screen:
            # the whole app's trusted-device listening is down too, not
            # just stranger-hosting. Still shown here since this is where
            # the user is most likely looking for it.
            self._status_label.setText(detail or "Не удалось зарегистрироваться на сервере.")
        else:
            self._status_label.setText("Ожидание подключения...")
        self._sync_controls_to_session()

    def _copy_id(self) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self._identity.device_id)

    def _on_allow_control_toggled(self, checked: bool) -> None:
        self._host_session.allow_control = checked

    def _on_require_confirmation_toggled(self, checked: bool) -> None:
        self._host_session.require_confirmation = checked

    def _stop_session(self) -> None:
        self._host_session.password = None
        self._bridge.submit(self._host_session.stop_session())
        self._sync_controls_to_session()

    def _on_banner_rejected(self) -> None:
        # Rejects only this one session - trust itself isn't revoked
        # (project plan, stage 8Б: a one-off rejection isn't the same as
        # untrusting the device permanently).
        self._bridge.submit(self._host_session.stop_session())
