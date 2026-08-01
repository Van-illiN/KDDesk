"""Tests for the non-GUI parts of client/app/gui/connections_screen.py
(project plan, stage 8Е.3) - only the module-level ``_forget_connection``
helper, which is a plain function precisely so it's testable without a
``QApplication`` (importing PySide6 widgets is fine, constructing one isn't
needed here).
"""

from pathlib import Path

import numpy as np

from app.gui.connections_screen import _forget_connection
from app.thumbnails import save_thumbnail, thumbnail_path
from app.trust import TrustStore


def test_forget_incoming_trusted_record_revokes_trust(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a", source="test")
    store.set_trusted("device-1", True, source="test")
    record = store.find("device-1")
    assert record is not None

    _forget_connection(store, record)

    assert store.find("device-1") is None
    assert not store.is_trusted("device-1", "fingerprint-a")


def test_forget_outgoing_record_deletes_its_thumbnail(tmp_path: Path) -> None:
    store = TrustStore(tmp_path)
    store.record_outgoing_session("device-2", source="test")
    frame = np.zeros((10, 10, 3), dtype=np.uint8)
    save_thumbnail("device-2", frame, tmp_path)
    assert thumbnail_path("device-2", tmp_path).exists()

    record = next(r for r in store.all_records() if r.direction == "outgoing")
    _forget_connection(store, record, tmp_path)

    assert store.all_records() == []
    assert not thumbnail_path("device-2", tmp_path).exists()


def test_forget_incoming_record_does_not_touch_an_outgoing_thumbnail(tmp_path: Path) -> None:
    """Deleting an incoming record must not reach for a thumbnail file at
    all - only outgoing entries ever have one."""
    store = TrustStore(tmp_path)
    store.record_successful_session("device-1", "fingerprint-a", source="test")
    store.record_outgoing_session("device-1", source="test")
    frame = np.zeros((10, 10, 3), dtype=np.uint8)
    save_thumbnail("device-1", frame, tmp_path)

    incoming = next(r for r in store.all_records() if r.direction == "incoming")
    _forget_connection(store, incoming, tmp_path)

    remaining = store.all_records()
    assert len(remaining) == 1
    assert remaining[0].direction == "outgoing"
    assert thumbnail_path("device-1", tmp_path).exists()
