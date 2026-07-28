"""Tests for client/app/trust.py (project plan, stage 8Б).

All tests use tmp_path via TrustStore(directory=...) - never the real
%LOCALAPPDATA%.
"""

import json
from pathlib import Path

from app.trust import TrustStore


def test_unknown_device_has_no_record(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    assert store.find("device-1") is None
    assert not store.is_trusted("device-1", "fingerprint-a")


def test_first_session_creates_an_untrusted_record(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a")

    record = store.find("device-1")
    assert record is not None
    assert record.public_key_fingerprint == "fingerprint-a"
    assert record.trusted is False  # nobody is trusted automatically
    assert record.first_seen == record.last_seen
    assert not store.is_trusted("device-1", "fingerprint-a")


def test_set_trusted_promotes_a_known_device(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a")
    store.set_trusted("device-1", True)

    assert store.is_trusted("device-1", "fingerprint-a")
    assert not store.is_trusted("device-1", "fingerprint-b")  # different key, same ID


def test_set_trusted_on_unknown_device_is_a_no_op(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.set_trusted("never-seen", True)
    assert store.find("never-seen") is None


def test_repeat_session_with_same_fingerprint_updates_last_seen(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a")
    first = store.find("device-1")
    assert first is not None

    store.record_successful_session("device-1", "fingerprint-a")
    second = store.find("device-1")
    assert second is not None
    assert second.first_seen == first.first_seen
    assert second.trusted == first.trusted


def test_repeat_session_with_different_fingerprint_downgrades_trust(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a")
    store.set_trusted("device-1", True)
    assert store.is_trusted("device-1", "fingerprint-a")

    store.record_successful_session("device-1", "fingerprint-b")

    record = store.find("device-1")
    assert record is not None
    assert record.trusted is False
    assert record.key_changed_warning is True
    assert record.public_key_fingerprint == "fingerprint-b"


def test_flag_key_changed_downgrades_without_counting_as_a_session(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a")
    store.set_trusted("device-1", True)
    before = store.find("device-1")
    assert before is not None

    store.flag_key_changed("device-1", "fingerprint-b")

    after = store.find("device-1")
    assert after is not None
    assert after.trusted is False
    assert after.key_changed_warning is True
    assert after.public_key_fingerprint == "fingerprint-b"
    assert after.last_seen == before.last_seen  # not treated as a successful session


def test_set_trusted_clears_the_key_changed_warning(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a")
    store.set_trusted("device-1", True)
    store.record_successful_session("device-1", "fingerprint-b")  # triggers the warning

    store.set_trusted("device-1", True)  # human resolved it

    record = store.find("device-1")
    assert record is not None
    assert record.key_changed_warning is False
    assert record.trusted is True


def test_all_records_survives_a_reload(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a")
    store.record_successful_session("device-2", "fingerprint-b")
    store.set_trusted("device-2", True)

    reloaded = TrustStore(tmp_path)
    ids = {r.device_id: r for r in reloaded.all_records()}
    assert set(ids) == {"device-1", "device-2"}
    assert ids["device-2"].trusted is True
    assert ids["device-1"].trusted is False


def test_format_version_is_written(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a")

    data = json.loads((tmp_path / "trusted_devices.json").read_text(encoding="utf-8"))
    # Bumped to 2 in stage 8Е.3 (the "direction" field) - see
    # test_v1_file_without_direction_is_read_as_incoming for why v1 files
    # are still readable rather than quarantined.
    assert data["format_version"] == 2


def test_unknown_fields_are_ignored(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a")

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
    store.record_successful_session("device-1", "fingerprint-a")
    store.record_outgoing_session("device-1")

    records = {r.direction: r for r in store.all_records() if r.device_id == "device-1"}
    assert set(records) == {"incoming", "outgoing"}
    assert records["incoming"].public_key_fingerprint == "fingerprint-a"
    assert records["outgoing"].public_key_fingerprint == ""
    assert records["outgoing"].trusted is False

    outgoing_first = records["outgoing"]
    store.record_outgoing_session("device-1")
    outgoing_second = next(
        r for r in store.all_records() if r.device_id == "device-1" and r.direction == "outgoing"
    )
    assert outgoing_second.first_seen == outgoing_first.first_seen


def test_forget_removes_only_the_given_direction(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a")
    store.record_outgoing_session("device-1")

    store.forget("device-1", "incoming")

    remaining = [r for r in store.all_records() if r.device_id == "device-1"]
    assert len(remaining) == 1
    assert remaining[0].direction == "outgoing"


def test_forget_of_trusted_incoming_record_revokes_trust(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a")
    store.set_trusted("device-1", True)
    assert store.is_trusted("device-1", "fingerprint-a")

    store.forget("device-1", "incoming")

    assert store.find("device-1") is None
    assert not store.is_trusted("device-1", "fingerprint-a")

    # A fresh connection afterward creates a brand new, untrusted record -
    # deletion doesn't leave anything behind for trust to resurrect from.
    store.record_successful_session("device-1", "fingerprint-a")
    assert not store.is_trusted("device-1", "fingerprint-a")


def test_forget_of_unknown_record_is_a_no_op(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.forget("never-seen", "incoming")  # must not raise
    assert store.all_records() == []
