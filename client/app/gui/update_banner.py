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
from PySide6.QtWidgets import QHBoxLayout, QLabel, QProgressBar, QPushButton, QWidget
from update_manifest import DOWNLOAD_BASE_URL, UpdateManifest

_MAX_RELEASE_NOTES_CHARS = 220
_BYTES_PER_MB = 1024 * 1024


def truncate_release_notes(text: str, max_chars: int = _MAX_RELEASE_NOTES_CHARS) -> str:
    """Caps ``release_notes`` to roughly three banner lines, since the text
    comes straight from a (signature-verified, but otherwise untrusted in
    length) manifest field and the banner has no room for an essay."""
    text = text.strip()
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 1].rstrip() + "…"


def format_download_progress(received: int, total: int) -> str:
    """ "Загрузка 45,3 МБ из 121,1 МБ" - megabytes (one decimal place, comma
    as the decimal separator) rather than raw bytes, which mean nothing to
    someone watching a download bar (project plan, stage 8Е)."""

    def _megabytes(n: int) -> str:
        return f"{n / _BYTES_PER_MB:.1f}".replace(".", ",")

    return f"Загрузка {_megabytes(received)} МБ из {_megabytes(total)} МБ"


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

        # Project plan, stage 8Е: a still "загрузка" text for the whole
        # ~3 minutes a 121 MB download can take reads as "frozen" - shown
        # only during show_downloading/show_installing, indeterminate
        # (setRange(0, 0)) whenever the total size isn't known/positive.
        self._progress_bar = QProgressBar()
        self._progress_bar.setTextVisible(False)
        self._progress_bar.setFixedWidth(120)
        self._progress_bar.hide()

        self._update_button = QPushButton("Обновить")
        self._update_button.clicked.connect(self.update_clicked.emit)

        self._later_button = QPushButton("Позже")
        self._later_button.clicked.connect(self.later_clicked.emit)

        self._download_manually_button = QPushButton("Скачать вручную")
        self._download_manually_button.clicked.connect(self._open_download_page)

        layout = QHBoxLayout(self)
        layout.addWidget(self._message_label, stretch=1)
        layout.addWidget(self._progress_bar)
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
        self._progress_bar.hide()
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
        self._progress_bar.hide()
        self._update_button.hide()
        self._later_button.hide()
        self._download_manually_button.show()
        self.show()

    def show_error(self, message: str) -> None:
        """Download/verification/install failed - offers the manual
        download page as a fallback, not a retry (the user can just click
        "Обновить" again for that)."""
        self._message_label.setText(message)
        self._progress_bar.hide()
        self._update_button.hide()
        self._later_button.hide()
        self._download_manually_button.show()
        self.show()

    def show_info(self, message: str) -> None:
        """A short one-off notice with no action buttons - reuses this same
        banner (project plan, stage 8Е: the post-update-restart result)
        rather than a new widget."""
        self._message_label.setText(message)
        self._progress_bar.hide()
        self._update_button.hide()
        self._later_button.hide()
        self._download_manually_button.hide()
        self.show()

    def show_downloading(self, total_size: int) -> None:
        """Transient state while ``Updater.download`` is in flight -
        buttons disabled/hidden so a second click can't overlap.
        ``total_size`` is ``manifest.size`` - see :meth:`set_download_progress`
        for how it's kept updated as bytes arrive."""
        self._update_button.setEnabled(False)
        self._later_button.hide()
        self._download_manually_button.hide()
        self._progress_bar.show()
        self.set_download_progress(0, total_size)
        self.show()

    def set_download_progress(self, received: int, total: int) -> None:
        """Called (via a Qt signal - see ``MainWindow``) as
        ``app/updater.py``'s ``download_installer`` reports progress from
        its background thread."""
        if total > 0:
            self._message_label.setText(format_download_progress(received, total))
            self._progress_bar.setRange(0, 100)
            self._progress_bar.setValue(min(100, (received * 100) // total))
        else:
            # No usable size from the manifest - an indeterminate bar beats
            # one visibly stuck at 0%.
            self._message_label.setText("Загрузка обновления...")
            self._progress_bar.setRange(0, 0)

    def show_installing(self) -> None:
        """Download finished, ``Updater.spawn_watcher`` is running - how
        long the app-exit wait / UAC prompt / ``/SILENT`` install itself
        takes isn't knowable, hence indeterminate rather than a bar stuck
        at 100%."""
        self._message_label.setText("Установка…")
        self._progress_bar.setRange(0, 0)
        self._progress_bar.show()
        self._update_button.hide()
        self._later_button.hide()
        self._download_manually_button.hide()
        self.show()
