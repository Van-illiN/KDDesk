import pytest

from app.turn_credentials import generate_turn_credentials


def test_username_format_is_expiry_colon_device_id() -> None:
    creds = generate_turn_credentials(
        "host-1", "secret", ttl_seconds=3600, urls=["turn:example"], now=1000.0
    )
    assert creds.username == "4600:host-1"


def test_same_inputs_produce_the_same_credential() -> None:
    first = generate_turn_credentials(
        "host-1", "secret", ttl_seconds=3600, urls=["turn:example"], now=1000.0
    )
    second = generate_turn_credentials(
        "host-1", "secret", ttl_seconds=3600, urls=["turn:example"], now=1000.0
    )
    assert first.credential == second.credential
    assert first.username == second.username


def test_different_secrets_produce_different_credentials() -> None:
    first = generate_turn_credentials(
        "host-1", "secret-a", ttl_seconds=3600, urls=["turn:example"], now=1000.0
    )
    second = generate_turn_credentials(
        "host-1", "secret-b", ttl_seconds=3600, urls=["turn:example"], now=1000.0
    )
    assert first.credential != second.credential


def test_empty_secret_is_rejected() -> None:
    with pytest.raises(ValueError, match="secret"):
        generate_turn_credentials("host-1", "", ttl_seconds=3600, urls=["turn:example"], now=1000.0)
