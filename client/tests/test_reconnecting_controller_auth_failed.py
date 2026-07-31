"""Unit test (project plan, stage 8Е) for ReconnectingController's
should_reconnect guard: ``ControllerSession.auth_failed`` (a host's explicit
refusal - wrong-password attempts exhausted, or a failed trust check) must
not trigger a reconnect, same as ``host_ended_session`` already doesn't.

Uses a fake ``ControllerSession`` monkeypatched into
``app.webrtc.reconnecting_controller`` so this exercises
``ReconnectingController``'s own status-change/reconnect-decision logic
without any real network/WebRTC negotiation - see
``tests/test_trusted_reconnect_no_password.py`` and friends for the
end-to-end integration coverage of the underlying password/trust flows
themselves.
"""

import asyncio

import pytest
from conftest import make_identity

from app.webrtc import reconnecting_controller as rc_module
from app.webrtc.reconnecting_controller import ReconnectingController
from app.webrtc.signaling_hub import SignalingHub


class _FakeControllerSession:
    """Just enough surface for ReconnectingController to drive - no pc, no
    signaling, nothing network-shaped."""

    instances: list["_FakeControllerSession"] = []

    def __init__(
        self,
        server: str,
        identity: object,
        target_id: str,
        password: str | None,
        hub: object = None,
    ) -> None:
        self.on_status_change = None
        self.on_track = None
        self.on_password_required = None
        self.host_ended_session = False
        self.auth_failed = False
        _FakeControllerSession.instances.append(self)

    async def start(self) -> None:
        return None


@pytest.fixture(autouse=True)
def _reset_instances() -> None:
    _FakeControllerSession.instances = []


def test_auth_failed_does_not_trigger_a_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rc_module, "ControllerSession", _FakeControllerSession)

    statuses: list[tuple[str, str]] = []

    async def scenario() -> None:
        identity = make_identity("reconnect-guard-test")
        wrapper = ReconnectingController(
            SignalingHub("ws://example.invalid", identity), identity, "target-id", None
        )
        wrapper.on_status_change = lambda status, message: statuses.append((status, message))
        await wrapper.start()

        session = _FakeControllerSession.instances[0]
        assert session.on_status_change is not None

        # Reaches "connected" first - _ever_connected becomes True, matching
        # the real scenario this guards against (a device that already
        # connected once, e.g. via trust, before something changed).
        session.on_status_change("connected", "Подключено")

        # Then a refusal, not a drop - see AuthMessage/SessionEndMessage's
        # docstrings (shared/protocol.py) for wrong_password/trust_failed.
        session.auth_failed = True
        session.on_status_change(
            "failed", "Ключ доверенного устройства изменился - подключение отклонено."
        )

        # Give a wrongly-scheduled reconnect task a chance to run its
        # synchronous prefix (_reconnect() calls _set_status("reconnecting",
        # ...) before its own backoff sleep) - if the guard were broken,
        # this would show up in `statuses` below.
        await asyncio.sleep(0)

    asyncio.run(scenario())

    assert not any(status == "reconnecting" for status, _ in statuses), (
        f"auth_failed should have suppressed reconnect, but got: {statuses}"
    )
    assert statuses[-1] == (
        "failed",
        "Ключ доверенного устройства изменился - подключение отклонено.",
    )
    assert len(_FakeControllerSession.instances) == 1
