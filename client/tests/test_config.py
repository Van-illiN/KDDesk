"""Tests for client/app/config.py (project plan, stages 7Г/8А)."""

import pytest

from app.config import DEFAULT_SIGNALING_SERVER, load_client_config


def test_default_when_no_env_vars_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KDDESK_SERVER", raising=False)
    monkeypatch.delenv("KDDESK_DEVICE_ID", raising=False)
    config = load_client_config()
    assert config.signaling_server == DEFAULT_SIGNALING_SERVER
    assert config.device_id is None


def test_server_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KDDESK_SERVER", "ws://127.0.0.1:8000")
    config = load_client_config()
    assert config.signaling_server == "ws://127.0.0.1:8000"


def test_wss_scheme_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KDDESK_SERVER", "wss://example.com")
    config = load_client_config()
    assert config.signaling_server == "wss://example.com"


def test_device_id_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KDDESK_DEVICE_ID", "482915637")
    config = load_client_config()
    assert config.device_id == "482915637"


def test_device_id_override_with_wrong_format_exits(monkeypatch: pytest.MonkeyPatch) -> None:
    # Project plan, stage 8А: device IDs are 9 digits now - the old 6-hex-char
    # format (and anything else that doesn't match) must be rejected loudly,
    # same as an invalid KDDESK_SERVER.
    monkeypatch.setenv("KDDESK_DEVICE_ID", "ABC123")
    with pytest.raises(SystemExit):
        load_client_config()


def test_empty_device_id_env_var_is_treated_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KDDESK_DEVICE_ID", "")
    config = load_client_config()
    assert config.device_id is None


def test_invalid_scheme_exits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KDDESK_SERVER", "http://example.com")
    with pytest.raises(SystemExit):
        load_client_config()
