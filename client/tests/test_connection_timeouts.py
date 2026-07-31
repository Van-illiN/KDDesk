"""Neither side may wait forever (project plan, stage 9З).

Two independent failures with the same shape - a connection stuck somewhere
between "negotiated" and "working", in a state nothing was watching for:

- **Host**: ``_on_offer`` refuses a new offer while ``self._pc`` is set, and
  the slot was only ever freed from the connectionstatechange handler, on
  closed/failed/disconnected. A pc stuck in "connecting" (ICE never converged
  but never gave up either) reaches none of those, so the slot stayed taken
  until the app was restarted - the real source of "Устройство занято другим
  подключением".
- **Controller**: "Offer sent ..., waiting for an answer" was simply where the
  log ended. The user saw an unbounded wait with no message at all.

Timeouts are shortened to milliseconds here; the real values and the reasoning
behind them live next to the constants themselves.
"""

import asyncio
import inspect
from pathlib import Path

import pytest
from conftest import make_identity

from app.trust import TrustStore
from app.webrtc import controller_session as controller_session_module
from app.webrtc import host_session as host_session_module
from app.webrtc.controller_session import ControllerSession
from app.webrtc.host_session import HostSession
from app.webrtc.signaling_hub import SignalingHub

_TICK = 0.05


class _StuckPeerConnection:
    """A pc that negotiated and then went nowhere - exactly the state that
    used to hold the host's session slot until the process was restarted."""

    def __init__(self) -> None:
        self.connectionState = "connecting"
        self.iceConnectionState = "checking"
        self.iceGatheringState = "complete"
        self.closed = False

    async def close(self) -> None:
        self.closed = True


def _host(tmp_path: Path, label: str) -> HostSession:
    return HostSession("ws://test", make_identity(label), TrustStore(tmp_path))


def _controller(label: str) -> ControllerSession:
    identity = make_identity(label)
    return ControllerSession(
        "ws://test", identity, "some-remote-host", None, hub=SignalingHub("ws://test", identity)
    )


# --- host: the stuck session slot ------------------------------------------


def test_a_connection_stuck_in_connecting_frees_the_host_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(host_session_module, "_CONNECT_TIMEOUT", _TICK)

    async def scenario() -> None:
        host = _host(tmp_path, "timeout-host")
        pc = _StuckPeerConnection()
        host._pc = pc  # type: ignore[assignment]
        host._arm_connect_watchdog(pc, "some-controller")  # type: ignore[arg-type]

        await asyncio.sleep(_TICK * 6)

        assert pc.closed, "the stuck connection was never closed"
        assert host._pc is None, "the slot is still taken - the next offer would be declined busy"

    asyncio.run(scenario())


def test_a_connection_that_comes_up_in_time_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The watchdog must tell "still negotiating" apart from "dead" - tearing
    down a session that simply took a moment would be far worse than the bug
    it fixes."""
    monkeypatch.setattr(host_session_module, "_CONNECT_TIMEOUT", _TICK)

    async def scenario() -> None:
        host = _host(tmp_path, "timeout-host-ok")
        pc = _StuckPeerConnection()
        host._pc = pc  # type: ignore[assignment]
        host._arm_connect_watchdog(pc, "some-controller")  # type: ignore[arg-type]
        pc.connectionState = "connected"

        await asyncio.sleep(_TICK * 6)

        assert not pc.closed
        assert host._pc is pc

    asyncio.run(scenario())


def test_a_human_at_the_confirmation_prompt_is_not_on_the_clock() -> None:
    """Structural rather than behavioural, because the property is structural:
    the confirmation prompt runs in _try_admit_stranger, which returns before
    _on_offer creates a pc at all, and the watchdog is armed only after the
    answer goes out - so a human thinking at the popup is off this clock by
    construction. An edit that moved the prompt after pc creation would put
    them on a 20-second fuse; this is what would notice.
    """
    source = inspect.getsource(HostSession._on_offer)
    assert (
        source.index("_try_admit_stranger")
        < source.index("RTCPeerConnection(")
        < source.index("_arm_connect_watchdog")
    )


# --- controller: waiting for an answer -------------------------------------


def test_no_answer_at_all_reports_a_silent_host() -> None:
    async def scenario() -> None:
        session = _controller("timeout-controller")
        statuses: list[tuple[str, str]] = []
        session.on_status_change = lambda status, message: statuses.append((status, message))

        session._arm_answer_watchdog(_TICK)
        await asyncio.sleep(_TICK * 6)

        assert statuses, "the controller waited silently - the defect this fixes"
        status, message = statuses[-1]
        assert status == "failed"
        assert "не отвечает" in message

    asyncio.run(scenario())


def test_a_host_showing_its_prompt_gets_a_different_message() -> None:
    """CONNECT_PENDING means a human is deciding. Timing out then has a
    different cause and must not accuse the host of being unreachable."""

    async def scenario() -> None:
        session = _controller("timeout-controller-pending")
        statuses: list[tuple[str, str]] = []
        session.on_status_change = lambda status, message: statuses.append((status, message))

        session._host_is_asking = True
        session._arm_answer_watchdog(_TICK)
        await asyncio.sleep(_TICK * 6)

        status, message = statuses[-1]
        assert status == "failed"
        assert "не подтвердил" in message

    asyncio.run(scenario())


def test_the_pending_budget_is_longer_than_the_hosts_own_prompt_timeout() -> None:
    """The extended deadline only works if it outlasts the host's auto-decline
    - otherwise the controller gives up moments before the real verdict
    arrives and reports the wrong thing."""
    pending_budget = controller_session_module._ANSWER_TIMEOUT_PENDING
    assert pending_budget > host_session_module._CONFIRMATION_TIMEOUT


def test_an_answer_that_arrives_stops_the_answer_watchdog() -> None:
    async def scenario() -> None:
        session = _controller("timeout-controller-answered")
        statuses: list[tuple[str, str]] = []
        session.on_status_change = lambda status, message: statuses.append((status, message))

        session._arm_answer_watchdog(_TICK)
        session._answer_received = True
        await asyncio.sleep(_TICK * 6)

        assert statuses == [], f"an answered attempt was failed anyway: {statuses}"

    asyncio.run(scenario())


def test_losing_signaling_mid_attempt_says_so_instead_of_blaming_the_host() -> None:
    """The hub reconnecting under an unverified attempt ends it: the answer is
    going to a socket the server already dropped and cannot arrive on the
    replacement. Fail immediately with the real reason instead of letting the
    answer timeout run out and blame a host that did nothing wrong."""

    async def scenario() -> None:
        session = _controller("timeout-controller-lost")
        statuses: list[tuple[str, str]] = []
        session.on_status_change = lambda status, message: statuses.append((status, message))

        session._arm_answer_watchdog(60.0)  # long on purpose - must not be what fires
        session._on_signaling_lost()

        status, message = statuses[-1]
        assert status == "failed"
        assert "Связь с сервером прервалась" in message
        assert "не отвечает" not in message

    asyncio.run(scenario())


def test_a_verified_session_ignores_a_signaling_drop() -> None:
    """Once P2P is up, signaling is irrelevant - a drop must not disturb a
    working session."""

    async def scenario() -> None:
        session = _controller("timeout-controller-verified")
        statuses: list[tuple[str, str]] = []
        session.on_status_change = lambda status, message: statuses.append((status, message))
        session._verified = True

        session._on_signaling_lost()

        assert statuses == []

    asyncio.run(scenario())
