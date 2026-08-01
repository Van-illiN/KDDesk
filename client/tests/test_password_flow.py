"""Integration tests (project plan, stage 8Е) for the reactive password
flow: the host now asks for a password only when it actually needs one,
over the "auth" DataChannel (see ``AuthMessage``'s docstring in
``shared/protocol.py``), instead of both sides exchanging HMACs blind.

Run explicitly with:
    uv run pytest tests/test_password_flow.py -m integration --override-ini=addopts=
"""

import asyncio
from pathlib import Path

import pytest
from aiortc.mediastreams import MediaStreamTrack
from conftest import make_identity

from app.trust import TrustStore
from app.webrtc.controller_session import ControllerSession
from app.webrtc.host_session import _MAX_PASSWORD_ATTEMPTS, HostSession

pytestmark = [pytest.mark.integration]

_CONNECT_TIMEOUT = 30.0
_PASSWORD = "flow-test-password"
_WRONG_PASSWORD = "definitely-not-it"


async def _approve(_sender_id: str) -> bool:
    return True


async def _run_untrusted_answers_prompt(url: str, tmp_path: Path) -> None:
    trust_store = TrustStore(tmp_path / "host")
    host = HostSession(url, make_identity("flow-host-answers"), trust_store, _PASSWORD)
    host.on_connect_request = _approve
    await host.start()

    controller = ControllerSession(
        url, make_identity("flow-ctrl-answers"), host.device_id, password=None
    )
    prompts: list[tuple[int | None, bool]] = []

    async def provide_password(attempts_remaining: int | None, is_retry: bool) -> str | None:
        prompts.append((attempts_remaining, is_retry))
        return _PASSWORD

    controller.on_password_required = provide_password

    statuses: list[tuple[str, str]] = []
    connected: asyncio.Future[None] = asyncio.get_event_loop().create_future()

    def on_status_change(status: str, message: str) -> None:
        statuses.append((status, message))
        if status == "connected" and not connected.done():
            connected.set_result(None)
        elif status == "failed" and not connected.done():
            connected.set_exception(AssertionError(f"connection failed: {message}"))

    controller.on_status_change = on_status_change
    await controller.start()
    await asyncio.wait_for(connected, timeout=_CONNECT_TIMEOUT)

    assert prompts == [(_MAX_PASSWORD_ATTEMPTS, False)], (
        f"expected exactly one prompt, first attempt, full attempts_remaining: {prompts}"
    )

    deadline = asyncio.get_event_loop().time() + _CONNECT_TIMEOUT
    while host.current_status[0] != "connected":
        if asyncio.get_event_loop().time() >= deadline:
            raise AssertionError(f"host never reached 'connected' (stuck at {host.current_status})")
        await asyncio.sleep(0.05)

    await controller.stop()
    await host.shutdown()


def test_untrusted_device_answers_password_prompt_and_connects(
    signaling_server_url: str, tmp_path: Path
) -> None:
    asyncio.run(_run_untrusted_answers_prompt(signaling_server_url, tmp_path))


async def _run_wrong_password_locks_out(url: str, tmp_path: Path) -> None:
    trust_store = TrustStore(tmp_path / "host")
    host = HostSession(url, make_identity("flow-host-lockout"), trust_store, _PASSWORD)
    host.on_connect_request = _approve
    await host.start()

    controller_identity = make_identity("flow-ctrl-lockout")
    prompts: list[tuple[int | None, bool]] = []

    async def always_wrong(attempts_remaining: int | None, is_retry: bool) -> str | None:
        prompts.append((attempts_remaining, is_retry))
        return _WRONG_PASSWORD

    controller = ControllerSession(url, controller_identity, host.device_id, password=None)
    controller.on_password_required = always_wrong
    statuses: list[tuple[str, str]] = []
    terminal: asyncio.Future[None] = asyncio.get_event_loop().create_future()

    def on_status_change(status: str, message: str) -> None:
        statuses.append((status, message))
        if status == "failed" and not terminal.done():
            terminal.set_result(None)

    controller.on_status_change = on_status_change
    await controller.start()
    await asyncio.wait_for(terminal, timeout=_CONNECT_TIMEOUT)

    assert len(prompts) == _MAX_PASSWORD_ATTEMPTS, prompts
    assert prompts[0] == (_MAX_PASSWORD_ATTEMPTS, False)
    assert all(is_retry for _, is_retry in prompts[1:])
    assert controller.auth_failed is True
    assert statuses[-1][0] == "failed"

    deadline = asyncio.get_event_loop().time() + _CONNECT_TIMEOUT
    while host.current_status[0] != "waiting":
        if asyncio.get_event_loop().time() >= deadline:
            raise AssertionError(f"host never settled back to 'waiting' ({host.current_status})")
        await asyncio.sleep(0.05)

    # The actual lockout check: a brand new offer from the same device_id,
    # right after exhausting its attempts, must be declined before the
    # popup - on_connect_request must never even be called.
    popup_called = False

    async def popup_should_not_fire(_sender_id: str) -> bool:
        nonlocal popup_called
        popup_called = True
        return True

    host.on_connect_request = popup_should_not_fire

    second_controller = ControllerSession(url, controller_identity, host.device_id, _PASSWORD)
    second_statuses: list[tuple[str, str]] = []
    second_terminal: asyncio.Future[None] = asyncio.get_event_loop().create_future()

    def on_second_status(status: str, message: str) -> None:
        second_statuses.append((status, message))
        if status == "failed" and not second_terminal.done():
            second_terminal.set_result(None)

    second_controller.on_status_change = on_second_status
    await second_controller.start()
    await asyncio.wait_for(second_terminal, timeout=_CONNECT_TIMEOUT)

    assert popup_called is False, "lockout must decline before the confirmation popup"
    assert second_statuses[-1] == ("failed", "Хост отклонил подключение.")

    await controller.stop()
    await second_controller.stop()
    await host.shutdown()


def test_wrong_password_exhausts_attempts_and_locks_out(
    signaling_server_url: str, tmp_path: Path
) -> None:
    asyncio.run(_run_wrong_password_locks_out(signaling_server_url, tmp_path))


async def _run_failed_password_auth_leaves_no_history(url: str, tmp_path: Path) -> None:
    """Project plan, stage 8Ж: a stranger who fails/exhausts the password
    must not get a "Входящие" history entry - before this stage,
    _run_trust_check recorded one unconditionally as soon as its own
    (unrelated) signature check passed, regardless of whether _run_auth
    (running independently) ever let the connection through."""
    trust_store = TrustStore(tmp_path / "host")
    host = HostSession(url, make_identity("flow-host-nohist"), trust_store, _PASSWORD)
    host.on_connect_request = _approve
    await host.start()

    controller_identity = make_identity("flow-ctrl-nohist")

    async def always_wrong(_attempts_remaining: int | None, _is_retry: bool) -> str | None:
        return _WRONG_PASSWORD

    controller = ControllerSession(url, controller_identity, host.device_id, password=None)
    controller.on_password_required = always_wrong
    terminal: asyncio.Future[None] = asyncio.get_event_loop().create_future()

    def on_status_change(status: str, message: str) -> None:
        if status == "failed" and not terminal.done():
            terminal.set_result(None)

    controller.on_status_change = on_status_change
    await controller.start()
    await asyncio.wait_for(terminal, timeout=_CONNECT_TIMEOUT)

    deadline = asyncio.get_event_loop().time() + _CONNECT_TIMEOUT
    while host.current_status[0] != "waiting":
        if asyncio.get_event_loop().time() >= deadline:
            raise AssertionError(f"host never settled back to 'waiting' ({host.current_status})")
        await asyncio.sleep(0.05)

    assert trust_store.find(controller_identity.device_id) is None, (
        "a failed/exhausted password attempt must not leave a history record"
    )

    await controller.stop()
    await host.shutdown()


def test_failed_password_auth_leaves_no_history(signaling_server_url: str, tmp_path: Path) -> None:
    asyncio.run(_run_failed_password_auth_leaves_no_history(signaling_server_url, tmp_path))


async def _run_trust_candidate_rejected_on_key_change(url: str, tmp_path: Path) -> None:
    trust_store = TrustStore(tmp_path / "host")
    host_identity = make_identity("flow-host-trust")
    first_controller_identity = make_identity("flow-ctrl-trust")

    host = HostSession(url, host_identity, trust_store, _PASSWORD)
    host.on_connect_request = _approve
    await host.start()

    first_controller = ControllerSession(url, first_controller_identity, host.device_id, _PASSWORD)
    first_connected: asyncio.Future[None] = asyncio.get_event_loop().create_future()

    def on_first_status(status: str, message: str) -> None:
        if status == "connected" and not first_connected.done():
            first_connected.set_result(None)

    first_controller.on_status_change = on_first_status
    await first_controller.start()
    await asyncio.wait_for(first_connected, timeout=_CONNECT_TIMEOUT)

    deadline = asyncio.get_event_loop().time() + _CONNECT_TIMEOUT
    while trust_store.find(first_controller.device_id) is None:
        if asyncio.get_event_loop().time() >= deadline:
            raise AssertionError("trust history was never seeded")
        await asyncio.sleep(0.05)

    await first_controller.stop()
    await host.stop_session()
    await asyncio.sleep(0.5)

    trust_store.set_trusted(first_controller.device_id, True, source="test")

    # Project plan, stage 8Ж: snapshot before the impostor connects, to
    # prove its rejected attempt doesn't touch history - flag_key_changed
    # (called below) legitimately does update the fingerprint/trusted/
    # key_changed_warning fields, but must not bump last_seen, since that's
    # what "record_successful_session" (a real, admitted session) would do.
    record_before_impostor = trust_store.find(first_controller.device_id)
    assert record_before_impostor is not None

    # Not currently accepting strangers at all - proves there is truly no
    # password fallback available for the impostor below (see
    # HostSession._reject_trust_candidate's docstring).
    host.password = None
    host.on_connect_request = None

    # Same device_id, but a brand new (different) key - simulates a
    # reinstall/impostor claiming an already-trusted identity.
    impostor_identity = make_identity(first_controller_identity.device_id)
    impostor = ControllerSession(url, impostor_identity, host.device_id, password=None)
    statuses: list[tuple[str, str]] = []
    terminal: asyncio.Future[None] = asyncio.get_event_loop().create_future()

    def on_impostor_status(status: str, message: str) -> None:
        statuses.append((status, message))
        if status == "failed" and not terminal.done():
            terminal.set_result(None)

    impostor.on_status_change = on_impostor_status
    await impostor.start()
    await asyncio.wait_for(terminal, timeout=_CONNECT_TIMEOUT)

    assert impostor.auth_failed is True
    assert statuses[-1] == (
        "failed",
        "Ключ доверенного устройства изменился - подключение отклонено.",
    )

    # Project plan, stage 8Ж: a rejected trust-candidate (bad/changed key)
    # must not be recorded as a session - it never went through
    # _run_trust_check's "record_successful_session" branch at all (that
    # branch is only reached for a genuine, matching signature), only
    # through flag_key_changed, which deliberately never touches last_seen.
    record_after_impostor = trust_store.find(first_controller.device_id)
    assert record_after_impostor is not None
    assert record_after_impostor.last_seen == record_before_impostor.last_seen

    deadline = asyncio.get_event_loop().time() + _CONNECT_TIMEOUT
    while host.current_status[0] != "waiting":
        if asyncio.get_event_loop().time() >= deadline:
            raise AssertionError(f"host never settled back to 'waiting' ({host.current_status})")
        await asyncio.sleep(0.05)

    await impostor.stop()
    await host.shutdown()


def test_trust_candidate_with_changed_key_is_rejected_without_password_fallback(
    signaling_server_url: str, tmp_path: Path
) -> None:
    asyncio.run(_run_trust_candidate_rejected_on_key_change(signaling_server_url, tmp_path))


async def _run_password_prompt_cancelled(url: str, tmp_path: Path) -> None:
    trust_store = TrustStore(tmp_path / "host")
    host = HostSession(url, make_identity("flow-host-cancel"), trust_store, _PASSWORD)
    host.on_connect_request = _approve
    await host.start()

    controller = ControllerSession(
        url, make_identity("flow-ctrl-cancel"), host.device_id, password=None
    )

    async def cancel_immediately(_attempts_remaining: int | None, _is_retry: bool) -> str | None:
        return None

    controller.on_password_required = cancel_immediately
    statuses: list[tuple[str, str]] = []
    terminal: asyncio.Future[None] = asyncio.get_event_loop().create_future()

    def on_status_change(status: str, message: str) -> None:
        statuses.append((status, message))
        if status == "cancelled" and not terminal.done():
            terminal.set_result(None)

    controller.on_status_change = on_status_change
    await controller.start()
    # A short deadline, well under the host's own _PASSWORD_PROMPT_TIMEOUT
    # (60s) - proves cancellation is immediate, not "eventually times out
    # on the host's own clock".
    await asyncio.wait_for(terminal, timeout=10.0)

    assert statuses[-1] == ("cancelled", "Подключение отменено.")

    # _set_status("cancelled", ...) fires *before* _run_auth awaits its own
    # pc.close() - poll instead of asserting immediately, or this races the
    # background task that's still in the middle of closing.
    deadline = asyncio.get_event_loop().time() + _CONNECT_TIMEOUT
    while controller._pc is None or controller._pc.connectionState not in ("closed", "closing"):
        if asyncio.get_event_loop().time() >= deadline:
            raise AssertionError(
                f"pc never closed after cancellation (stuck at "
                f"{controller._pc.connectionState if controller._pc else None!r})"
            )
        await asyncio.sleep(0.05)

    await controller.stop()
    await host.shutdown()


def test_password_prompt_cancelled_closes_quickly(
    signaling_server_url: str, tmp_path: Path
) -> None:
    asyncio.run(_run_password_prompt_cancelled(signaling_server_url, tmp_path))


async def _run_failed_controller_auth_never_reaches_on_track(url: str, tmp_path: Path) -> None:
    """Project plan, stage 8Ж: the controller-side half of the history-
    timing audit (see main_window.py::_open_viewer's comment). Unlike the
    host side, no code changed here - this pins down the invariant that
    made a fix unnecessary: on_track (what main_window.py's
    record_outgoing_session call is gated behind, via ConnectScreen.
    track_received) is only ever invoked from _mark_verified, so a failed
    auth attempt must never reach it."""
    trust_store = TrustStore(tmp_path / "host")
    host = HostSession(url, make_identity("flow-host-ctrl-nohist"), trust_store, _PASSWORD)
    host.on_connect_request = _approve
    await host.start()

    controller = ControllerSession(
        url, make_identity("flow-ctrl-ctrl-nohist"), host.device_id, password=None
    )

    async def always_wrong(_attempts_remaining: int | None, _is_retry: bool) -> str | None:
        return _WRONG_PASSWORD

    controller.on_password_required = always_wrong
    on_track_called = False

    def on_track(_track: MediaStreamTrack) -> None:
        nonlocal on_track_called
        on_track_called = True

    controller.on_track = on_track
    terminal: asyncio.Future[None] = asyncio.get_event_loop().create_future()

    def on_status_change(status: str, message: str) -> None:
        if status == "failed" and not terminal.done():
            terminal.set_result(None)

    controller.on_status_change = on_status_change
    await controller.start()
    await asyncio.wait_for(terminal, timeout=_CONNECT_TIMEOUT)

    assert on_track_called is False, "a failed auth attempt must never hand over the video track"

    await controller.stop()
    await host.shutdown()


def test_failed_controller_auth_never_reaches_on_track(
    signaling_server_url: str, tmp_path: Path
) -> None:
    asyncio.run(_run_failed_controller_auth_never_reaches_on_track(signaling_server_url, tmp_path))
