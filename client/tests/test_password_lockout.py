from app.webrtc.password_lockout import PasswordLockout


def test_not_locked_out_by_default() -> None:
    lockout = PasswordLockout(lockout_seconds=60.0)
    assert lockout.is_locked_out("device-1", now=0.0) is False


def test_locked_out_immediately_after_recording() -> None:
    lockout = PasswordLockout(lockout_seconds=60.0)
    lockout.record_lockout("device-1", now=0.0)
    assert lockout.is_locked_out("device-1", now=0.0) is True
    assert lockout.is_locked_out("device-1", now=59.0) is True


def test_lockout_expires_after_the_configured_duration() -> None:
    lockout = PasswordLockout(lockout_seconds=60.0)
    lockout.record_lockout("device-1", now=0.0)
    assert lockout.is_locked_out("device-1", now=60.0) is False


def test_different_devices_are_independent() -> None:
    lockout = PasswordLockout(lockout_seconds=60.0)
    lockout.record_lockout("device-1", now=0.0)
    assert lockout.is_locked_out("device-2", now=0.0) is False
