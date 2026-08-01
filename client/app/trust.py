"""Trust store: connection history + trusted-device bookkeeping (project
plan, stage 8Б - TOFU, trust on first use, same model SSH uses; extended in
stage 8Е.3 to also record the controller side's *outgoing* connection
history, for the "Подключения" screen's two tile groups).

Same persistence pattern as ``identity.py``: ``kddesk_data_dir()``,
``format_version``, ``*.bak`` quarantine on corruption, a ``directory``
parameter so tests use ``tmp_path`` instead of the real per-user directory.

Deliberately never talks to the signaling server or anything network-shaped
- purely local bookkeeping the host consults/updates. Matches stage 5's
principle that the server never sees anything the E2EE/trust layer relies
on: it doesn't know which devices are trusted any more than it knows the
password.

Records are keyed by ``(device_id, direction)``, not just ``device_id``
(stage 8Е.3) - the same device can appear once as something *I* connected
to ("outgoing") and once as something that connected to *me* ("incoming"),
independently: the two carry different meaning (an outgoing entry has a
screenshot, an incoming one has the trust toggle) and must be deletable one
without the other.

Every method that changes a record logs one INFO line with the device, the
direction, each changed field as ``old -> new`` and a ``source`` (project
plan, stage 9К). Before this, trust changes were completely invisible: the
stage 9И incident had to be reconstructed from the user's memory rather than
from a log, and the central question - whether the host still considered a
device trusted at the moment an offer arrived - could not be answered at all.

``source`` is a required keyword argument passed in by the caller, and is
deliberately *not* guessed from inside this module by walking the call stack:
the caller knows exactly which user action or protocol step it is, a stack
walk only approximates it, and the value has to stay readable in a log years
from now. Accepted values:

``ui:tile-delete``      the "Подключения" screen's delete button
``ui:trust-toggle``     the "Подключения" screen's trust switch
``handshake:key-changed``  a claimed-trusted device presented a different key
``handshake:session-ok``   a session completed verification
``viewer:outgoing-session``  the controller recorded a connection it made

Fingerprints are logged truncated (:func:`short_fingerprint`) - the full
value adds nothing to diagnosis and makes the lines unreadable. Private keys
never reach this module at all.
"""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ValidationError

from app.paths import kddesk_data_dir

logger = logging.getLogger(__name__)

Direction = Literal["incoming", "outgoing"]

# Project plan, stage 9К - see the module docstring for the accepted values.
# Typed as a plain str rather than a Literal on purpose: a new call site
# should be able to name itself without editing this module, and a value that
# only ever appears in a log line has nothing to gain from static checking.
Source = str

_FINGERPRINT_LOG_CHARS = 16


def short_fingerprint(fingerprint: str) -> str:
    """Fingerprints are long and only their prefix is ever compared by eye."""
    if not fingerprint:
        return "<none>"
    if len(fingerprint) <= _FINGERPRINT_LOG_CHARS:
        return fingerprint
    return f"{fingerprint[:_FINGERPRINT_LOG_CHARS]}…"


def _changes(before: "TrustRecord | None", after: "TrustRecord") -> str:
    """The changed fields as ``name: old -> new``, for one log line.

    Only what actually moved, so a routine last_seen refresh doesn't look
    like a trust change at a glance.
    """
    if before is None:
        return (
            f"created (trusted={after.trusted}, "
            f"fingerprint={short_fingerprint(after.public_key_fingerprint)}, "
            f"key_changed_warning={after.key_changed_warning})"
        )
    parts = []
    if before.trusted != after.trusted:
        parts.append(f"trusted: {before.trusted} -> {after.trusted}")
    if before.public_key_fingerprint != after.public_key_fingerprint:
        parts.append(
            f"fingerprint: {short_fingerprint(before.public_key_fingerprint)} -> "
            f"{short_fingerprint(after.public_key_fingerprint)}"
        )
    if before.key_changed_warning != after.key_changed_warning:
        parts.append(
            f"key_changed_warning: {before.key_changed_warning} -> {after.key_changed_warning}"
        )
    return ", ".join(parts) if parts else "no field changes (last_seen refreshed)"


_FORMAT_VERSION = 2
# Format 1 predates the "direction" field - every record in a v1 file is, by
# construction, something the *host* recorded about an incoming controller
# (outgoing history didn't exist yet), so it's safe to keep reading v1
# files rather than quarantining real trust data just because a new
# optional field was added. Unlike every previous format_version bump in
# this codebase (an exact-match check, anything else treated as
# corruption), this is a genuine multi-version migration - the first one
# this store has needed.
_MIN_SUPPORTED_FORMAT_VERSION = 1


class _TrustRecordFile(BaseModel):
    """On-disk shape of one entry - unknown fields ignored (pydantic
    default), same rule as ``identity.py``'s ``_IdentityFile``."""

    device_id: str
    public_key_fingerprint: str
    first_seen: datetime
    last_seen: datetime
    trusted: bool
    key_changed_warning: bool = False
    direction: Direction = "incoming"


class _TrustStoreFile(BaseModel):
    format_version: int
    devices: list[_TrustRecordFile] = []


@dataclass(frozen=True)
class TrustRecord:
    """One remembered device - a history entry, optionally promoted to trusted."""

    device_id: str
    public_key_fingerprint: str
    first_seen: datetime
    last_seen: datetime
    trusted: bool
    key_changed_warning: bool
    direction: Direction = "incoming"


def _quarantine(path: Path) -> None:
    if not path.exists():
        return
    path.replace(path.with_name(path.name + ".bak"))


def _load(path: Path) -> dict[tuple[str, Direction], TrustRecord]:
    if not path.exists():
        return {}
    try:
        data = _TrustStoreFile.model_validate_json(path.read_text(encoding="utf-8"))
        if not (_MIN_SUPPORTED_FORMAT_VERSION <= data.format_version <= _FORMAT_VERSION):
            raise ValueError(f"unsupported format_version {data.format_version}")
    except (OSError, ValueError, ValidationError) as exc:
        logger.warning("Stored trust history is unreadable/invalid (%s) - starting fresh.", exc)
        _quarantine(path)
        return {}
    return {
        (entry.device_id, entry.direction): TrustRecord(
            device_id=entry.device_id,
            public_key_fingerprint=entry.public_key_fingerprint,
            first_seen=entry.first_seen,
            last_seen=entry.last_seen,
            trusted=entry.trusted,
            key_changed_warning=entry.key_changed_warning,
            direction=entry.direction,
        )
        for entry in data.devices
    }


class TrustStore:
    """Loaded once (project plan, stage 8Б - see ``app/gui/__main__.py``)
    and shared by the host session and the "Подключения" screen, same
    lifetime as ``DeviceIdentity``.

    ``find``/``is_trusted``/``record_successful_session``/
    ``flag_key_changed``/``set_trusted`` all operate on the "incoming"
    direction only (the host's view of a connecting controller) - their
    signatures are unchanged from before stage 8Е.3 on purpose, so
    ``host_session.py`` needed no changes at all. ``record_outgoing_session``
    (the controller's own connection history) and ``forget`` are the two
    new, direction-aware entry points added in that stage.
    """

    def __init__(self, directory: Path | None = None) -> None:
        self._directory = directory if directory is not None else kddesk_data_dir()
        self._directory.mkdir(parents=True, exist_ok=True)
        self._path = self._directory / "trusted_devices.json"
        self._records = _load(self._path)

    def find(self, device_id: str) -> TrustRecord | None:
        return self._records.get((device_id, "incoming"))

    def all_records(self) -> list[TrustRecord]:
        """Most-recently-seen first, both directions mixed together - the
        "Подключения" screen filters by ``record.direction`` itself."""
        return sorted(self._records.values(), key=lambda r: r.last_seen, reverse=True)

    def is_trusted(self, device_id: str, public_key_fingerprint: str) -> bool:
        record = self.find(device_id)
        return (
            record is not None
            and record.trusted
            and record.public_key_fingerprint == public_key_fingerprint
        )

    def record_successful_session(
        self, device_id: str, public_key_fingerprint: str, *, source: Source
    ) -> None:
        """Upsert after any successful *incoming* session, password-verified
        or trust-verified alike (project plan, stage 8Б). A brand new entry
        starts untrusted - nobody is trusted automatically, only an
        explicit toggle on the "Подключения" screen does that (see
        :meth:`set_trusted`). An existing entry seen again under a
        *different* key is downgraded to untrusted with a warning flag
        instead of silently updating the fingerprint - the whole point of
        remembering a key is to notice when it changes.
        """
        now = datetime.now(UTC)
        key: tuple[str, Direction] = (device_id, "incoming")
        existing = self._records.get(key)
        if existing is None:
            self._records[key] = TrustRecord(
                device_id=device_id,
                public_key_fingerprint=public_key_fingerprint,
                first_seen=now,
                last_seen=now,
                trusted=False,
                key_changed_warning=False,
                direction="incoming",
            )
        elif existing.public_key_fingerprint == public_key_fingerprint:
            self._records[key] = TrustRecord(
                device_id=existing.device_id,
                public_key_fingerprint=existing.public_key_fingerprint,
                first_seen=existing.first_seen,
                last_seen=now,
                trusted=existing.trusted,
                key_changed_warning=existing.key_changed_warning,
                direction="incoming",
            )
        else:
            logger.warning(
                "Device %s reconnected with a different key - marking untrusted.", device_id
            )
            self._records[key] = TrustRecord(
                device_id=existing.device_id,
                public_key_fingerprint=public_key_fingerprint,
                first_seen=existing.first_seen,
                last_seen=now,
                trusted=False,
                key_changed_warning=True,
                direction="incoming",
            )
        logger.info(
            "TrustStore record_successful_session %s (incoming): %s [source=%s]",
            device_id,
            _changes(existing, self._records[key]),
            source,
        )
        self._save()

    def record_outgoing_session(self, device_id: str, *, source: Source) -> None:
        """Upsert after a connection *I* (the controller) successfully
        initiated (project plan, stage 8Е.3) - called right when the video
        track is handed over (see app/gui/main_window.py::_open_viewer).

        Unlike the incoming side, there's no persistent public key to
        compare against here: the trust challenge-response protocol is
        one-directional (only the controller proves its identity to the
        host - see ``HostSession._run_trust_check``), so a
        ``ControllerSession`` never learns the host's persistent key, only
        its ``device_id``. Trust/key-change tracking is therefore
        meaningless for this direction - ``trusted``/``key_changed_warning``
        stay permanently ``False`` and ``public_key_fingerprint`` stays
        empty, rather than recording something that can't be verified.
        """
        now = datetime.now(UTC)
        key: tuple[str, Direction] = (device_id, "outgoing")
        existing = self._records.get(key)
        first_seen = existing.first_seen if existing is not None else now
        self._records[key] = TrustRecord(
            device_id=device_id,
            public_key_fingerprint="",
            first_seen=first_seen,
            last_seen=now,
            trusted=False,
            key_changed_warning=False,
            direction="outgoing",
        )
        logger.info(
            "TrustStore record_outgoing_session %s (outgoing): %s [source=%s]",
            device_id,
            _changes(existing, self._records[key]),
            source,
        )
        self._save()

    def flag_key_changed(self, device_id: str, new_fingerprint: str, *, source: Source) -> None:
        """Called when a claimed-trusted device_id presents a *different*
        public key than what's on record (project plan, stage 8Б) -
        downgrades to untrusted with a warning. Deliberately separate from
        :meth:`record_successful_session`: this connection attempt is being
        *rejected*, not admitted, so ``last_seen`` isn't touched - nothing
        about it counts as a session actually happening."""
        key: tuple[str, Direction] = (device_id, "incoming")
        existing = self._records.get(key)
        if existing is None:
            logger.info(
                "TrustStore flag_key_changed %s (incoming): no record, ignoring [source=%s]",
                device_id,
                source,
            )
            return
        self._records[key] = TrustRecord(
            device_id=existing.device_id,
            public_key_fingerprint=new_fingerprint,
            first_seen=existing.first_seen,
            last_seen=existing.last_seen,
            trusted=False,
            key_changed_warning=True,
            direction="incoming",
        )
        logger.info(
            "TrustStore flag_key_changed %s (incoming): %s [source=%s]",
            device_id,
            _changes(existing, self._records[key]),
            source,
        )
        self._save()

    def set_trusted(self, device_id: str, trusted: bool, *, source: Source) -> None:
        """No-op (with a warning log) if ``device_id`` has no history yet -
        the "Подключения" screen only ever calls this on a row it's already
        displaying, which means a record necessarily exists; this is just
        defensive, not an expected path."""
        key: tuple[str, Direction] = (device_id, "incoming")
        existing = self._records.get(key)
        if existing is None:
            logger.warning(
                "set_trusted(%s) - no history for this device, ignoring. [source=%s]",
                device_id,
                source,
            )
            return
        self._records[key] = TrustRecord(
            device_id=existing.device_id,
            public_key_fingerprint=existing.public_key_fingerprint,
            first_seen=existing.first_seen,
            last_seen=existing.last_seen,
            trusted=trusted,
            # Toggling trust is the explicit human act that resolves a key
            # change (decision from stage 8Б's plan) - clear the warning
            # once the host has looked at it and made a fresh call either way.
            key_changed_warning=False,
            direction="incoming",
        )
        logger.info(
            "TrustStore set_trusted %s (incoming): %s [source=%s]",
            device_id,
            _changes(existing, self._records[key]),
            source,
        )
        self._save()

    def forget(self, device_id: str, direction: Direction, *, source: Source) -> None:
        """Removes exactly the ``(device_id, direction)`` entry (project
        plan, stage 8Е.3) - the other direction's record for the same
        device, if any, is untouched.

        For ``"incoming"``, this *is* trust revocation: :meth:`is_trusted`
        requires a matching record to exist at all, so once it's gone the
        device is indistinguishable from one that never connected - no
        separate flag to clear.
        """
        key = (device_id, direction)
        existing = self._records.get(key)
        if existing is None:
            logger.warning(
                "forget(%s, %s) - no such record, ignoring. [source=%s]",
                device_id,
                direction,
                source,
            )
            return
        # Logged before the delete, since afterwards there is nothing left to
        # describe - and for an "incoming" record this line *is* the record of
        # trust being revoked (see the docstring above).
        logger.info(
            "TrustStore forget %s (%s): removed (was trusted=%s, "
            "fingerprint=%s, key_changed_warning=%s) [source=%s]",
            device_id,
            direction,
            existing.trusted,
            short_fingerprint(existing.public_key_fingerprint),
            existing.key_changed_warning,
            source,
        )
        del self._records[key]
        self._save()

    def _save(self) -> None:
        file_model = _TrustStoreFile(
            format_version=_FORMAT_VERSION,
            devices=[
                _TrustRecordFile(
                    device_id=r.device_id,
                    public_key_fingerprint=r.public_key_fingerprint,
                    first_seen=r.first_seen,
                    last_seen=r.last_seen,
                    trusted=r.trusted,
                    key_changed_warning=r.key_changed_warning,
                    direction=r.direction,
                )
                for r in self._records.values()
            ],
        )
        self._path.write_text(file_model.model_dump_json(), encoding="utf-8")
