"""Smoke-test the built .exe (project plan, stage 6Б).

Launches dist/KDDesk/KDDesk.exe, confirms the process is still
alive after a few seconds (i.e. it didn't crash on startup), confirms the
log file (see app/logging_config.py) picked up the expected startup line,
then terminates the process cleanly. Deliberately does NOT send any real
input or take screenshots (project rule) - this only proves the frozen
build starts up and logs correctly, not that the UI looks right or that
WebRTC actually works end to end (that's the manual checklist in README.md).

Usage (from client/, after ``uv run pyinstaller kddesk.spec``):
    uv run python check_build.py
"""

import os
import subprocess
import sys
import time
from pathlib import Path

_CLIENT_DIR = Path(__file__).resolve().parent
_EXE_PATH = _CLIENT_DIR / "dist" / "KDDesk" / "KDDesk.exe"
_ALIVE_CHECK_SECONDS = 5.0
_LOG_WAIT_TIMEOUT = 10.0
_STARTUP_MARKER = "KDDesk GUI starting"


def _log_path() -> Path:
    # Mirrors app/logging_config.py's log_directory() - duplicated rather
    # than imported because this script deliberately runs against the
    # frozen .exe, not the source tree (importing app.logging_config here
    # would only prove the *source* computes the same path, not that the
    # built exe actually does - a subtle but real difference for a build
    # smoke test).
    base = os.environ.get("LOCALAPPDATA")
    root = Path(base) if base else Path.home() / "AppData" / "Local"
    return root / "KDDesk" / "logs" / "kddesk.log"


def main() -> int:
    if not _EXE_PATH.exists():
        print(f"FAIL: built exe not found at {_EXE_PATH}")
        print("Run 'uv run pyinstaller kddesk.spec' (or build.ps1) first.")
        return 1

    log_path = _log_path()
    size_before = log_path.stat().st_size if log_path.exists() else 0

    print(f"Launching {_EXE_PATH} ...")
    process = subprocess.Popen([str(_EXE_PATH)])
    try:
        time.sleep(_ALIVE_CHECK_SECONDS)
        if process.poll() is not None:
            print(f"FAIL: process exited early with code {process.returncode}")
            return 1
        print(f"OK: process alive after {_ALIVE_CHECK_SECONDS:.0f}s")

        deadline = time.monotonic() + _LOG_WAIT_TIMEOUT
        new_lines: list[str] = []
        while time.monotonic() < deadline and not new_lines:
            if log_path.exists():
                with log_path.open(encoding="utf-8") as handle:
                    handle.seek(size_before)
                    new_lines = handle.readlines()
            if not new_lines:
                time.sleep(0.5)

        if not new_lines:
            print(f"FAIL: no new lines appeared in {log_path} within {_LOG_WAIT_TIMEOUT:.0f}s")
            return 1

        if not any(_STARTUP_MARKER in line for line in new_lines):
            print(f"FAIL: log file didn't contain the expected startup line: {new_lines}")
            return 1

        print(f"OK: {log_path} contains the expected startup line")
        return 0
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
        print("Process terminated.")


if __name__ == "__main__":
    sys.exit(main())
