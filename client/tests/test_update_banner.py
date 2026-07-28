"""Tests for the non-GUI part of app/gui/update_banner.py (project plan,
stage 8Д.1) - only truncate_release_notes, a plain function precisely so
it's testable without a QApplication (same convention as
test_connections_screen.py's _forget_connection)."""

from app.gui.update_banner import truncate_release_notes


def test_short_text_is_returned_unchanged() -> None:
    assert truncate_release_notes("Исправлен баг.") == "Исправлен баг."


def test_long_text_is_truncated_with_an_ellipsis() -> None:
    text = "x" * 300
    result = truncate_release_notes(text, max_chars=50)
    assert len(result) == 50
    assert result.endswith("…")


def test_surrounding_whitespace_is_stripped() -> None:
    assert truncate_release_notes("  Готово.  \n") == "Готово."
