from app.webrtc.verification import build_auth_message, extract_fingerprint, verify_auth_message

_FP_HOST = "sha-256 AA:BB:CC:DD"
_FP_CONTROLLER = "sha-256 11:22:33:44"
_PASSWORD = "correct horse battery staple"


def test_correct_password_and_fingerprints_verifies() -> None:
    message = build_auth_message("host", _PASSWORD, _FP_HOST, _FP_CONTROLLER)
    assert verify_auth_message("host", message, _PASSWORD, _FP_HOST, _FP_CONTROLLER)


def test_wrong_password_is_rejected() -> None:
    message = build_auth_message("host", _PASSWORD, _FP_HOST, _FP_CONTROLLER)
    assert not verify_auth_message("host", message, "wrong password", _FP_HOST, _FP_CONTROLLER)


def test_substituted_fingerprint_is_rejected() -> None:
    # Simulates a MITM presenting a different certificate than the one the
    # verifying side actually negotiated: even with the right password, the
    # expected HMAC is computed over the verifier's own view of the
    # fingerprints, so a mismatch there must fail too.
    message = build_auth_message("host", _PASSWORD, _FP_HOST, _FP_CONTROLLER)
    other_fp = "sha-256 FF:FF:FF:FF"
    assert not verify_auth_message("host", message, _PASSWORD, other_fp, _FP_CONTROLLER)


def test_reflected_message_is_rejected() -> None:
    # The host's own outgoing message, played back to the host as if it
    # were the controller's reply - must fail because the role is part of
    # the signed data, not just the wire envelope.
    host_message = build_auth_message("host", _PASSWORD, _FP_HOST, _FP_CONTROLLER)
    assert not verify_auth_message("controller", host_message, _PASSWORD, _FP_HOST, _FP_CONTROLLER)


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
