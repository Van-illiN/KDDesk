"""Automatic input injector backend selection."""

import sys

from app.input.base import InputInjector


def create_input_injector() -> InputInjector:
    """Pick the best available injector for the current platform.

    Unlike ``create_capture_backend()``, this doesn't depend on whether an
    optional package is installed - ``ctypes.windll`` is always available on
    Windows, so the choice is purely platform-based.
    """
    if sys.platform == "win32":
        from app.input.windows_injector import WindowsInputInjector

        return WindowsInputInjector()

    from app.input.pynput_injector import PynputInputInjector

    return PynputInputInjector()
