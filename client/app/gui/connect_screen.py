"""Connect screen: enter a host's device ID and connect to it. The actual
WebRTC/signaling work is done by ControllerSession, wrapped in
ReconnectingController for automatic reconnect after a drop (see
app/webrtc/reconnecting_controller.py) - this widget only displays status
and hands off to MainWindow once video starts flowing.
"""

import logging

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget

from app.gui.async_bridge import AsyncBridge
from app.identity import DeviceIdentity
from app.webrtc.reconnecting_controller import ReconnectingController
from app.webrtc.signaling_hub import SignalingHub

logger = logging.getLogger(__name__)


class ConnectScreen(QWidget):
    """Lets the user enter a host ID and connect.

    All WebRTC/signaling work (``ReconnectingController``/
    ``ControllerSession``) runs on ``AsyncBridge``'s background thread
    (project plan, stage 7Ф) - button clicks submit coroutines to it instead
    of running directly as a slot; callbacks coming back the other way go
    through Qt signals instead of plain callables, since a plain function
    call from the background thread into GUI-thread Qt widgets isn't safe.

    ``track_received`` fires on every successful (re)connect, not just the
    first connect - carries the live ``ControllerSession`` and the incoming
    video track together (a generically-typed ``object`` signal still loses
    nothing here since MainWindow's slot immediately narrows it back).

    ``session_started`` fires once, synchronously, right when the
    ``ReconnectingController`` wrapper is created - MainWindow needs that
    reference (separate from ``track_received``'s per-attempt
    ``ControllerSession``) so it can stop reconnect attempts entirely when
    the user closes the viewer window, rather than just closing whichever
    underlying session happens to be active at that moment.
    """

    back_requested = Signal()
    track_received = Signal(object, object)  # ControllerSession, MediaStreamTrack
    session_started = Signal(object)  # ReconnectingController
    # Project plan, stage 8Е: lets MainWindow know when the underlying
    # session reaches a terminal status, so it can close a still-open
    # password dialog/stale viewer window - see
    # MainWindow._on_connect_session_status_change. Separate from the
    # private _status_changed below (that one just updates this screen's
    # own label); this one is public and forwarded unconditionally.
    session_status_changed = Signal(str, str)

    _status_changed = Signal(str, str)

    def __init__(
        self,
        bridge: AsyncBridge,
        hub: SignalingHub,
        identity: DeviceIdentity,
        initial_target_id: str | None = None,
    ) -> None:
        super().__init__()
        self._bridge = bridge
        # The process's one signaling connection, taken from the HostSession
        # that owns it (project plan, stage 9З). Deliberately a hub and not a
        # server URL: this screen has no way to build a second connection, so
        # the "host and controller evict each other on the server" defect
        # cannot be reintroduced here by an argument quietly going missing.
        self._hub = hub
        self._identity = identity
        self._session: ReconnectingController | None = None
        # Bugfix (project plan, stage 7.1): nothing used to stop a second
        # click on "Подключиться" while the first attempt's _connect() was
        # still running - see ControllerSession.start()'s docstring for the
        # AttributeError that produced. Disabling the button/inputs closes
        # this off at the source; controller_session.py's own fix is what
        # makes a concurrent stop() (e.g. from "Назад" instead) safe too.
        self._connecting = False

        self._target_id_input = QLineEdit()
        self._target_id_input.setPlaceholderText("ID хоста")
        self._target_id_input.returnPressed.connect(self._on_connect_clicked)

        self._password_input = QLineEdit()
        self._password_input.setEchoMode(QLineEdit.EchoMode.Password)
        self._password_input.setPlaceholderText("Пароль хоста")
        self._password_input.returnPressed.connect(self._on_connect_clicked)

        self._connect_button = QPushButton("Подключиться")
        self._connect_button.clicked.connect(self._on_connect_clicked)

        self._status_label = QLabel("")

        back_button = QPushButton("Назад")
        back_button.clicked.connect(self._go_back)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Введи ID устройства, к которому хочешь подключиться:"))
        layout.addWidget(self._target_id_input)
        layout.addWidget(self._password_input)
        layout.addWidget(self._connect_button)
        layout.addWidget(self._status_label)
        layout.addWidget(back_button)
        layout.addStretch()

        self._status_changed.connect(self._on_status_change)

        if initial_target_id is not None:
            # Double-clicked a tile on the "Подключения" screen (project
            # plan, stage 8Е.3) - pre-fill and connect right away, no
            # password needed up front either way (stage 8Е.2 already made
            # it optional; the host asks interactively if it needs one).
            # Deferred via singleShot(0, ...) rather than calling directly
            # here - safer than reaching into a not-yet-fully-constructed
            # screen's own click handler from inside its own __init__.
            self._target_id_input.setText(initial_target_id)
            QTimer.singleShot(0, self._on_connect_clicked)

    def _set_connect_controls_enabled(self, enabled: bool) -> None:
        self._connect_button.setEnabled(enabled)
        self._target_id_input.setEnabled(enabled)
        # A disabled QLineEdit doesn't accept focus/keyboard input, so this
        # also stops returnPressed from bypassing the disabled button above.
        self._password_input.setEnabled(enabled)

    def _on_status_change(self, status: str, message: str) -> None:
        self._status_label.setText(message)
        if status in ("failed", "cancelled"):
            self._connecting = False
            self._set_connect_controls_enabled(True)
        self.session_status_changed.emit(status, message)

    def _on_connect_clicked(self) -> None:
        if self._connecting:
            return
        # Device IDs are shown grouped in 3s on the host's screen (project
        # plan, stage 8А) - accept the ID typed either way, spaces or not.
        target_id = "".join(self._target_id_input.text().split())
        # Optional as of project plan, stage 8Е: a trusted device never
        # needs one at all, and a stranger is now asked interactively only
        # if/when the host actually requires it (see
        # ControllerSession.on_password_required) - an empty field is no
        # longer an error, just "nothing to try first".
        password = self._password_input.text() or None
        if not target_id:
            self._status_label.setText("Введи ID хоста.")
            return
        self._connecting = True
        self._set_connect_controls_enabled(False)
        self._status_label.setText("Подключение...")
        self._bridge.submit(self._connect(target_id, password))

    async def _connect(self, target_id: str, password: str | None) -> None:
        if self._session is not None:
            # Bugfix (stage 6A): a previous failed/ended attempt's wrapper
            # was left alive here before this fix - starting the new attempt
            # without closing the old one first left its signaling
            # connection open under the same device_id, colliding with the
            # new one (the server replaces same-id connections - see
            # ConnectionManager.register()). Awaiting the close here, before
            # building the new wrapper, keeps that ordering guaranteed even
            # though this whole coroutine now runs on the background thread.
            await self._session.close()
            self._session = None

        wrapper = ReconnectingController(self._hub, self._identity, target_id, password)
        # Plain attribute, not a Qt signal: never touches a widget, and a
        # single reference assignment is atomic under the GIL - a GUI-thread
        # read (_go_back) racing this write can only ever see the old or the
        # new wrapper, never a torn value.
        self._session = wrapper
        self.session_started.emit(wrapper)

        wrapper.on_status_change = self._status_changed.emit
        wrapper.on_track = self.track_received.emit
        await wrapper.start()

    def _go_back(self) -> None:
        if self._session is not None:
            self._bridge.submit(self._session.close())
            self._session = None
        self.back_requested.emit()
