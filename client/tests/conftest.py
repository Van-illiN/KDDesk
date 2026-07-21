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
def signaling_server_url() -> Iterator[str]:
    if not _UVICORN_EXE.exists():
        pytest.skip(f"signaling-server venv not synced ({_UVICORN_EXE} missing) - run uv sync")

    port = _free_port()
    process = subprocess.Popen(
        [str(_UVICORN_EXE), "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=_SIGNALING_SERVER_DIR,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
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
