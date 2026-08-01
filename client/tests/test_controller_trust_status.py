"""Regression tests for the 9И "blind fix" (project plan, 9И / 9Н) - the
three quiet exits in ``ControllerSession._run_controller_trust()``.

Only the ``InvalidStateError`` exit (the "trust" channel closed before the
signed response could be sent) is promoted to a visible "failed" status. The
two ``TimeoutError`` exits are left exactly as before - they are the
*routine* outcome of a password-only login racing ``_run_auth`` (which has
no timeout of its own while waiting for the user to type a password): making
either of them set "failed" would yank an in-progress password dialog away
on any login slower than ``_TRUST_TIMEOUT``. 9И's actual repro (one-sided
trust revocation hanging the controller) is not diagnosed or fixed here.

No pytest-asyncio (matching the rest of client/tests): each scenario runs
via asyncio.run(). A minimal fake stands in for the "trust" RTCDataChannel -
``_run_controller_trust`` only ever calls ``.on("message")``/``.send()`` on
it.
"""

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from aiortc import InvalidStateError
from conftest import make_identity
from protocol import TrustMessage

from app.webrtc import controller_session as controller_session_module
from app.webrtc.controller_session import ControllerSession

_DEVICE_ID = "trust-blind-fix-controller"
_TARGET_ID = "trust-blind-fix-host"


class _FakeDescription:
    def __init__(self, sdp: str) -> None:
        self.sdp = sdp


class _FakePc:
    def __init__(self) -> None:
        self.localDescription = _FakeDescription("local-sdp")
        self.remoteDescription = _FakeDescription("remote-sdp")


class _FakeTrustChannel:
    def __init__(self) -> None:
        self._message_handler: Callable[[str | bytes], None] | None = None
        self.send_exception: Exception | None = None
        self.sent: list[str] = []

    def on(self, event: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            if event == "message":
                self._message_handler = func
            return func

        return decorator

    def send(self, text: str) -> None:
        if self.send_exception is not None:
            raise self.send_exception
        self.sent.append(text)

    def push(self, text: str) -> None:
        assert self._message_handler is not None
        self._message_handler(text)


@pytest.fixture(autouse=True)
def _fixed_fingerprints(monkeypatch: pytest.MonkeyPatch) -> None:
    # extract_fingerprint() normally parses a real SDP - not needed here,
    # only that it returns something non-None for both sides.
    monkeypatch.setattr(controller_session_module, "extract_fingerprint", lambda sdp: f"fp-{sdp}")


def _session() -> tuple[ControllerSession, _FakeTrustChannel]:
    session = ControllerSession("ws://test", make_identity(_DEVICE_ID), _TARGET_ID, None)
    session._pc = _FakePc()  # type: ignore[assignment]
    channel = _FakeTrustChannel()
    session._trust_channel = channel  # type: ignore[assignment]
    return session, channel


def test_trust_channel_closed_before_response_reports_failed_status() -> None:
    async def scenario() -> None:
        session, channel = _session()
        channel.send_exception = InvalidStateError()
        statuses: list[tuple[str, str]] = []
        session.on_status_change = lambda status, message: statuses.append((status, message))

        task = asyncio.ensure_future(session._run_controller_trust())
        await asyncio.sleep(0)
        channel.push(TrustMessage(type="challenge", challenge="abc").model_dump_json())
        await task

        assert statuses, "the channel closing mid-handshake must reach the UI"
        assert statuses[-1][0] == "failed"

    asyncio.run(scenario())


def test_no_challenge_within_timeout_leaves_status_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Routine for a never-before-seen host or an untrusted device - must not
    fire a status update that could interrupt a concurrently-running password
    prompt."""
    monkeypatch.setattr(controller_session_module, "_TRUST_TIMEOUT", 0.05)

    async def scenario() -> None:
        session, _channel = _session()
        statuses: list[tuple[str, str]] = []
        session.on_status_change = lambda status, message: statuses.append((status, message))

        await session._run_controller_trust()  # no challenge ever arrives

        assert statuses == []

    asyncio.run(scenario())


def test_no_granted_within_timeout_leaves_status_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Routine for a device the host doesn't (yet) trust - the ordinary
    outcome of a plain password login, which must be left to _run_auth."""
    monkeypatch.setattr(controller_session_module, "_TRUST_TIMEOUT", 0.05)

    async def scenario() -> None:
        session, channel = _session()
        statuses: list[tuple[str, str]] = []
        session.on_status_change = lambda status, message: statuses.append((status, message))

        task = asyncio.ensure_future(session._run_controller_trust())
        await asyncio.sleep(0)
        channel.push(TrustMessage(type="challenge", challenge="abc").model_dump_json())
        await task  # signed response sent, but "granted" never arrives

        assert channel.sent, "the signed response must have been sent"
        assert statuses == []

    asyncio.run(scenario())
