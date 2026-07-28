"""PySide6 window for the controller: shows the host's screen and captures
mouse/keyboard input, forwarding it over the WebRTC input DataChannel.

# TODO(mvp): pulled forward from stage 4 (GUI) by explicit user request -
# stage 4 builds the rest of the GUI (ID entry screen, "allow control"
# toggle, etc.) on top of this window rather than replacing it.
"""

import asyncio
import concurrent.futures
import logging
import sys
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Literal, cast

import numpy as np
import numpy.typing as npt
from aiortc.mediastreams import MediaStreamError, MediaStreamTrack
from av import VideoFrame
from protocol import InputEvent
from PySide6.QtCore import QEvent, QPointF, QRect, Qt, QTimer, Signal
from PySide6.QtGui import (
    QCloseEvent,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPixmap,
    QResizeEvent,
    QShowEvent,
    QWheelEvent,
)
from PySide6.QtWidgets import QWidget

from app.gui.async_bridge import AsyncBridge
from app.webrtc.input_channel import InputChannel

if TYPE_CHECKING:
    from app.input.keyboard_hook import LowLevelKeyboardHook, RawKeyEvent

logger = logging.getLogger(__name__)

# Local-only: toggles this window's fullscreen, never forwarded to the host
# (see the class docstring).
_VK_F11 = 0x7A

_MouseButtonName = Literal["left", "right", "middle"]

_MOUSE_BUTTON_NAMES: dict[Qt.MouseButton, _MouseButtonName] = {
    Qt.MouseButton.LeftButton: "left",
    Qt.MouseButton.RightButton: "right",
    Qt.MouseButton.MiddleButton: "middle",
}

# Qt gives real, distinct press/release events for all of these (including
# arrows and modifiers) - a reliability guarantee OpenCV's waitKey couldn't
# offer, which is why this table is wider than it would have been otherwise.
# Function keys / numpad / media keys are still out of scope: # TODO(mvp).
_NAMED_KEYS: dict[Qt.Key, str] = {
    Qt.Key.Key_Return: "Enter",
    Qt.Key.Key_Enter: "Enter",
    Qt.Key.Key_Backspace: "Backspace",
    Qt.Key.Key_Escape: "Escape",
    Qt.Key.Key_Space: "Space",
    Qt.Key.Key_Tab: "Tab",
    Qt.Key.Key_Delete: "Delete",
    Qt.Key.Key_Left: "Left",
    Qt.Key.Key_Right: "Right",
    Qt.Key.Key_Up: "Up",
    Qt.Key.Key_Down: "Down",
    Qt.Key.Key_Shift: "Shift",
    Qt.Key.Key_Control: "Ctrl",
    Qt.Key.Key_Alt: "Alt",
}


_FPS_WINDOW_SECONDS = 1.5  # how far back _current_fps() looks
_STATS_DISPLAY_INTERVAL_MS = 500  # how often the title bar text refreshes
_RTT_POLL_INTERVAL_SECONDS = 1.0


def _key_event_to_name(event: QKeyEvent) -> str | None:
    key = Qt.Key(event.key())
    if key in _NAMED_KEYS:
        return _NAMED_KEYS[key]
    text = event.text()
    if len(text) == 1 and text.isprintable():
        return text.upper() if text.isalpha() else text
    return None


class ViewerWindow(QWidget):
    """Shows the host's screen and forwards mouse/keyboard input to it.

    The video frame is drawn directly in :meth:`paintEvent` (instead of a
    ``QLabel`` with a pixmap) so we always know the exact on-screen
    rectangle the frame is drawn into (``_display_rect``). That rectangle is
    what mouse coordinates get normalized against - not the whole widget -
    which matters as soon as the window's aspect ratio doesn't match the
    video's: Qt then adds "letterbox" bars (black space) on two sides to
    preserve the video's proportions, and a naive width/height division
    would report positions calculated as if the video filled the whole
    window, sending the wrong point to the host.

    Frame decoding (``track.recv()``) and RTT polling (``get_rtt``) run on
    ``AsyncBridge``'s background thread (project plan, stage 7Ф), same as
    all other WebRTC work - only the parts that must touch Qt widgets
    (``QPixmap.fromImage``, ``self.update()``) happen on the GUI thread,
    reached via the ``_frame_ready``/``_rtt_ready`` signals. Building the
    ``QImage`` itself on the background thread is fine (Qt docs: QImage,
    unlike QPixmap, has no dependency on the GUI thread/windowing system).

    ``get_rtt`` (stage 6A) is an optional async callback
    (``ControllerSession.get_rtt``, see its docstring for why this isn't
    read from ``pc.getStats()``) polled roughly once a second; the result
    and the locally-measured draw FPS are shown in the title bar - a plain
    text indicator is enough for MVP and avoids adding an overlay widget/
    extra painting just for this.

    Keyboard capture (project plan, stage 7К): on Windows, while this window
    is the active window, a low-level keyboard hook
    (``app/input/keyboard_hook.py``) takes over entirely - it's the only way
    to also capture system combinations (Alt+Tab, Win, Ctrl+Esc) that Qt's
    ``keyPressEvent``/``keyReleaseEvent`` never see, since Windows consumes
    them itself before they'd reach any window's message queue. The hook is
    installed/removed by :meth:`changeEvent` tracking window activation, not
    left running - a global keyboard hook active while this window *isn't*
    focused would swallow the controller user's own keyboard everywhere
    else. ``keyPressEvent``/``keyReleaseEvent`` below remain the fallback
    path for non-Windows controllers, or if the hook fails to install - no
    system-combo capture there, same as before stage 7К. F11 (fullscreen
    toggle) is the one key never forwarded either way - it's this window's
    own UI affordance, not part of the remote session (see ``_VK_F11``/
    :meth:`_on_raw_key_event`).
    """

    _frame_ready = Signal(QImage)
    _rtt_ready = Signal(object)  # float | None
    close_requested = Signal()  # thread-safe way for an owner to call self.close()

    def __init__(
        self,
        bridge: AsyncBridge,
        input_channel: InputChannel | None = None,
        get_rtt: Callable[[], Awaitable[float | None]] | None = None,
    ) -> None:
        super().__init__()
        self._bridge = bridge
        self._base_title = "KDDesk - controller"
        self.setWindowTitle(self._base_title)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        # Without this, Qt only delivers mouseMoveEvent while a button is
        # held down (drag gestures) - mouse_move needs to reach the host on
        # plain hover too, so the remote cursor tracks the local one.
        self.setMouseTracking(True)
        self.resize(1024, 640)

        self._input_channel = input_channel
        self._pixmap: QPixmap | None = None
        self._display_rect = QRect()
        self._consume_future: concurrent.futures.Future[None] | None = None
        # Project plan, stage 8Е.3: the owner (MainWindow._on_viewer_closed)
        # reads this once, on close, to save an outgoing-connection
        # thumbnail - plain reference assignment overwritten every frame
        # from _consume_track's background thread, same atomic-under-the-
        # GIL reasoning already used elsewhere in this file for cross-thread
        # fields (see _held_keys' comment).
        self._last_frame_rgb: npt.NDArray[np.uint8] | None = None

        # Called (with no arguments) when the window is closed, so the
        # owner (app/gui/main_window.py, or app/controller.py's console
        # entry point) can stop the underlying WebRTC session.
        self.on_close: Callable[[], None] | None = None

        # Timestamps of frames that actually reached paintEvent (not just
        # ones handed to _show_frame - Qt can coalesce update() calls under
        # load, so counting there could overstate the real draw rate).
        self._frame_times: deque[float] = deque(maxlen=600)
        self._last_rtt: float | None = None

        self._stats_timer = QTimer(self)
        self._stats_timer.timeout.connect(self._update_stats_display)
        self._stats_timer.start(_STATS_DISPLAY_INTERVAL_MS)

        self._frame_ready.connect(self._on_frame_ready)
        self._rtt_ready.connect(self._on_rtt_ready)
        self.close_requested.connect(self.close)

        self._rtt_future: concurrent.futures.Future[None] | None = None
        if get_rtt is not None:
            self._rtt_future = self._bridge.submit(self._poll_rtt(get_rtt))

        # (scan_code, extended, virtual_key) for every key currently down,
        # per the low-level hook - released explicitly on losing activation
        # or closing (see _release_held_keys) so a key held at that moment
        # doesn't stay "stuck" on the host. GUI-thread only: written from
        # _on_raw_key_event (the hook proc, which Windows always calls back
        # on the thread that installed the hook - the GUI thread, since
        # install() is only ever called from changeEvent below) and read/
        # cleared from changeEvent/closeEvent (both GUI-thread Qt virtual
        # handlers) - never touched from AsyncBridge's thread, so no lock
        # is needed.
        self._held_keys: set[tuple[int, bool, int]] = set()

        # Quoted deliberately (ruff UP037 would strip this, but the codebase
        # doesn't use `from __future__ import annotations`, so an unquoted
        # forward reference here would raise NameError at __init__ time -
        # LowLevelKeyboardHook only exists under TYPE_CHECKING).
        self._keyboard_hook: "LowLevelKeyboardHook | None" = None  # noqa: UP037
        if sys.platform == "win32":
            from app.input.keyboard_hook import LowLevelKeyboardHook as _LowLevelKeyboardHook

            self._keyboard_hook = _LowLevelKeyboardHook(self._on_raw_key_event)

    def start_consuming(self, track: MediaStreamTrack) -> None:
        self._consume_future = self._bridge.submit(self._consume_track(track))

    def last_frame(self) -> npt.NDArray[np.uint8] | None:
        """The most recently decoded frame (RGB), or ``None`` if none has
        arrived yet - project plan, stage 8Е.3, used by MainWindow to save
        an outgoing-connection thumbnail on close."""
        return self._last_frame_rgb

    async def _consume_track(self, track: MediaStreamTrack) -> None:
        try:
            while True:
                frame = await track.recv()
                assert isinstance(frame, VideoFrame)
                image = cast("npt.NDArray[np.uint8]", frame.to_ndarray(format="rgb24"))
                self._last_frame_rgb = image
                height, width, _ = image.shape
                qimage = QImage(
                    image.tobytes(), width, height, width * 3, QImage.Format.Format_RGB888
                ).copy()
                self._frame_ready.emit(qimage)
        except MediaStreamError:
            logger.info("Video track ended.")

    def _on_frame_ready(self, qimage: QImage) -> None:
        self._pixmap = QPixmap.fromImage(qimage)
        self._update_display_rect()
        self.update()  # schedule a repaint (paintEvent)

    def _update_display_rect(self) -> None:
        if self._pixmap is None or self._pixmap.isNull():
            self._display_rect = QRect()
            return
        scaled_size = self._pixmap.size().scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio)
        x = (self.width() - scaled_size.width()) // 2
        y = (self.height() - scaled_size.height()) // 2
        self._display_rect = QRect(x, y, scaled_size.width(), scaled_size.height())

    def resizeEvent(self, event: QResizeEvent) -> None:
        self._update_display_rect()
        super().resizeEvent(event)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        # Bugfix (project plan, stage 7К): a bare top-level QWidget doesn't
        # receive keyboard focus automatically on show() - without this,
        # keyPressEvent/keyReleaseEvent (and, on Windows, the low-level hook
        # install below via changeEvent) never fired at all, so keyboard
        # input silently did nothing while mouse worked fine (mouse events
        # go to whatever's under the cursor, independent of focus).
        self.setFocus()

    def changeEvent(self, event: QEvent) -> None:
        if event.type() == QEvent.Type.ActivationChange:
            if self.isActiveWindow():
                self.setFocus()
                if self._keyboard_hook is not None:
                    self._keyboard_hook.install()
            else:
                if self._keyboard_hook is not None:
                    self._keyboard_hook.uninstall()
                self._release_held_keys()
        super().changeEvent(event)

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), Qt.GlobalColor.black)
        if self._pixmap is not None and not self._display_rect.isNull():
            painter.drawPixmap(self._display_rect, self._pixmap)
            self._frame_times.append(time.monotonic())

    def _current_fps(self) -> float:
        now = time.monotonic()
        cutoff = now - _FPS_WINDOW_SECONDS
        while self._frame_times and self._frame_times[0] < cutoff:
            self._frame_times.popleft()
        if len(self._frame_times) < 2:
            return 0.0
        span = self._frame_times[-1] - self._frame_times[0]
        return (len(self._frame_times) - 1) / span if span > 0 else 0.0

    def _update_stats_display(self) -> None:
        fps = self._current_fps()
        rtt_text = f"{self._last_rtt * 1000:.0f} мс" if self._last_rtt is not None else "..."
        self.setWindowTitle(f"{self._base_title} - {fps:.0f} FPS, RTT {rtt_text}")

    async def _poll_rtt(self, get_rtt: Callable[[], Awaitable[float | None]]) -> None:
        while True:
            rtt = await get_rtt()
            self._rtt_ready.emit(rtt)
            await asyncio.sleep(_RTT_POLL_INTERVAL_SECONDS)

    def _on_rtt_ready(self, rtt: float | None) -> None:
        self._last_rtt = rtt

    def _send(self, event: InputEvent) -> None:
        if self._input_channel is not None:
            self._bridge.call_soon(self._input_channel.send_event, event)

    def _normalized_pos(self, pos: QPointF) -> tuple[float, float] | None:
        """Map a widget-relative point to 0.0-1.0 within the drawn video frame."""
        if self._display_rect.isNull() or self._display_rect.width() == 0:
            return None
        x = (pos.x() - self._display_rect.x()) / self._display_rect.width()
        y = (pos.y() - self._display_rect.y()) / self._display_rect.height()
        if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
            return None
        return x, y

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        normalized = self._normalized_pos(event.position())
        if normalized is not None:
            x, y = normalized
            self._send(InputEvent(type="mouse_move", x=x, y=y))

    def mousePressEvent(self, event: QMouseEvent) -> None:
        button = _MOUSE_BUTTON_NAMES.get(event.button())
        normalized = self._normalized_pos(event.position())
        if button is not None and normalized is not None:
            x, y = normalized
            self._send(InputEvent(type="mouse_down", x=x, y=y, button=button))

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        button = _MOUSE_BUTTON_NAMES.get(event.button())
        normalized = self._normalized_pos(event.position())
        if button is not None and normalized is not None:
            x, y = normalized
            self._send(InputEvent(type="mouse_up", x=x, y=y, button=button))

    def wheelEvent(self, event: QWheelEvent) -> None:
        # angleDelta() is in eighths of a degree; 120 units == one "notch".
        dy = event.angleDelta().y() / 120
        if dy:
            self._send(InputEvent(type="scroll", scroll_dy=dy))

    def keyPressEvent(self, event: QKeyEvent) -> None:
        # Fallback path only (project plan, stage 7К) - on Windows, while
        # the low-level hook (see class docstring) is installed, it swallows
        # every real key press system-wide before Qt ever sees it; this only
        # fires for a non-Windows controller, or if the hook failed to
        # install (no system-combo capture in that case - see
        # LowLevelKeyboardHook.install()'s warning log).
        if event.isAutoRepeat():
            return
        if event.key() == Qt.Key.Key_F11:
            self._toggle_fullscreen()
            return
        key = _key_event_to_name(event)
        if key is not None:
            self._send(InputEvent(type="key_down", key=key))

    def keyReleaseEvent(self, event: QKeyEvent) -> None:
        if event.isAutoRepeat():
            return
        if event.key() == Qt.Key.Key_F11:
            return
        key = _key_event_to_name(event)
        if key is not None:
            self._send(InputEvent(type="key_up", key=key))

    def _on_raw_key_event(self, event: "RawKeyEvent") -> None:  # noqa: UP037
        # Called back from the low-level hook's proc, on the GUI thread
        # (see _held_keys' comment in __init__ for why that's guaranteed).
        if event.virtual_key == _VK_F11:
            if not event.key_up:
                self._toggle_fullscreen()
            return  # local-only, never forwarded (see class docstring)

        key_id = (event.scan_code, event.extended, event.virtual_key)
        if event.key_up:
            self._held_keys.discard(key_id)
        else:
            self._held_keys.add(key_id)

        self._send(
            InputEvent(
                type="key_up" if event.key_up else "key_down",
                scan_code=event.scan_code,
                virtual_key=event.virtual_key,
                extended=event.extended,
            )
        )

    def _release_held_keys(self) -> None:
        """Sends a key_up for everything still tracked as held (project plan,
        stage 7К) - called on losing window activation and on close, so a
        modifier (or any other key) held at that exact moment doesn't stay
        stuck down on the host once we stop forwarding events."""
        for scan_code, extended, virtual_key in self._held_keys:
            self._send(
                InputEvent(
                    type="key_up", scan_code=scan_code, virtual_key=virtual_key, extended=extended
                )
            )
        self._held_keys.clear()

    def _toggle_fullscreen(self) -> None:
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._keyboard_hook is not None:
            self._keyboard_hook.uninstall()
        self._release_held_keys()
        if self._consume_future is not None:
            self._consume_future.cancel()
        if self._rtt_future is not None:
            self._rtt_future.cancel()
        if self.on_close is not None:
            self.on_close()
        super().closeEvent(event)
