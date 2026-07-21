"""Bridges the Qt GUI thread and a dedicated background asyncio event loop.

Project plan, stage 7Ф: qasync used to run Qt and asyncio on the same
thread (``QApplication.exec()`` *was* ``loop.run_forever()``) - a native
Windows operation that blocks the GUI thread's message pump (dragging a
window, a modal dialog, ...) therefore also blocked every coroutine,
including aioice's ICE consent checks and WebRTC DataChannel dispatch. A
long enough freeze (e.g. dragging the host's window for 30+ seconds) reads
to aioice as the peer going silent, and it tears the connection down
("Consent to send expired").

``AsyncBridge`` moves all WebRTC/signaling work (``HostSession``,
``ControllerSession``, ``ReconnectingController``, ``SignalingClient`` - none
of which touch Qt) onto its own thread with its own event loop, so a frozen
GUI thread can no longer stall the network. Qt code submits coroutines to it
from the GUI thread; network code reports back to Qt via Qt signals (signal
emission is thread-safe and auto-queues into the receiving QObject's thread,
the same mechanism qasync itself used internally to deliver IOCP completions
into the GUI thread).
"""

import asyncio
import concurrent.futures
import logging
import threading
from collections.abc import Callable, Coroutine
from typing import Any, TypeVar

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

_STOP_JOIN_TIMEOUT = 5.0


class AsyncBridge:
    """Owns a background thread running its own asyncio event loop."""

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        ready = threading.Event()
        self._thread = threading.Thread(
            target=self._run, args=(ready,), name="kddesk-net", daemon=True
        )
        self._thread.start()
        ready.wait()

    def _run(self, ready: threading.Event) -> None:
        asyncio.set_event_loop(self._loop)
        ready.set()
        self._loop.run_forever()

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        return self._loop

    def submit(self, coro: Coroutine[Any, Any, _T]) -> "concurrent.futures.Future[_T]":
        """Schedule a coroutine on the background loop from any thread.

        Nothing but the returned future (routinely discarded by fire-and-
        forget callers, e.g. a button click that just wants to kick off a
        stop/shutdown) references the underlying task otherwise - unlike a
        bare ``asyncio.ensure_future()`` on a loop shared with Qt, that's not
        a "Task was destroyed but it is pending!" risk here: the task belongs
        to this loop's own thread, not to the GUI thread whose Qt objects are
        being torn down around the same time a call like this typically
        happens (e.g. a window's closeEvent). The done-callback below is what
        makes a discarded result safe: it still surfaces exceptions instead
        of silently dropping them.
        """
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        future.add_done_callback(self._log_errors)
        return future

    def call_soon(self, callback: Callable[..., None], *args: Any) -> None:
        """Schedule a plain (non-async) callable on the background loop's thread."""
        self._loop.call_soon_threadsafe(callback, *args)

    @staticmethod
    def _log_errors(future: "concurrent.futures.Future[Any]") -> None:
        if future.cancelled():
            return
        exc = future.exception()
        if exc is not None:
            logger.error("Unhandled error in background task", exc_info=exc)

    async def _cancel_pending_tasks(self) -> None:
        current = asyncio.current_task()
        tasks = [task for task in asyncio.all_tasks(self._loop) if task is not current]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def stop(self) -> None:
        """Stop the background loop and join its thread. Call once, at app exit.

        Bugfix (project plan, stage 7.1): this used to just stop the loop
        directly, leaving anything still running on it (a ConnectScreen
        ``_connect()`` attempt still in flight, aiortc/aioice's own internal
        housekeeping tasks, ...) simply abandoned mid-``await`` - once the
        process actually exited shortly after, those got garbage-collected
        without ever finishing, producing "Task was destroyed but it is
        pending!" and raw socket errors instead of a clean close. Cancelling
        and awaiting everything on the loop first gives each one a chance to
        run its own cleanup (closing sockets, etc.) instead.

        # TODO(этап 8): this is a blanket cancel, not a courtesy shutdown -
        # a nicer version would call each active session's own
        # stop_session()/close() (so the peer gets a SessionEndMessage
        # instead of just seeing the connection vanish), but that needs
        # MainWindow to track whichever screen/session is currently active
        # to reach it from here. Since the whole app is exiting anyway, the
        # peer only loses a polite "session ended" notice, not correctness.
        """
        future = asyncio.run_coroutine_threadsafe(self._cancel_pending_tasks(), self._loop)
        try:
            future.result(timeout=_STOP_JOIN_TIMEOUT)
        except TimeoutError:  # concurrent.futures.TimeoutError is this since 3.11
            logger.warning("Background tasks did not finish in time during shutdown.")
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=_STOP_JOIN_TIMEOUT)
