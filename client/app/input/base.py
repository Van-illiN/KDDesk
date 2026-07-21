"""Abstract input injector interface."""

from abc import ABC, abstractmethod


class InputInjector(ABC):
    """Common interface for input injection implementations.

    All coordinates are normalized 0.0-1.0 (independent of the host's actual
    screen resolution); denormalization to real pixel coordinates happens
    inside each implementation, symmetric to how ``ScreenCaptureBackend``
    keeps platform-specific details out of its callers.
    """

    @abstractmethod
    def move_mouse(self, x: float, y: float) -> None:
        raise NotImplementedError

    @abstractmethod
    def mouse_down(self, button: str) -> None:
        raise NotImplementedError

    @abstractmethod
    def mouse_up(self, button: str) -> None:
        raise NotImplementedError

    @abstractmethod
    def key_down(self, key: str) -> None:
        raise NotImplementedError

    @abstractmethod
    def key_up(self, key: str) -> None:
        raise NotImplementedError

    @abstractmethod
    def key_down_scan(self, scan_code: int, extended: bool, virtual_key: int | None) -> None:
        """Positional key press (project plan, stage 7К) - preferred over
        :meth:`key_down` whenever the controller can supply it (its low-level
        keyboard hook, see client/app/input/keyboard_hook.py). ``scan_code``
        is the host hardware keyboard position; which character that
        produces is entirely up to the host's own keyboard layout - the
        controller's layout never enters into it. ``virtual_key`` is a
        best-effort fallback for backends (e.g. non-Windows hosts) that
        can't inject by scan code directly."""
        raise NotImplementedError

    @abstractmethod
    def key_up_scan(self, scan_code: int, extended: bool, virtual_key: int | None) -> None:
        raise NotImplementedError

    @abstractmethod
    def scroll(self, dy: float) -> None:
        raise NotImplementedError
