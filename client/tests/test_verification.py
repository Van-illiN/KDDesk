from app.webrtc.verification import (
    build_auth_message,
    derive_session_key,
    extract_fingerprint,
    verify_auth_message,
)

_FP_HOST = "sha-256 AA:BB:CC:DD"
_FP_CONTROLLER = "sha-256 11:22:33:44"
_PASSWORD = "correct horse battery staple"
_KEY = derive_session_key(_PASSWORD, _FP_HOST, _FP_CONTROLLER)


def test_correct_password_and_fingerprints_verifies() -> None:
    message = build_auth_message("host", _KEY, _FP_HOST, _FP_CONTROLLER)
    assert verify_auth_message("host", message, _KEY, _FP_HOST, _FP_CONTROLLER)


def test_wrong_password_is_rejected() -> None:
    wrong_key = derive_session_key("wrong password", _FP_HOST, _FP_CONTROLLER)
    message = build_auth_message("host", _KEY, _FP_HOST, _FP_CONTROLLER)
    assert not verify_auth_message("host", message, wrong_key, _FP_HOST, _FP_CONTROLLER)


def test_substituted_fingerprint_is_rejected() -> None:
    # Simulates a MITM presenting a different certificate than the one the
    # verifying side actually negotiated: even with the right password, the
    # expected HMAC is computed (and, since stage 8Ж, keyed) over the
    # verifier's own view of the fingerprints, so a mismatch there must
    # fail too.
    message = build_auth_message("host", _KEY, _FP_HOST, _FP_CONTROLLER)
    other_fp = "sha-256 FF:FF:FF:FF"
    other_key = derive_session_key(_PASSWORD, other_fp, _FP_CONTROLLER)
    assert not verify_auth_message("host", message, other_key, other_fp, _FP_CONTROLLER)


def test_reflected_message_is_rejected() -> None:
    # The host's own outgoing message, played back to the host as if it
    # were the controller's reply - must fail because the role is part of
    # the signed data, not just the wire envelope.
    host_message = build_auth_message("host", _KEY, _FP_HOST, _FP_CONTROLLER)
    assert not verify_auth_message("controller", host_message, _KEY, _FP_HOST, _FP_CONTROLLER)


def test_extract_fingerprint_finds_the_first_occurrence() -> None:
    sdp = (
        "v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\n"
        "a=fingerprint:sha-256 AA:BB:CC\r\n"
        "m=video 9 UDP/TLS/RTP/SAVPF 96\r\n"
        "a=fingerprint:sha-256 AA:BB:CC\r\n"
    )
    assert extract_fingerprint(sdp) == "sha-256 AA:BB:CC"


def test_extract_fingerprint_returns_none_when_absent() -> None:
    assert extract_fingerprint("v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\n") is None


def test_derive_session_key_is_deterministic() -> None:
    assert derive_session_key(_PASSWORD, _FP_HOST, _FP_CONTROLLER) == derive_session_key(
        _PASSWORD, _FP_HOST, _FP_CONTROLLER
    )


def test_derive_session_key_differs_for_different_passwords() -> None:
    assert derive_session_key(_PASSWORD, _FP_HOST, _FP_CONTROLLER) != derive_session_key(
        "a different password", _FP_HOST, _FP_CONTROLLER
    )


def test_derive_session_key_differs_for_different_salt() -> None:
    assert derive_session_key(_PASSWORD, _FP_HOST, _FP_CONTROLLER) != derive_session_key(
        _PASSWORD, "sha-256 FF:FF:FF:FF", _FP_CONTROLLER
    )


def test_derive_session_key_salt_order_is_canonical() -> None:
    # Both sides must build the salt in the same (host, controller) order -
    # see derive_session_key's docstring for why this is load-bearing. This
    # test pins that order down: swapping the two fingerprints must produce
    # a different key, or a future accidental reordering on one side would
    # silently break every handshake without this test ever catching it.
    assert derive_session_key(_PASSWORD, _FP_HOST, _FP_CONTROLLER) != derive_session_key(
        _PASSWORD, _FP_CONTROLLER, _FP_HOST
    )
