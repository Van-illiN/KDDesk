"""GUI-level test (project plan, stage 8Е) for PasswordPromptDialog's
accept/reject contract - see its own docstring for why "Отмена" and a
programmatic ``close()`` must converge on the same ``rejected`` path
instead of the latter silently never resolving ``answered`` at all.

First Qt widget-level test in this repo - needs a real ``QApplication``.
``QT_QPA_PLATFORM=offscreen`` is set as a safety net (a build/CI machine may
have no display at all) rather than relying on the environment already
having it.
"""

import concurrent.futures
import os

import pytest
from PySide6.QtWidgets import QApplication

from app.gui.password_dialog import PasswordPromptDialog


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


def test_programmatic_close_resolves_answered_with_none(qapp: QApplication) -> None:
    dialog = PasswordPromptDialog(attempts_remaining=3, is_retry=False)
    received: list[str | None] = []
    dialog.answered.connect(received.append)

    # QDialog.closeEvent()'s built-in reject()-on-close only fires for a
    # dialog that's actually showing (matches production: MainWindow always
    # calls .open() before a dialog could ever be closed) - .open() rather
    # than .exec() for the same reason PasswordPromptDialog itself uses it.
    dialog.open()
    dialog.close()  # not yet accepted/rejected -> QDialog's own closeEvent calls reject()

    assert received == [None]


def test_double_close_does_not_emit_twice(qapp: QApplication) -> None:
    dialog = PasswordPromptDialog(attempts_remaining=2, is_retry=True)
    received: list[str | None] = []
    dialog.answered.connect(received.append)

    dialog.open()
    dialog.close()
    dialog.reject()  # explicit second call - must be a no-op, not a second emit

    assert received == [None]


def test_accept_emits_the_typed_password(qapp: QApplication) -> None:
    dialog = PasswordPromptDialog(attempts_remaining=1, is_retry=True)
    received: list[str | None] = []
    dialog.answered.connect(received.append)

    dialog._password_input.setText("hunter2")
    dialog.accept()

    assert received == ["hunter2"]


def test_session_ending_while_dialog_open_resolves_the_waiting_future(
    qapp: QApplication,
) -> None:
    """End-to-end version of the scenario the task called out directly:
    MainWindow._provide_password() awaits a concurrent.futures.Future that
    _show_password_dialog() resolves from the dialog's `answered` signal.
    Simulate MainWindow closing the dialog (as
    _on_connect_session_status_change does when the session reaches a
    terminal status) and confirm that Future actually resolves, instead of
    _run_auth hanging forever on the other end."""
    dialog = PasswordPromptDialog(attempts_remaining=3, is_retry=False)
    future: concurrent.futures.Future[str | None] = concurrent.futures.Future()

    def on_answered(password: str | None) -> None:
        if not future.done():
            future.set_result(password)

    dialog.answered.connect(on_answered)
    dialog.open()

    # The session ended (e.g. "failed") while the dialog was still open -
    # MainWindow._on_connect_session_status_change calls .close() here.
    dialog.close()

    assert future.done()
    assert future.result(timeout=0) is None
