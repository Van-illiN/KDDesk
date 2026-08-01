"""«Подключения»: two tile grids - devices connected to (project plan,
stage 8Е.3: "Исходящие") and devices that connected here ("Входящие",
project plan, stage 8Б's original history + trust toggle).

The same device can show up in *both* groups at once - deliberate, not a
bug: the two tiles carry different meaning (an outgoing tile has a
screenshot of that device's screen, an incoming tile has the trust toggle
for it), so merging them would make the trust checkbox ambiguous (trust
*of what*, when the same device is both something I connected to and
something that connected to me?). Deleting one direction's tile only
removes that direction's history entry - the other, if any, is untouched.

Trust is still granted *only* on an incoming tile's checkbox - nothing
elsewhere in the app ever sets a device trusted on its own (see
``TrustStore``'s docstring). A row flagged ``key_changed_warning`` is
marked with a "⚠" suffix on the device ID (see ``ConnectionTile``).
"""

from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QLabel, QPushButton, QScrollArea, QVBoxLayout, QWidget

from app.gui.connection_tile import ConnectionTile
from app.gui.delete_confirm_dialog import DeleteConnectionDialog
from app.gui.flow_layout import FlowLayout
from app.thumbnails import delete_thumbnail
from app.trust import TrustRecord, TrustStore


def _forget_connection(
    trust_store: TrustStore, record: TrustRecord, thumbnails_directory: Path | None = None
) -> None:
    """Removes a connection history entry entirely (project plan, 8Е.3):
    for an outgoing record this also deletes its thumbnail file - nothing
    else references it once the tile is gone, and it's someone else's
    screen, it shouldn't linger on disk. For an incoming record, deleting
    it also revokes trust as a side effect - ``TrustStore.is_trusted()``
    requires a matching record to exist at all, so there's nothing extra
    to clear. Plain module-level function (not a screen method) so it's
    testable without a ``QApplication``; ``thumbnails_directory`` exists
    only for that - real calls never pass it.
    """
    trust_store.forget(record.device_id, record.direction, source="ui:tile-delete")
    if record.direction == "outgoing":
        delete_thumbnail(record.device_id, thumbnails_directory)


class ConnectionsScreen(QWidget):
    back_requested = Signal()
    connect_requested = Signal(str)  # device_id - double-clicked tile

    def __init__(self, trust_store: TrustStore) -> None:
        super().__init__()
        self._trust_store = trust_store
        self._active_delete_dialog: DeleteConnectionDialog | None = None

        self._outgoing_flow = FlowLayout()
        outgoing_container = QWidget()
        outgoing_container.setLayout(self._outgoing_flow)

        self._incoming_flow = FlowLayout()
        incoming_container = QWidget()
        incoming_container.setLayout(self._incoming_flow)

        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.addWidget(QLabel("<h3>Исходящие</h3>"))
        content_layout.addWidget(outgoing_container)
        content_layout.addWidget(QLabel("<h3>Входящие</h3>"))
        content_layout.addWidget(incoming_container)
        content_layout.addStretch()

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(content)

        back_button = QPushButton("Назад")
        back_button.clicked.connect(self.back_requested.emit)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("<h2>Подключения</h2>"))
        layout.addWidget(scroll)
        layout.addWidget(back_button)

        self.reload()

    def reload(self) -> None:
        """Full rebuild (same principle as before this stage's rewrite):
        re-reads TrustStore and replaces every tile."""
        self._clear_flow(self._outgoing_flow)
        self._clear_flow(self._incoming_flow)

        records = self._trust_store.all_records()
        outgoing = [r for r in records if r.direction == "outgoing"]
        incoming = [r for r in records if r.direction == "incoming"]

        if outgoing:
            for record in outgoing:
                self._outgoing_flow.addWidget(self._build_tile(record))
        else:
            self._outgoing_flow.addWidget(QLabel("Нет исходящих подключений."))

        if incoming:
            for record in incoming:
                self._incoming_flow.addWidget(self._build_tile(record))
        else:
            self._incoming_flow.addWidget(QLabel("Нет входящих подключений."))

    def _clear_flow(self, flow: FlowLayout) -> None:
        while flow.count():
            item = flow.takeAt(0)
            if item is not None:
                widget = item.widget()
                if widget is not None:
                    widget.deleteLater()

    def _build_tile(self, record: TrustRecord) -> ConnectionTile:
        tile = ConnectionTile(record, self)
        tile.connect_requested.connect(self.connect_requested.emit)
        tile.trust_toggled.connect(self._on_trust_toggled)
        tile.delete_requested.connect(self._on_delete_requested)
        return tile

    def _on_trust_toggled(self, device_id: str, checked: bool) -> None:
        self._trust_store.set_trusted(device_id, checked, source="ui:trust-toggle")
        self.reload()  # refreshes the key_changed_warning mark, if any

    def _on_delete_requested(self, record: TrustRecord) -> None:
        revokes_trust = record.direction == "incoming" and record.trusted
        dialog = DeleteConnectionDialog(record.device_id, revokes_trust, self)
        self._active_delete_dialog = dialog

        def on_answered(confirmed: bool) -> None:
            if confirmed:
                _forget_connection(self._trust_store, record)
                self.reload()
            if self._active_delete_dialog is dialog:
                self._active_delete_dialog = None

        dialog.answered.connect(on_answered)
        dialog.open()
