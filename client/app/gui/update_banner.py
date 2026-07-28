"""Non-blocking "an update is available" banner (project plan, stage 8Д.1),
shown at the bottom of ``MainWindow`` (see its docstring for why it had to
stop being a bare ``QStackedWidget`` to make room for this) - visible
regardless of which screen is currently showing, including during an
active hosting session (project plan: the banner, and its ``release_notes``
text, is visible to the controller on that machine too).

Deliberately not modal and not a ``QDialog`` (unlike ``delete_confirm_dialog.py``)
- same reasoning as ``trusted_connection_banner.py``: this never blocks
anything, it just sits there until the user acts or the next check
overwrites/hides it.
"""

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget
from update_manifest import DOWNLOAD_BASE_URL, UpdateManifest

_MAX_RELEASE_NOTES_CHARS = 220


def truncate_release_notes(text: str, max_chars: int = _MAX_RELEASE_NOTES_CHARS) -> str:
    """Caps ``release_notes`` to roughly three banner lines, since the text
    comes straight from a (signature-verified, but otherwise untrusted in
    length) manifest field and the banner has no room for an essay."""
    text = text.strip()
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 1].rstrip() + "…"


class UpdateBanner(QWidget):
    """Hidden by default - call one of the ``show_*`` methods when the
    periodic check (``app/updater.py``) has something to say. Exactly one
    of the three states is visible at a time; a later call replaces
    whatever was showing before it.
    """

    update_clicked = Signal()
    later_clicked = Signal()
    download_manually_clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self._message_label = QLabel("")
        self._message_label.setTextFormat(Qt.TextFormat.PlainText)
        self._message_label.setWordWrap(True)

        self._update_button = QPushButton("Обновить")
        self._update_button.clicked.connect(self.update_clicked.emit)

        self._later_button = QPushButton("Позже")
        self._later_button.clicked.connect(self.later_clicked.emit)

        self._download_manually_button = QPushButton("Скачать вручную")
        self._download_manually_button.clicked.connect(self._open_download_page)

        layout = QHBoxLayout(self)
        layout.addWidget(self._message_label, stretch=1)
        layout.addWidget(self._update_button)
        layout.addWidget(self._later_button)
        layout.addWidget(self._download_manually_button)

        self.hide()

    def _open_download_page(self) -> None:
        QDesktopServices.openUrl(DOWNLOAD_BASE_URL)
        self.download_manually_clicked.emit()

    def show_update(self, manifest: UpdateManifest, allow_later: bool) -> None:
        """New version available (project plan: no "Later" button when the
        running version is below ``manifest.min_supported_version``)."""
        notes = truncate_release_notes(manifest.release_notes)
        self._message_label.setText(f"Доступна новая версия KDDesk {manifest.version}.\n{notes}")
        self._update_button.setEnabled(True)
        self._update_button.show()
        self._later_button.setVisible(allow_later)
        self._download_manually_button.hide()
        self.show()

    def show_unsupported_format(self) -> None:
        """This build is too old to understand the server's manifest at
        all - no "Update" button, just a pointer to the download page."""
        self._message_label.setText(
            "Эта версия KDDesk устарела и не понимает формат сведений об "
            "обновлении. Скачайте новую версию вручную."
        )
        self._update_button.hide()
        self._later_button.hide()
        self._download_manually_button.show()
        self.show()

    def show_error(self, message: str) -> None:
        """Download/verification/install failed - offers the manual
        download page as a fallback, not a retry (the user can just click
        "Обновить" again for that)."""
        self._message_label.setText(message)
        self._update_button.hide()
        self._later_button.hide()
        self._download_manually_button.show()
        self.show()

    def show_downloading(self) -> None:
        """Transient state while ``Updater.download``/``spawn_watcher`` are
        in flight - buttons disabled so a second click can't overlap."""
        self._message_label.setText("Загрузка обновления...")
        self._update_button.setEnabled(False)
        self._later_button.hide()
        self._download_manually_button.hide()
        self.show()
