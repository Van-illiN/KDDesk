"""Tests for client/app/trust.py (project plan, stage 8Б).

All tests use tmp_path via TrustStore(directory=...) - never the real
%LOCALAPPDATA%.
"""

import json
import logging
from pathlib import Path

import pytest

from app.trust import TrustStore


def test_unknown_device_has_no_record(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    assert store.find("device-1") is None
    assert not store.is_trusted("device-1", "fingerprint-a")


def test_first_session_creates_an_untrusted_record(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a", source="test")

    record = store.find("device-1")
    assert record is not None
    assert record.public_key_fingerprint == "fingerprint-a"
    assert record.trusted is False  # nobody is trusted automatically
    assert record.first_seen == record.last_seen
    assert not store.is_trusted("device-1", "fingerprint-a")


def test_set_trusted_promotes_a_known_device(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a", source="test")
    store.set_trusted("device-1", True, source="test")

    assert store.is_trusted("device-1", "fingerprint-a")
    assert not store.is_trusted("device-1", "fingerprint-b")  # different key, same ID


def test_set_trusted_on_unknown_device_is_a_no_op(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.set_trusted("never-seen", True, source="test")
    assert store.find("never-seen") is None


def test_repeat_session_with_same_fingerprint_updates_last_seen(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a", source="test")
    first = store.find("device-1")
    assert first is not None

    store.record_successful_session("device-1", "fingerprint-a", source="test")
    second = store.find("device-1")
    assert second is not None
    assert second.first_seen == first.first_seen
    assert second.trusted == first.trusted


def test_repeat_session_with_different_fingerprint_downgrades_trust(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a", source="test")
    store.set_trusted("device-1", True, source="test")
    assert store.is_trusted("device-1", "fingerprint-a")

    store.record_successful_session("device-1", "fingerprint-b", source="test")

    record = store.find("device-1")
    assert record is not None
    assert record.trusted is False
    assert record.key_changed_warning is True
    assert record.public_key_fingerprint == "fingerprint-b"


def test_flag_key_changed_downgrades_without_counting_as_a_session(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a", source="test")
    store.set_trusted("device-1", True, source="test")
    before = store.find("device-1")
    assert before is not None

    store.flag_key_changed("device-1", "fingerprint-b", source="test")

    after = store.find("device-1")
    assert after is not None
    assert after.trusted is False
    assert after.key_changed_warning is True
    assert after.public_key_fingerprint == "fingerprint-b"
    assert after.last_seen == before.last_seen  # not treated as a successful session


def test_set_trusted_clears_the_key_changed_warning(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a", source="test")
    store.set_trusted("device-1", True, source="test")
    # Triggers the warning.
    store.record_successful_session("device-1", "fingerprint-b", source="test")

    store.set_trusted("device-1", True, source="test")  # human resolved it

    record = store.find("device-1")
    assert record is not None
    assert record.key_changed_warning is False
    assert record.trusted is True


def test_all_records_survives_a_reload(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a", source="test")
    store.record_successful_session("device-2", "fingerprint-b", source="test")
    store.set_trusted("device-2", True, source="test")

    reloaded = TrustStore(tmp_path)
    ids = {r.device_id: r for r in reloaded.all_records()}
    assert set(ids) == {"device-1", "device-2"}
    assert ids["device-2"].trusted is True
    assert ids["device-1"].trusted is False


def test_format_version_is_written(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a", source="test")

    data = json.loads((tmp_path / "trusted_devices.json").read_text(encoding="utf-8"))
    # Bumped to 2 in stage 8Е.3 (the "direction" field) - see
    # test_v1_file_without_direction_is_read_as_incoming for why v1 files
    # are still readable rather than quarantined.
    assert data["format_version"] == 2


def test_unknown_fields_are_ignored(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a", source="test")

    path = tmp_path / "trusted_devices.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["devices"][0]["some_future_field"] = "value"
    data["some_other_future_field"] = {"nested": True}
    path.write_text(json.dumps(data), encoding="utf-8")

    reloaded = TrustStore(tmp_path)
    record = reloaded.find("device-1")
    assert record is not None
    assert record.public_key_fingerprint == "fingerprint-a"


def test_corrupt_file_is_quarantined_and_replaced_with_empty_store(tmp_path: Path) -> None:
    path = tmp_path / "trusted_devices.json"
    tmp_path.mkdir(parents=True, exist_ok=True)
    path.write_text("not valid json {{{", encoding="utf-8")

    store = TrustStore(tmp_path)

    assert store.all_records() == []
    assert (tmp_path / "trusted_devices.json.bak").exists()


def test_wrong_format_version_is_quarantined(tmp_path: Path) -> None:
    path = tmp_path / "trusted_devices.json"
    tmp_path.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"format_version": 999, "devices": []}), encoding="utf-8")

    store = TrustStore(tmp_path)

    assert store.all_records() == []
    assert (tmp_path / "trusted_devices.json.bak").exists()


def test_v1_file_without_direction_is_read_as_incoming(tmp_path: Path) -> None:
    """Project plan, stage 8Е.3: a v1 file predates the "direction" field -
    every record in one was, by construction, something the host recorded
    about an incoming controller. Unlike test_wrong_format_version_is_
    quarantined, this must NOT be treated as corruption - real trust data
    from before this stage must keep loading."""
    path = tmp_path / "trusted_devices.json"
    tmp_path.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "format_version": 1,
                "devices": [
                    {
                        "device_id": "device-1",
                        "public_key_fingerprint": "fingerprint-a",
                        "first_seen": "2026-01-01T00:00:00",
                        "last_seen": "2026-01-01T00:00:00",
                        "trusted": True,
                        "key_changed_warning": False,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    store = TrustStore(tmp_path)

    record = store.find("device-1")
    assert record is not None
    assert record.direction == "incoming"
    assert record.trusted is True
    assert not (tmp_path / "trusted_devices.json.bak").exists()


def test_record_outgoing_session_creates_and_updates_separately_from_incoming(
    tmp_path: Path,
) -> None:
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a", source="test")
    store.record_outgoing_session("device-1", source="test")

    records = {r.direction: r for r in store.all_records() if r.device_id == "device-1"}
    assert set(records) == {"incoming", "outgoing"}
    assert records["incoming"].public_key_fingerprint == "fingerprint-a"
    assert records["outgoing"].public_key_fingerprint == ""
    assert records["outgoing"].trusted is False

    outgoing_first = records["outgoing"]
    store.record_outgoing_session("device-1", source="test")
    outgoing_second = next(
        r for r in store.all_records() if r.device_id == "device-1" and r.direction == "outgoing"
    )
    assert outgoing_second.first_seen == outgoing_first.first_seen


def test_forget_removes_only_the_given_direction(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a", source="test")
    store.record_outgoing_session("device-1", source="test")

    store.forget("device-1", "incoming", source="test")

    remaining = [r for r in store.all_records() if r.device_id == "device-1"]
    assert len(remaining) == 1
    assert remaining[0].direction == "outgoing"


def test_forget_of_trusted_incoming_record_revokes_trust(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a", source="test")
    store.set_trusted("device-1", True, source="test")
    assert store.is_trusted("device-1", "fingerprint-a")

    store.forget("device-1", "incoming", source="test")

    assert store.find("device-1") is None
    assert not store.is_trusted("device-1", "fingerprint-a")

    # A fresh connection afterward creates a brand new, untrusted record -
    # deletion doesn't leave anything behind for trust to resurrect from.
    store.record_successful_session("device-1", "fingerprint-a", source="test")
    assert not store.is_trusted("device-1", "fingerprint-a")


def test_forget_of_unknown_record_is_a_no_op(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.forget("never-seen", "incoming", source="test")  # must not raise
    assert store.all_records() == []


# --- Logging of trust changes (project plan, stage 9К) ---------------------
#
# Trust changes used to happen entirely silently: the stage 9И incident (a
# device whose tile had been deleted could no longer connect, and the host
# logged two "wrong password" lines) had to be reconstructed from the user's
# memory because nothing recorded what the store actually did or why. One
# INFO line per mutation, naming the device and who asked for the change, is
# what makes that reconstructible from a log instead.


def _trust_log(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "app.trust"]


def test_record_successful_session_is_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = TrustStore(tmp_path)
    with caplog.at_level(logging.INFO, logger="app.trust"):
        store.record_successful_session("device-1", "fingerprint-a", source="handshake:session-ok")

    (line,) = _trust_log(caplog)
    assert "device-1" in line
    assert "source=handshake:session-ok" in line


def test_record_outgoing_session_is_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = TrustStore(tmp_path)
    with caplog.at_level(logging.INFO, logger="app.trust"):
        store.record_outgoing_session("device-2", source="viewer:outgoing-session")

    (line,) = _trust_log(caplog)
    assert "device-2" in line
    assert "source=viewer:outgoing-session" in line


def test_flag_key_changed_is_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a", source="test")
    store.set_trusted("device-1", True, source="test")

    with caplog.at_level(logging.INFO, logger="app.trust"):
        store.flag_key_changed("device-1", "fingerprint-b", source="handshake:key-changed")

    (line,) = _trust_log(caplog)
    assert "device-1" in line
    assert "source=handshake:key-changed" in line
    # The transition itself, not just the end state - "was it trusted a
    # moment ago?" is the question a trust incident turns on.
    assert "trusted: True -> False" in line


def test_set_trusted_is_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a", source="test")

    with caplog.at_level(logging.INFO, logger="app.trust"):
        store.set_trusted("device-1", True, source="ui:trust-toggle")

    (line,) = _trust_log(caplog)
    assert "device-1" in line
    assert "source=ui:trust-toggle" in line
    assert "trusted: False -> True" in line


def test_forget_is_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """For an incoming record this line *is* the record of trust being
    revoked - the exact event at the centre of the 9И incident."""
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a", source="test")
    store.set_trusted("device-1", True, source="test")

    with caplog.at_level(logging.INFO, logger="app.trust"):
        store.forget("device-1", "incoming", source="ui:tile-delete")

    (line,) = _trust_log(caplog)
    assert "device-1" in line
    assert "source=ui:tile-delete" in line
    assert "trusted=True" in line  # what was thrown away


def test_fingerprints_are_logged_truncated(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Full fingerprints add nothing to diagnosis and make lines unreadable."""
    long_fingerprint = "a" * 64
    store = TrustStore(tmp_path)

    with caplog.at_level(logging.INFO, logger="app.trust"):
        store.record_successful_session("device-1", long_fingerprint, source="test")

    (line,) = _trust_log(caplog)
    assert long_fingerprint not in line
    assert "a" * 16 in line
