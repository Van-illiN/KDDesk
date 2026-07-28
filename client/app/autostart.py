"""Windows autostart via the per-user Run registry key (project plan,
stage 8В, merged into 8Б).

``winreg`` is the Windows-only standard library module for this - no new
dependency, same platform-guard convention as
``client/app/input/keyboard_hook.py`` (only ever imported under
``sys.platform == "win32"``, e.g. from ``app/gui/start_screen.py``'s
autostart checkbox).

``HKEY_CURRENT_USER`` (not ``HKEY_LOCAL_MACHINE``) deliberately - writable
without administrator rights, and scoped to the current user, matching
where ``%LOCALAPPDATA%\\KDDesk\\`` (identity/trust data) already lives.
"""

import sys

if sys.platform == "win32":
    import winreg

_RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
_VALUE_NAME = "KDDesk"


def _command() -> str:
    """The command written to the registry - launches minimized (project
    plan, stage 8В: logging in shouldn't pop a visible window every time,
    it should just start listening for trusted devices in the tray)."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --minimized'
    return f'"{sys.executable}" -m app.gui --minimized'


def is_autostart_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY_PATH) as key:
            winreg.QueryValueEx(key, _VALUE_NAME)
    except FileNotFoundError:
        return False
    return True


def enable_autostart() -> None:
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _RUN_KEY_PATH) as key:
        winreg.SetValueEx(key, _VALUE_NAME, 0, winreg.REG_SZ, _command())


def disable_autostart() -> None:
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, _RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE
        ) as key:
            winreg.DeleteValue(key, _VALUE_NAME)
    except FileNotFoundError:
        pass


def sync_autostart_command() -> None:
    """Rewrites the registry value if autostart is enabled but the stored
    command no longer matches ``_command()`` (project plan, stage 8Г).

    ``HKCU\\...\\Run`` stores a full path - reinstalling into a different
    folder, or moving from a manual (``uv run``) launch to an installed
    build, leaves a stale command pointing at a location that no longer
    exists, and the app silently stops starting with Windows. Only ever
    called from a *frozen* build (see ``app/gui/__main__.py``) - calling it
    from a source checkout would overwrite a real install's entry with a
    dev-interpreter command.
    """
    if not is_autostart_enabled():
        return
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY_PATH) as key:
        current, _ = winreg.QueryValueEx(key, _VALUE_NAME)
    expected = _command()
    if current != expected:
        enable_autostart()
