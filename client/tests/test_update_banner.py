"""Tests for the non-GUI part of app/gui/update_banner.py (project plan,
stage 8Д.1/8Е) - only truncate_release_notes and format_download_progress,
plain functions precisely so they're testable without a QApplication (same
convention as test_connections_screen.py's _forget_connection)."""

from app.gui.update_banner import format_download_progress, truncate_release_notes


def test_short_text_is_returned_unchanged() -> None:
    assert truncate_release_notes("Исправлен баг.") == "Исправлен баг."


def test_long_text_is_truncated_with_an_ellipsis() -> None:
    text = "x" * 300
    result = truncate_release_notes(text, max_chars=50)
    assert len(result) == 50
    assert result.endswith("…")


def test_surrounding_whitespace_is_stripped() -> None:
    assert truncate_release_notes("  Готово.  \n") == "Готово."


def test_format_download_progress_uses_megabytes_with_one_decimal() -> None:
    received = int(45.3 * 1024 * 1024)
    total = int(121.1 * 1024 * 1024)
    assert format_download_progress(received, total) == "Загрузка 45,3 МБ из 121,1 МБ"


def test_format_download_progress_at_zero_bytes() -> None:
    assert format_download_progress(0, 1024 * 1024) == "Загрузка 0,0 МБ из 1,0 МБ"
