"""Tests for the switchable DEBUG level (project plan, stage 9К).

The point of the marker file is that someone non-technical can turn DEBUG on
in Explorer, on a machine where KDDesk starts from ``HKCU\\...\\Run`` and
there is nowhere to put an environment variable. If that stops working nobody
notices until an incident needs re-snapping and the log comes back empty -
hence tests rather than trusting the two-line implementation.

``configure_logging()`` mutates the root logger, so every test here restores
its level and handlers afterwards.
"""

import logging
from collections.abc import Iterator
from logging.handlers import RotatingFileHandler
from pathlib import Path

import pytest

from app import logging_config


@pytest.fixture(autouse=True)
def _restore_root_logger() -> Iterator[None]:
    root = logging.getLogger()
    level = root.level
    handlers = list(root.handlers)
    try:
        yield
    finally:
        for handler in list(root.handlers):
            if handler not in handlers:
                handler.close()
                root.removeHandler(handler)
        root.setLevel(level)


@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Never touch the real %LOCALAPPDATA% - both the marker and the log file
    are resolved through kddesk_data_dir()."""
    monkeypatch.setattr(logging_config, "kddesk_data_dir", lambda: tmp_path)
    monkeypatch.delenv(logging_config._LOG_LEVEL_ENV_VAR, raising=False)


def _file_handler() -> RotatingFileHandler:
    handlers = [h for h in logging.getLogger().handlers if isinstance(h, RotatingFileHandler)]
    assert len(handlers) == 1, f"expected one rotating file handler, got {handlers}"
    return handlers[0]


def test_without_the_marker_logging_stays_at_info(tmp_path: Path) -> None:
    logging_config.configure_logging()

    assert logging.getLogger().level == logging.INFO
    assert _file_handler().maxBytes == logging_config._LOG_MAX_BYTES


def test_the_marker_file_turns_on_debug_and_raises_the_rotation_limit(tmp_path: Path) -> None:
    logging_config.debug_marker_path().touch()

    logging_config.configure_logging()

    assert logging.getLogger().level == logging.DEBUG
    # The bigger limit is not cosmetic: at DEBUG every auth/trust message is
    # logged, and at 1 MB the window an incident happened in would rotate
    # away before anyone looked at the file.
    assert _file_handler().maxBytes == logging_config._DEBUG_LOG_MAX_BYTES


def test_only_the_markers_existence_matters_not_its_contents(tmp_path: Path) -> None:
    """ "Make a new text file and name it this" has to be enough - the file
    will realistically be empty, or contain whatever Notepad put there."""
    logging_config.debug_marker_path().write_text("anything at all", encoding="utf-8")

    logging_config.configure_logging()

    assert logging.getLogger().level == logging.DEBUG


def test_the_environment_variable_works_without_a_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(logging_config._LOG_LEVEL_ENV_VAR, "DEBUG")

    logging_config.configure_logging()

    assert not logging_config.debug_marker_path().exists()
    assert logging.getLogger().level == logging.DEBUG
    assert _file_handler().maxBytes == logging_config._DEBUG_LOG_MAX_BYTES


def test_an_unrelated_environment_value_leaves_the_level_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(logging_config._LOG_LEVEL_ENV_VAR, "TRACE")

    logging_config.configure_logging()

    assert logging.getLogger().level == logging.INFO


def test_the_chosen_level_is_recorded_in_the_log_itself(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Without this line, a log containing no DEBUG entries is ambiguous
    between "DEBUG never turned on" and "the events didn't happen" - and that
    distinction is the whole reason the file was requested."""
    with caplog.at_level(logging.INFO, logger="app.logging_config"):
        logging_config.configure_logging()

    (line,) = [r.getMessage() for r in caplog.records if r.name == "app.logging_config"]
    assert "INFO" in line
    assert str(logging_config.debug_marker_path()) in line
    assert "absent" in line
