"""Shared fixtures for integration tests that need a real signaling-server
process (project plan, stage 7.1 - extracted from test_reconnect_after_stop.py
so test_concurrent_connect_stop.py doesn't have to duplicate this).
"""

import socket
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.identity import DeviceIdentity

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SIGNALING_SERVER_DIR = _REPO_ROOT / "signaling-server"
# Launch the venv's own uvicorn.exe directly rather than "uv run uvicorn ..."
# - this repo has hit the problem before (see PROJECT_PLAN history) where
# killing the "uv run" wrapper process leaves its real python.exe child
# running; going straight for the venv executable sidesteps that entirely.
_UVICORN_EXE = _SIGNALING_SERVER_DIR / ".venv" / "Scripts" / "uvicorn.exe"

_SERVER_STARTUP_TIMEOUT = 30.0


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


def _wait_until_ready(port: int, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    last_error: OSError | None = None
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1.0):
                return
        except OSError as exc:
            last_error = exc
            time.sleep(0.5)
    raise RuntimeError(f"Signaling server didn't start in time: {last_error}")


@pytest.fixture
def signaling_server_url(tmp_path: Path) -> Iterator[str]:
    if not _UVICORN_EXE.exists():
        pytest.skip(f"signaling-server venv not synced ({_UVICORN_EXE} missing) - run uv sync")

    port = _free_port()
    # Capture the server's logs to a file instead of discarding them
    # (project plan, stage 8Б followup): when an integration test fails, what
    # the *server* saw ("Replacing existing connection ...", "Unregistered
    # device ...", "WebSocket keepalive check failed", tracebacks) is often
    # the missing half of the picture, and DEVNULL threw it away. Running at
    # --log-level=debug also surfaces the raw WebSocket close frames.
    # pytest hides a passing test's captured stdout, so the tail printed on
    # teardown below only actually shows up when the test fails - no noise on
    # green runs, full context on red ones.
    log_path = tmp_path / "signaling-server.log"
    log_file = log_path.open("w", encoding="utf-8")
    process = subprocess.Popen(
        [
            str(_UVICORN_EXE),
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "debug",
        ],
        cwd=_SIGNALING_SERVER_DIR,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    try:
        _wait_until_ready(port, _SERVER_STARTUP_TIMEOUT)
        yield f"ws://127.0.0.1:{port}"
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
        log_file.close()
        tail = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-50:]
        print(f"\n----- signaling server log ({log_path}) -----")
        print("\n".join(tail))
        print("----- end signaling server log -----")


def make_identity(device_id: str) -> DeviceIdentity:
    """Builds a throwaway ``DeviceIdentity`` for tests (project plan, stage
    8Б) - a fresh Ed25519 key each time, not loaded from
    ``load_or_create_identity()`` (which would touch the real per-user
    ``%LOCALAPPDATA%``). Device IDs here are readable test labels like
    "reconnect-test-host", not the real 9-digit format - fine, since
    ``DeviceIdentity`` itself doesn't validate the format (only the
    load-from-disk and env-var-override paths do, in
    ``app/identity.py``/``app/config.py``)."""
    return DeviceIdentity(device_id=device_id, private_key=Ed25519PrivateKey.generate())
