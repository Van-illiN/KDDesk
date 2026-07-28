"""Windows-only named mutex (project plan, stage 8Г) - only ever imported
under ``sys.platform == "win32"`` (same convention as
``app/input/keyboard_hook.py``/``app/autostart.py``), so the module-level
``ctypes.WinDLL`` calls below are never actually executed on another OS.

The sole purpose of this mutex on this stage is letting the installer
(``AppMutex=Global\\KDDesk`` in ``installer.iss``) detect a running instance
and ask it to close before an update - the primary mechanism for that is
Windows Restart Manager (``CloseApplications=yes``), this is just a
fallback signal for it.

# TODO(ux): does NOT implement "second launch focuses the first instance's
window and exits" - that's a separate feature (would need a way to signal
the running instance, e.g. a named pipe or window message), genuinely out
of scope here. A second launch today just runs as its own independent
process.
"""

import ctypes
import logging
import sys
from ctypes import wintypes

logger = logging.getLogger(__name__)

_MUTEX_NAME = r"Global\KDDesk"
# SDDL: Everyone (WD) gets generic-all (GA) access - the app usually runs
# as a normal user, but the installer/uninstaller run elevated, and without
# an explicit security descriptor an elevated process may not even have
# permission to *open* a mutex created by a normal-user session.
_SDDL_ALLOW_EVERYONE = "D:(A;;GA;;;WD)"
_SDDL_REVISION_1 = 1
_ERROR_ALREADY_EXISTS = 183


class _SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = (
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", wintypes.LPVOID),
        ("bInheritHandle", wintypes.BOOL),
    )


_advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
_advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
_advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = (
    wintypes.LPCWSTR,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.LPVOID),
    ctypes.POINTER(wintypes.ULONG),
)

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CreateMutexW.restype = wintypes.HANDLE
_kernel32.CreateMutexW.argtypes = (
    ctypes.POINTER(_SECURITY_ATTRIBUTES),
    wintypes.BOOL,
    wintypes.LPCWSTR,
)

# Held for the lifetime of the process (module-level, never released
# explicitly) - the OS closes it automatically on process exit.
_mutex_handle: int | None = None


def acquire_single_instance_mutex() -> None:
    """Best-effort - a failure here must never stop the app from starting
    (see module docstring: this is a fallback signal for the installer,
    not a requirement for normal operation)."""
    global _mutex_handle
    if sys.platform != "win32":
        return

    security_descriptor = wintypes.LPVOID()
    if not _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        _SDDL_ALLOW_EVERYONE, _SDDL_REVISION_1, ctypes.byref(security_descriptor), None
    ):
        logger.warning(
            "Could not build a security descriptor for the app mutex (error %d) - skipping it.",
            ctypes.get_last_error(),
        )
        return

    attributes = _SECURITY_ATTRIBUTES(
        nLength=ctypes.sizeof(_SECURITY_ATTRIBUTES),
        lpSecurityDescriptor=security_descriptor,
        bInheritHandle=False,
    )
    handle = _kernel32.CreateMutexW(ctypes.byref(attributes), False, _MUTEX_NAME)
    if not handle:
        # Global\ requires SeCreateGlobalPrivilege - Administrators and
        # INTERACTIVE (an ordinary user sitting at the console or over RDP)
        # have it by default, but domain policy can restrict it.
        logger.warning(
            "Could not create the app mutex %s (error %d) - continuing without it.",
            _MUTEX_NAME,
            ctypes.get_last_error(),
        )
        return

    if ctypes.get_last_error() == _ERROR_ALREADY_EXISTS:
        # Not an error - see this module's docstring for why a second
        # instance running isn't handled here. The handle is still kept:
        # the installer's AppMutex check only cares that the name exists.
        logger.info("App mutex %s already existed - another instance may be running.", _MUTEX_NAME)

    _mutex_handle = handle
