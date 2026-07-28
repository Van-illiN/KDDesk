"""Second-launch activation via a local named pipe (project plan, stage 8Е).

Separate from ``app/single_instance.py``'s ``Global\\KDDesk`` mutex, which
solves a different problem (letting the installer's ``AppMutex`` detect a
running instance before an update) and is NOT replaced by this - a mutex
can only say "someone's running", never reach into that process to show its
window, and it's machine-wide (a second Windows session logged in under a
different account, e.g. over RDP or Fast User Switching, would see
"occupied" with nothing of its own to activate).

``QLocalServer``/``QLocalSocket`` (PySide6's ``QtNetwork``, no new
dependency - a named pipe on Windows) let a second launch hand off to the
first one instead of opening a second window.
"""

import getpass
import re
from collections.abc import Callable

from PySide6.QtCore import QObject
from PySide6.QtNetwork import QLocalServer, QLocalSocket

_CONNECT_TIMEOUT_MS = 500
_ACTIVATE_MESSAGE = b"activate"


def channel_name() -> str:
    """Per-user (not machine-wide - see module docstring) and restricted to
    a safe character set: a local server/socket name shouldn't have to rely
    on the OS username already being one."""
    username = getpass.getuser()  # not os.getlogin() - that fails in some
    # sessions (e.g. running as a service, or without a real console)
    safe_username = re.sub(r"[^A-Za-z0-9_-]", "_", username)
    return f"KDDesk-{safe_username}"


class ActivationServer(QObject):
    """Owns the local server a second launch connects to, and the one-shot
    check a launch makes to see if an instance is already running.

    Set up in two phases, deliberately not one (see ``app/gui/__main__.py``):
    :meth:`try_activate_existing_instance` and :meth:`listen` need to happen
    immediately at startup, *before* the slow parts of app init
    (``HostSession`` registration, ``MainWindow`` construction) - only
    :meth:`set_activation_handler` waits for those. A second launch arriving
    in the gap between :meth:`listen` and :meth:`set_activation_handler` is
    remembered (``_pending``) and delivered as soon as a handler is set,
    rather than silently dropped.
    """

    def __init__(self, name: str) -> None:
        super().__init__()
        self._name = name
        self._server = QLocalServer(self)
        self._server.newConnection.connect(self._on_new_connection)
        self._handler: Callable[[], None] | None = None
        self._pending = False

    def try_activate_existing_instance(self) -> bool:
        """Returns True if another instance answered (the caller should
        exit immediately without building any UI)."""
        socket = QLocalSocket()
        socket.connectToServer(self._name)
        if not socket.waitForConnected(_CONNECT_TIMEOUT_MS):
            return False
        socket.write(_ACTIVATE_MESSAGE)
        socket.waitForBytesWritten(_CONNECT_TIMEOUT_MS)
        socket.disconnectFromServer()
        return True

    def listen(self) -> None:
        if not self._server.listen(self._name):
            # A stale socket left behind by a previous instance that
            # crashed/was killed rather than exiting cleanly - remove it and
            # retry once.
            QLocalServer.removeServer(self._name)
            self._server.listen(self._name)

    def set_activation_handler(self, handler: Callable[[], None]) -> None:
        self._handler = handler
        if self._pending:
            self._pending = False
            handler()

    def _on_new_connection(self) -> None:
        socket = self._server.nextPendingConnection()
        if socket is not None:
            socket.disconnectFromServer()
        if self._handler is not None:
            self._handler()
        else:
            self._pending = True
