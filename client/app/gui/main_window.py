"""Main GUI window: switches between the start/host/connect/connections
screens; the viewer is a separate top-level window (see :meth:`_open_viewer`).

Project plan, stage 8Б (merged with 8В): also owns the app-lifetime
``HostSession``/``TrustStore`` and the system tray. ``HostSession.
on_status_change``/``on_connect_request`` are wired here, once, for the
whole app run - not by ``HostScreen`` any more, because the session itself
now outlives any one screen (registered at launch, listening for trusted
devices regardless of which screen is showing or whether the window is
even visible). A transient screen destroyed by ``deleteLater()`` on
"Назад" can't safely be the thing a persistent session calls back into at
an arbitrary later time; ``MainWindow`` forwards status changes to
whichever ``HostScreen`` happens to be currently shown (if any -
``self._host_screen``), and always owns the confirmation popup itself
(parented to ``MainWindow``, shown regardless of the active screen, and
raising the window out of the tray if it's hidden - see
:meth:`show_from_tray`) so a stranger's connection request is never
silently missed just because the user wasn't looking at the host screen.
"""

import asyncio
import concurrent.futures
import logging
from pathlib import Path

from aiortc.mediastreams import MediaStreamTrack
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication, QStackedWidget, QVBoxLayout, QWidget
from update_manifest import UpdateManifest

from app.config import ClientConfig
from app.gui.async_bridge import AsyncBridge
from app.gui.confirm_dialog import ConfirmDialog
from app.gui.connect_screen import ConnectScreen
from app.gui.connections_screen import ConnectionsScreen
from app.gui.host_screen import HostScreen
from app.gui.password_dialog import PasswordPromptDialog
from app.gui.start_screen import StartScreen
from app.gui.tray import SystemTray
from app.gui.update_banner import UpdateBanner
from app.gui.update_confirm_dialog import UpdateConfirmDialog
from app.gui.viewer_window import ViewerWindow
from app.identity import DeviceIdentity
from app.thumbnails import save_thumbnail
from app.trust import TrustStore
from app.updater import (
    CheckOutcome,
    InstallResult,
    InstallSucceeded,
    UnsupportedFormat,
    UpdateAvailable,
    UpdateDownloadError,
    Updater,
    install_result_message,
    load_update_state,
    mark_tray_notified,
)
from app.version import __version__
from app.webrtc.controller_session import ControllerSession
from app.webrtc.host_session import HostSession
from app.webrtc.reconnecting_controller import ReconnectingController

logger = logging.getLogger(__name__)


class MainWindow(QWidget):
    """
    ``_active_wrapper`` (the ``ReconnectingController``, stable across
    reconnects) and the per-attempt ``ControllerSession`` handed to
    :meth:`_open_viewer` are deliberately different objects (stage 6A) -
    stopping reconnect attempts entirely (user closes the viewer) has to go
    through the wrapper, while building each viewer window needs that
    attempt's own ``session.input_channel``.

    A plain ``QWidget`` wrapping an internal ``self._stack`` (project plan,
    stage 8Д.1), not a ``QStackedWidget`` itself as before - a future banner
    (update notifications) has to stay visible across every screen the stack
    switches between, which a bare ``QStackedWidget`` has no room for: it IS
    the single visible widget, with no space beside it for anything else.
    """

    _host_status_changed = Signal(str, object)
    _host_confirm_requested = Signal(str, object)  # sender_id, concurrent.futures.Future[bool]
    # attempts_remaining, is_retry, concurrent.futures.Future[str | None]
    _password_requested = Signal(object, object, object)
    _update_check_result = Signal(object)  # CheckOutcome
    _download_finished = Signal(object)  # concurrent.futures.Future[Path]
    _watcher_spawned = Signal(object)  # concurrent.futures.Future[None]
    _download_progress = Signal(int, int)  # received, total (bytes)

    def __init__(
        self,
        bridge: AsyncBridge,
        config: ClientConfig,
        identity: DeviceIdentity,
        host_session: HostSession,
        trust_store: TrustStore,
        updater: Updater | None = None,
        install_result: InstallResult | None = None,
        pending_update_target: str | None = None,
        after_update: bool = False,
    ) -> None:
        super().__init__()
        self._bridge = bridge
        self._config = config
        self._identity = identity
        self._host_session = host_session
        self._trust_store = trust_store
        self._updater = updater
        # Project plan, stage 8Д.1 - the manifest from the most recent
        # UpdateAvailable check result, so a later "Обновить" click has
        # something to act on without re-checking.
        self._pending_manifest: UpdateManifest | None = None
        # Set via set_tray() right after construction (app/gui/__main__.py) -
        # SystemTray itself needs a reference to this window, so building
        # both at once here would be circular; None until then just means
        # closeEvent()'s tray notification is skipped, nothing else depends
        # on it.
        self._tray: SystemTray | None = None
        self.setWindowTitle("KDDesk")
        self.resize(480, 320)

        self._stack = QStackedWidget()
        self._update_banner = UpdateBanner()
        self._update_banner.update_clicked.connect(self._on_update_clicked)
        self._update_banner.later_clicked.connect(self._on_later_clicked)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._stack)
        layout.addWidget(self._update_banner)

        self._update_check_result.connect(self._on_update_check_result)
        self._download_finished.connect(self._on_download_finished)
        self._watcher_spawned.connect(self._on_watcher_spawned)
        self._download_progress.connect(self._on_download_progress)
        if updater is not None:
            updater.on_check_result = self._update_check_result.emit

        # Project plan, stage 8Д.1 - a leftover result from an update
        # attempted just before this process started (see
        # consume_install_result() in app/gui/__main__.py). A successful
        # install has nothing to show (the app already restarted because of
        # it); anything else surfaces as an error banner right away.
        if install_result is not None:
            message = install_result_message(install_result)
            if message is not None:
                self._update_banner.show_error(message)
            elif after_update and isinstance(install_result, InstallSucceeded):
                # Project plan, stage 8Е: the restart after a silent update
                # (installer.iss's --after-update, see app/gui/__main__.py)
                # otherwise gives no sign anything happened - the person who
                # clicked "Обновить" is left guessing whether it worked.
                self._update_banner.show_info(f"KDDesk обновлён до версии {__version__}.")
        elif pending_update_target is not None:
            # Project plan, stage 8Д.3 - install_result.txt never appeared
            # at all (the watcher died before writing anything, the
            # original incident this guards against), so there's no precise
            # InstallResult to report - just that an update to this version
            # was started and never confirmed done.
            logger.error(
                "Previous update to %s never completed (marker found on startup).",
                pending_update_target,
            )
            self._update_banner.show_error(
                f"Предыдущее обновление до версии {pending_update_target} не завершилось."
            )

        self._viewer: ViewerWindow | None = None
        self._active_wrapper: ReconnectingController | None = None
        # Currently-shown HostScreen, if any - see class docstring for why
        # status forwarding goes through this instead of HostScreen
        # subscribing to the session directly.
        self._host_screen: HostScreen | None = None
        # Project plan, stage 8Е - tracked so _on_connect_session_status_change
        # can close it if the session ends while it's still open (host's own
        # prompt timeout, "Остановить", or a dropped connection).
        self._active_password_dialog: PasswordPromptDialog | None = None
        # Project plan, stage 8Е.3 - the device_id of the current outgoing
        # connection, so _on_viewer_closed knows which device to save a
        # thumbnail under when the viewer closes.
        self._active_outgoing_device_id: str | None = None

        self._start_screen = StartScreen()
        self._start_screen.host_requested.connect(self._show_host_screen)
        self._start_screen.connect_requested.connect(self._show_connect_screen)
        self._start_screen.connections_requested.connect(self._show_connections_screen)
        self._stack.addWidget(self._start_screen)
        self._stack.setCurrentWidget(self._start_screen)

        self._host_status_changed.connect(self._on_host_status_change)
        self._host_confirm_requested.connect(self._show_confirm_dialog)
        self._password_requested.connect(self._show_password_dialog)
        host_session.on_status_change = self._host_status_changed.emit
        host_session.on_connect_request = self._confirm_connection

    def set_tray(self, tray: SystemTray) -> None:
        self._tray = tray

    def _show_host_screen(self) -> None:
        screen = HostScreen(self._bridge, self._host_session, self._identity)
        screen.back_requested.connect(self._return_to_start)
        self._host_screen = screen
        self._stack.addWidget(screen)
        self._stack.setCurrentWidget(screen)

    def _show_connect_screen(self, target_id: str | None = None) -> None:
        # The hub comes from the HostSession, which owns the process's one
        # signaling connection (project plan, stage 9З) - not from the config,
        # which would let this screen open a second one under the same
        # device_id and reintroduce the eviction loop.
        screen = ConnectScreen(self._bridge, self._host_session.hub, self._identity, target_id)
        screen.back_requested.connect(self._return_to_start)
        screen.track_received.connect(self._open_viewer)
        screen.session_started.connect(self._track_active_wrapper)
        # UniqueConnection is defensive: ConnectScreen is built fresh on
        # every visit today (never reused across shows), so this can't
        # actually double-connect - cheap insurance if that ever changes.
        screen.session_status_changed.connect(
            self._on_connect_session_status_change, Qt.ConnectionType.UniqueConnection
        )
        self._stack.addWidget(screen)
        self._stack.setCurrentWidget(screen)

    def _show_connections_screen(self) -> None:
        screen = ConnectionsScreen(self._trust_store)
        screen.back_requested.connect(self._return_to_start)
        # Double-clicked tile (project plan, stage 8Е.3) - StartScreen's own
        # connect_requested (no args) is wired to the same slot above; Qt
        # is fine with a slot accepting an extra defaulted parameter that
        # only one of its two signals actually supplies.
        screen.connect_requested.connect(self._show_connect_screen)
        self._stack.addWidget(screen)
        self._stack.setCurrentWidget(screen)

    def _track_active_wrapper(self, wrapper: ReconnectingController) -> None:
        self._active_wrapper = wrapper
        wrapper.on_password_required = self._provide_password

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
        # Project plan, stage 8Е.3: the track only reaches here after
        # _mark_verified, i.e. this *is* "a successful connection" - record
        # it every time (including reconnects), same as the host side's
        # record_successful_session on its own verified-connection path.
        # Re-audited in stage 8Ж (which fixed an equivalent ordering bug on
        # the host side, where history *could* get recorded before the
        # outcome was known): confirmed this call site has no matching bug.
        # ControllerSession.on_track (which is what gets this method called
        # at all, via ConnectScreen.track_received) is invoked only from
        # inside _mark_verified - see pc.on("track") in _setup_peer_connection,
        # which only ever caches the incoming track into self._pending_track,
        # never calls on_track directly - so this line is already
        # unreachable on a failed/cancelled auth attempt. No code change
        # needed here; see client/tests/test_password_flow.py's
        # test_failed_controller_auth_never_reaches_on_track for the
        # regression test that pins this down.
        self._trust_store.record_outgoing_session(
            session.target_id, source="viewer:outgoing-session"
        )
        self._active_outgoing_device_id = session.target_id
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
        # Project plan, stage 8Е.3: save the last frame the outgoing
        # connection showed as its thumbnail - self._viewer is still the
        # just-closed window here (not yet replaced/nulled), so its cached
        # frame is exactly the one to use. Dispatched onto the background
        # thread (not run inline) so a JPEG encode never blocks the GUI
        # thread, same bridge method viewer_window.py already uses to send
        # input events.
        if self._active_outgoing_device_id is not None and self._viewer is not None:
            frame = self._viewer.last_frame()
            if frame is not None:
                self._bridge.call_soon(save_thumbnail, self._active_outgoing_device_id, frame)
            self._active_outgoing_device_id = None
        self._return_to_start()
        self.show()

    def _return_to_start(self) -> None:
        current: QWidget = self._stack.currentWidget()
        if current is self._host_screen:
            self._host_screen = None
        self._stack.setCurrentWidget(self._start_screen)
        if current is not self._start_screen:
            self._stack.removeWidget(current)
            current.deleteLater()

    def _on_host_status_change(self, status: str, detail: str | None) -> None:
        if self._host_screen is not None:
            self._host_screen.apply_status(status, detail)
        if self._tray is not None:
            # Project plan, stage 9Д: the tray's "Разорвать подключение"
            # needs to know whether a session is live independent of
            # whether HostScreen currently exists (see SystemTray's
            # docstring for why this subscription lives here, not there).
            is_live = status in ("connected", "connected_trusted")
            self._tray.set_active_session(detail if is_live else None)
        if status == "connected_trusted":
            # A trusted device just connected with zero user interaction -
            # surface the window (project plan, stage 8В) so the dismissal
            # banner (see HostScreen) is actually visible even if the app
            # was minimized to tray at the time.
            self.show_from_tray()

    async def _confirm_connection(self, sender_id: str) -> bool:
        # Called from HostSession, running on the background thread - the
        # dialog itself has to be built on the GUI thread, so this hands
        # off through a signal and waits for the GUI thread's answer via a
        # concurrent.futures.Future (thread-safe to resolve from either
        # side), rather than touching Qt directly here.
        future: concurrent.futures.Future[bool] = concurrent.futures.Future()
        self._host_confirm_requested.emit(sender_id, future)
        return await asyncio.wrap_future(future, loop=self._bridge.loop)

    def _show_confirm_dialog(
        self, sender_id: str, future: "concurrent.futures.Future[bool]"
    ) -> None:
        # A stranger wants in - make sure the popup is actually seen even
        # if the window is currently minimized to tray (project plan,
        # stage 8В).
        self.show_from_tray()
        dialog = ConfirmDialog(sender_id, self)

        def on_answered(allowed: bool) -> None:
            if not future.done():
                future.set_result(allowed)

        dialog.answered.connect(on_answered)
        dialog.open()

    async def _provide_password(self, attempts_remaining: int | None, is_retry: bool) -> str | None:
        # Called from ControllerSession, running on the background thread -
        # same cross-thread pattern as _confirm_connection (project plan,
        # stage 8Е).
        future: concurrent.futures.Future[str | None] = concurrent.futures.Future()
        self._password_requested.emit(attempts_remaining, is_retry, future)
        return await asyncio.wrap_future(future, loop=self._bridge.loop)

    def _show_password_dialog(
        self,
        attempts_remaining: int | None,
        is_retry: bool,
        future: "concurrent.futures.Future[str | None]",
    ) -> None:
        # Parented to the viewer window if one is already showing (a
        # reconnect attempt asking again, with MainWindow itself hidden -
        # see _open_viewer's self.hide()), otherwise to this window.
        parent: QWidget = self._viewer if self._viewer is not None else self
        dialog = PasswordPromptDialog(attempts_remaining, is_retry, parent)
        self._active_password_dialog = dialog

        def on_answered(password: str | None) -> None:
            if not future.done():
                future.set_result(password)
            if self._active_password_dialog is dialog:
                self._active_password_dialog = None

        dialog.answered.connect(on_answered)
        dialog.open()

    def _on_connect_session_status_change(self, status: str, message: str) -> None:
        # Project plan, stage 8Е: the password dialog must close itself if
        # the session it belongs to ends while it's still open (the host's
        # own prompt timeout, "Остановить", or a dropped connection) -
        # otherwise the user types into a dialog answering a session that no
        # longer exists and gets a confusing error.
        if self._active_password_dialog is not None and status in (
            "failed",
            "cancelled",
            "connected",
        ):
            self._active_password_dialog.close()  # not yet accepted/rejected -> emits rejected
            self._active_password_dialog = None

        if status in ("failed", "cancelled") and self._viewer is not None:
            # A reconnect attempt (after an already-successful session)
            # ended without reaching a new "connected" - the old viewer
            # window is still showing the frozen/black frame from the
            # connection that just dropped. Close the widget itself (not
            # _on_viewer_closed() directly) - this reuses the existing
            # cleanup path (closeEvent -> on_close -> _on_viewer_closed),
            # the same one SessionEndMessage("stopped") already goes
            # through; no need to duplicate its logic here. Before this
            # stage there was no code path that did this at all for a
            # "failed" arriving after the viewer was already open.
            self._viewer.close()

    def show_from_tray(self) -> None:
        """Public (not a leading-underscore internal) since project plan,
        stage 8Е - app/gui/__main__.py hands this straight to
        ActivationServer.set_activation_handler() as the second-launch
        activation callback, not just called from within this class."""
        self.show()
        self.raise_()
        self.activateWindow()

    def _has_active_session(self) -> bool:
        """True if there's a live session (incoming or outgoing) that
        clicking "Обновить" would drop (project plan, stage 8Д.1)."""
        return (
            self._active_wrapper is not None
            or self._viewer is not None
            or self._host_session.current_status[0] in ("connected", "connected_trusted", "pending")
        )

    def _on_update_check_result(self, outcome: CheckOutcome) -> None:
        if isinstance(outcome, UpdateAvailable):
            self._pending_manifest = outcome.manifest
            if not self.isVisible() and self._tray is not None:
                state = load_update_state()
                if state.notified_tray_version != outcome.manifest.version:
                    self._tray.showMessage(
                        "KDDesk", f"Доступна новая версия KDDesk {outcome.manifest.version}."
                    )
                    mark_tray_notified(None, outcome.manifest.version)
            self._update_banner.show_update(outcome.manifest, outcome.allow_later)
        elif isinstance(outcome, UnsupportedFormat):
            self._pending_manifest = None
            self._update_banner.show_unsupported_format()
        else:
            self._pending_manifest = None
            self._update_banner.hide()

    def _on_update_clicked(self) -> None:
        if self._updater is None or self._pending_manifest is None:
            return
        manifest = self._pending_manifest
        if self._has_active_session():
            dialog = UpdateConfirmDialog(self)

            def on_answered(confirmed: bool) -> None:
                if confirmed:
                    self._start_update(manifest)

            dialog.answered.connect(on_answered)
            dialog.open()
            return
        self._start_update(manifest)

    def _on_later_clicked(self) -> None:
        if self._updater is not None and self._pending_manifest is not None:
            self._updater.deferred_version = self._pending_manifest.version
        self._update_banner.hide()

    def _start_update(self, manifest: UpdateManifest) -> None:
        assert self._updater is not None
        self._update_banner.show_downloading(manifest.size)
        future = self._bridge.submit(self._updater.download(manifest, self._download_progress.emit))
        future.add_done_callback(lambda f: self._download_finished.emit(f))

    def _on_download_progress(self, received: int, total: int) -> None:
        self._update_banner.set_download_progress(received, total)

    def _on_download_finished(self, future: "concurrent.futures.Future[Path]") -> None:
        assert self._updater is not None
        exc = future.exception()
        if exc is not None:
            logger.error("Update download failed", exc_info=exc)
            message = (
                str(exc)
                if isinstance(exc, UpdateDownloadError)
                else "Не удалось скачать обновление."
            )
            self._update_banner.show_error(message)
            return
        installer_path = future.result()
        manifest = self._pending_manifest
        assert manifest is not None
        self._update_banner.show_installing()
        watcher_future = self._bridge.submit(
            self._updater.spawn_watcher(installer_path, manifest.sha256, manifest.version)
        )
        watcher_future.add_done_callback(lambda f: self._watcher_spawned.emit(f))

    def _on_watcher_spawned(self, future: "concurrent.futures.Future[None]") -> None:
        exc = future.exception()
        if exc is not None:
            logger.error("Failed to spawn the update watcher", exc_info=exc)
            self._update_banner.show_error("Не удалось запустить обновление.")
            return
        # Runs on the GUI thread (this slot was reached via a Qt signal) -
        # QApplication.quit() from the background asyncio thread would be
        # the same class of bug stage 7Ф fixed for AsyncBridge, so this is
        # the one and only place that's allowed to call it after a watcher
        # spawn (see Updater.spawn_watcher's docstring).
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def closeEvent(self, event: QCloseEvent) -> None:
        # Project plan, stage 8В: closing the window ('X') minimizes to
        # tray instead of quitting - HostSession keeps listening for
        # trusted devices in the background either way. Only the tray
        # menu's "Выход" (app.quit()) actually exits.
        event.ignore()
        self.hide()
        if self._tray is not None:
            self._tray.showMessage(
                "KDDesk", "Свёрнуто в трей - приём для доверенных устройств продолжается."
            )
