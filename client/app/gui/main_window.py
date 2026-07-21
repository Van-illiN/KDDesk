"""Main GUI window: switches between the start/host/connect screens.

Uses a ``QStackedWidget`` - a Qt container that holds several child widgets
("pages") but shows only one at a time. Switching pages is just telling it
which child to display; nothing is destroyed/recreated on the page you're
leaving unless we explicitly remove it (see :meth:`_return_to_start`).
"""

import logging

from aiortc.mediastreams import MediaStreamTrack
from PySide6.QtWidgets import QStackedWidget, QWidget

from app.config import ClientConfig
from app.gui.async_bridge import AsyncBridge
from app.gui.connect_screen import ConnectScreen
from app.gui.host_screen import HostScreen
from app.gui.start_screen import StartScreen
from app.gui.viewer_window import ViewerWindow
from app.identity import DeviceIdentity
from app.webrtc.controller_session import ControllerSession
from app.webrtc.reconnecting_controller import ReconnectingController

logger = logging.getLogger(__name__)


class MainWindow(QStackedWidget):
    """Hosts the start/host/connect screens; the viewer is a separate
    top-level window (see :meth:`_open_viewer`), shown once a controller
    session actually receives video - this window hides itself meanwhile
    and comes back once the viewer is closed.

    ``_active_wrapper`` (the ``ReconnectingController``, stable across
    reconnects) and the per-attempt ``ControllerSession`` handed to
    :meth:`_open_viewer` are deliberately different objects (stage 6A) -
    stopping reconnect attempts entirely (user closes the viewer) has to go
    through the wrapper, while building each viewer window needs that
    attempt's own ``session.input_channel``.
    """

    def __init__(self, bridge: AsyncBridge, config: ClientConfig, identity: DeviceIdentity) -> None:
        super().__init__()
        self._bridge = bridge
        self._config = config
        self._identity = identity
        self.setWindowTitle("KDDesk")
        self.resize(480, 320)

        self._viewer: ViewerWindow | None = None
        self._active_wrapper: ReconnectingController | None = None

        self._start_screen = StartScreen()
        self._start_screen.host_requested.connect(self._show_host_screen)
        self._start_screen.connect_requested.connect(self._show_connect_screen)
        self.addWidget(self._start_screen)
        self.setCurrentWidget(self._start_screen)

    def _show_host_screen(self) -> None:
        screen = HostScreen(self._bridge, self._config.signaling_server, self._identity)
        screen.back_requested.connect(self._return_to_start)
        self.addWidget(screen)
        self.setCurrentWidget(screen)

    def _show_connect_screen(self) -> None:
        screen = ConnectScreen(self._bridge, self._config.signaling_server, self._identity)
        screen.back_requested.connect(self._return_to_start)
        screen.track_received.connect(self._open_viewer)
        screen.session_started.connect(self._track_active_wrapper)
        self.addWidget(screen)
        self.setCurrentWidget(screen)

    def _track_active_wrapper(self, wrapper: ReconnectingController) -> None:
        self._active_wrapper = wrapper

    def _open_viewer(self, session: ControllerSession, track: MediaStreamTrack) -> None:
        if self._viewer is not None:
            # Reconnect: replace the old window wholesale instead of trying
            # to hot-swap the track/input_channel inside the existing one -
            # fewer edge cases (stale QPixmap size, dangling references to
            # the old, now-closed DataChannel) than mutating a live window.
            old_viewer = self._viewer
            old_viewer.on_close = None  # this replacement isn't a user-initiated close
            old_viewer.close()
        viewer = ViewerWindow(self._bridge, session.input_channel, session.get_rtt)
        viewer.on_close = self._on_viewer_closed

        # Bugfix (stage 6A): without this, the host pressing "Остановить"
        # left this window frozen on the last frame forever - nothing ever
        # closed it, so the user had no way back to the connect screen
        # short of restarting the whole app. SessionEndMessage (see
        # ControllerSession/HostSession) tells us the host meant to end the
        # session, and closing the window here reuses the exact same
        # cleanup path (_on_viewer_closed) as the user closing it by hand.
        # session.on_session_ended fires from the background thread, so it
        # goes through a signal (close_requested) rather than calling the
        # Qt widget's close() directly.
        session.on_session_ended = viewer.close_requested.emit
        self._viewer = viewer
        viewer.start_consuming(track)
        viewer.show()
        self.hide()

    def _on_viewer_closed(self) -> None:
        # Bugfix (project plan, stage 7Ф): this used to call an @asyncSlot
        # coroutine method without keeping a reference to the Task it
        # returned ("Task was destroyed but it is pending!") - bridge.submit()
        # returns a concurrent.futures.Future tied to the background loop's
        # own thread, not this one, so there's no GUI-thread GC pressure on
        # it the way there was when this ran as a task on the shared
        # qasync loop right as this window's closeEvent was tearing things
        # down.
        if self._active_wrapper is not None:
            self._bridge.submit(self._active_wrapper.close())
            self._active_wrapper = None
        self._return_to_start()
        self.show()

    def _return_to_start(self) -> None:
        current: QWidget = self.currentWidget()
        self.setCurrentWidget(self._start_screen)
        if current is not self._start_screen:
            self.removeWidget(current)
            current.deleteLater()
