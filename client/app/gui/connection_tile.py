"""A single tile on the "Подключения" screen (project plan, stage 8Е.3):
a 16:9 snapshot of the remote screen (outgoing connections only - the host
never sees the connecting controller's screen) or a placeholder icon,
with the device ID and last-seen date painted directly onto it, plus a
trust checkbox (incoming only) and a delete button below.
"""

from collections.abc import Callable

from PySide6.QtCore import QRect, Qt, Signal
from PySide6.QtGui import QColor, QImage, QMouseEvent, QPainter, QPaintEvent, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QHBoxLayout,
    QPushButton,
    QStyle,
    QVBoxLayout,
    QWidget,
)

from app.thumbnails import load_thumbnail
from app.trust import TrustRecord

_TILE_WIDTH = 240
_TILE_HEIGHT = 135
_PLACEHOLDER_ICON_SIZE = 48
_BACKDROP_COLOR = QColor(0, 0, 0, 140)


def _format_timestamp(value: object) -> str:
    return str(value).split(".")[0]  # strips microseconds from the datetime repr


class _TilePreview(QWidget):
    """The 240x135 image area only - kept as a separate widget so its
    custom ``paintEvent`` doesn't interfere with the checkbox/button row
    below it (that row paints itself normally)."""

    double_clicked = Signal()

    def __init__(
        self,
        device_id_text: str,
        last_seen_text: str,
        pixmap: QPixmap | None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setFixedSize(_TILE_WIDTH, _TILE_HEIGHT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._device_id_text = device_id_text
        self._last_seen_text = last_seen_text
        self._pixmap = pixmap

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        if self._pixmap is not None and not self._pixmap.isNull():
            # KeepAspectRatioByExpanding + centered draw = fill-and-crop, so
            # a screenshot whose aspect isn't exactly 16:9 (nearly all
            # aren't) covers the tile instead of leaving letterbox bars.
            scaled = self._pixmap.scaled(
                self.size(),
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation,
            )
            x = (self.width() - scaled.width()) // 2
            y = (self.height() - scaled.height()) // 2
            painter.drawPixmap(x, y, scaled)
        else:
            painter.fillRect(self.rect(), Qt.GlobalColor.darkGray)
            style = self.style()
            if style is not None:
                icon = style.standardIcon(QStyle.StandardPixmap.SP_ComputerIcon)
                icon_pixmap = icon.pixmap(_PLACEHOLDER_ICON_SIZE, _PLACEHOLDER_ICON_SIZE)
                painter.drawPixmap(
                    (self.width() - _PLACEHOLDER_ICON_SIZE) // 2,
                    (self.height() - _PLACEHOLDER_ICON_SIZE) // 2,
                    icon_pixmap,
                )

        # Painted directly onto the tile (not child QLabels) - simpler than
        # positioning an overlay widget on top of another widget, and the
        # same technique ViewerWindow.paintEvent already uses for drawing
        # over an arbitrary image.
        self._draw_backdropped_text(painter, self._device_id_text, top=True)
        self._draw_backdropped_text(painter, self._last_seen_text, top=False)

    def _draw_backdropped_text(self, painter: QPainter, text: str, top: bool) -> None:
        metrics = painter.fontMetrics()
        text_width = metrics.horizontalAdvance(text)
        padding = 4
        if top:
            rect = QRect(
                (self.width() - text_width) // 2 - padding,
                2,
                text_width + 2 * padding,
                metrics.height() + 2,
            )
        else:
            rect = QRect(
                self.width() - text_width - 2 * padding - 4,
                self.height() - metrics.height() - 6,
                text_width + 2 * padding,
                metrics.height() + 2,
            )
        painter.fillRect(rect, _BACKDROP_COLOR)
        painter.setPen(Qt.GlobalColor.white)
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.double_clicked.emit()
        super().mouseDoubleClickEvent(event)


def _pixmap_from_thumbnail(device_id: str) -> QPixmap | None:
    frame = load_thumbnail(device_id)
    if frame is None:
        return None
    height, width, _ = frame.shape
    qimage = QImage(frame.tobytes(), width, height, width * 3, QImage.Format.Format_RGB888).copy()
    return QPixmap.fromImage(qimage)


class ConnectionTile(QWidget):
    """``delete_requested`` carries the whole ``TrustRecord`` - the screen
    needs both ``direction`` and ``trusted`` to word the delete
    confirmation and decide whether to also remove a thumbnail file."""

    connect_requested = Signal(str)  # device_id
    trust_toggled = Signal(str, bool)  # device_id, checked
    delete_requested = Signal(object)  # TrustRecord

    def __init__(self, record: TrustRecord, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._record = record

        pixmap = (
            _pixmap_from_thumbnail(record.device_id) if record.direction == "outgoing" else None
        )
        device_id_text = record.device_id
        if record.key_changed_warning:
            device_id_text += " ⚠"
        preview = _TilePreview(device_id_text, _format_timestamp(record.last_seen), pixmap, self)
        preview.double_clicked.connect(self._emit_connect_requested)

        controls = QHBoxLayout()
        if record.direction == "incoming":
            checkbox = QCheckBox("Доверять устройству")
            checkbox.setChecked(record.trusted)
            checkbox.toggled.connect(self._make_trust_handler())
            controls.addWidget(checkbox)
        controls.addStretch()
        delete_button = QPushButton("Удалить")
        delete_button.clicked.connect(self._emit_delete_requested)
        controls.addWidget(delete_button)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(preview)
        layout.addLayout(controls)

        self.setFixedWidth(_TILE_WIDTH)

    def _emit_connect_requested(self) -> None:
        self.connect_requested.emit(self._record.device_id)

    def _emit_delete_requested(self) -> None:
        self.delete_requested.emit(self._record)

    def _make_trust_handler(self) -> Callable[[bool], None]:
        device_id = self._record.device_id

        def handler(checked: bool) -> None:
            self.trust_toggled.emit(device_id, checked)

        return handler
