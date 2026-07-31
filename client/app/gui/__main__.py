"""KDDesk GUI entry point.

Usage:
    python -m app.gui [--minimized]
    python -m app.gui --enable-autostart | --disable-autostart

Shows a start screen to pick a mode ("share my screen" / "connect to
someone"); everything else is mouse-driven from there. See
app/gui/main_window.py for how the screens fit together.

``--enable-autostart``/``--disable-autostart`` (project plan, stage 8Г) are
not for end users - the installer/uninstaller (``installer.iss``) invoke
the built ``.exe`` with one of these to register/remove the
``HKCU\\...\\Run`` entry via ``runasoriginaluser`` (the installer itself
runs elevated, and this way the key ends up in the actual logged-in user's
hive, not the administrator's - see app/autostart.py). Either flag exits
immediately, before any window, tray icon, or mutex is created.
"""

import argparse
import dataclasses
import logging
import os
import sys

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from app.autostart import disable_autostart, enable_autostart, sync_autostart_command
from app.config import load_client_config
from app.gui.async_bridge import AsyncBridge
from app.gui.main_window import MainWindow
from app.gui.single_instance_ipc import ActivationServer, channel_name
from app.gui.tray import SystemTray
from app.identity import load_or_create_identity
from app.logging_config import configure_logging
from app.paths import update_download_dir
from app.session_password import generate_session_password
from app.trust import TrustStore
from app.update_keys import TRUSTED_RELEASE_PUBLIC_KEYS
from app.updater import Updater, check_update_pending_marker, consume_install_result
from app.version import __version__
from app.webrtc.host_session import HostSession

logger = logging.getLogger(__name__)


def main() -> None:
    parser = argparse.ArgumentParser(description="KDDesk GUI")
    parser.add_argument(
        "--minimized",
        action="store_true",
        help="Start minimized to the tray instead of showing the window "
        "(used by autostart - see app/autostart.py)",
    )
    parser.add_argument(
        "--after-update",
        action="store_true",
        help="This launch is the restart after a silent auto-update "
        "(passed by installer.iss's [Run] line, project plan stage 8Е) - "
        "shows the window instead of minimizing to tray, and reports the "
        "install result in the update banner",
    )
    autostart_group = parser.add_mutually_exclusive_group()
    autostart_group.add_argument(
        "--enable-autostart",
        action="store_true",
        help="Register the HKCU Run autostart entry and exit immediately "
        "(used by installer.iss, not for interactive use)",
    )
    autostart_group.add_argument(
        "--disable-autostart",
        action="store_true",
        help="Remove the HKCU Run autostart entry and exit immediately "
        "(used by installer.iss's uninstaller, not for interactive use)",
    )
    args = parser.parse_args()

    log_file = configure_logging()

    if args.enable_autostart:
        logger.info("--enable-autostart: registering autostart and exiting.")
        enable_autostart()
        return
    if args.disable_autostart:
        logger.info("--disable-autostart: removing autostart and exiting.")
        disable_autostart()
        return

    logger.info("KDDesk GUI starting (log file: %s)", log_file)

    # Project plan, stage 8Д.1: a leftover marker from an update attempted
    # just before this process started (see app/updater.py's watcher
    # script) - read, consumed, and the whole scratch directory cleaned up
    # here, before anything else touches it. Pure disk I/O, no Qt needed
    # yet, so this runs ahead of QApplication.
    install_result = consume_install_result(update_download_dir())
    # Project plan, stage 8Д.3: only consulted when install_result.txt
    # itself never appeared - if it did, it already says precisely what
    # happened (including a plain "cancelled" for a declined UAC prompt),
    # which is more useful than this marker's generic "didn't finish".
    pending_update_target = (
        check_update_pending_marker(__version__) if install_result is None else None
    )

    app = QApplication(sys.argv)
    # Project plan, stage 8В: closing the main window minimizes to tray
    # (see MainWindow.closeEvent) rather than quitting - Qt's default of
    # quitting once the last visible top-level window closes would defeat
    # that entirely.
    app.setQuitOnLastWindowClosed(False)

    # Project plan, stage 8Е: hand off to an already-running instance
    # instead of opening a second window - needs a QApplication instance to
    # exist first (QLocalSocket/QLocalServer), which is why this can't run
    # any earlier than the line above, but everything below this is the
    # "slow part" of startup (HostSession registration, MainWindow/its
    # screens) that this must run *before* - see single_instance_ipc.py's
    # own docstring for why the race matters.
    activation_server = ActivationServer(channel_name())
    if activation_server.try_activate_existing_instance():
        return
    activation_server.listen()

    # Project plan, stage 8Г: lets the installer (AppMutex=Global\KDDesk in
    # installer.iss) detect a running instance before an update. Imported
    # here, guarded, rather than at module level - app/single_instance.py's
    # module-level ctypes.WinDLL() calls would raise immediately on import
    # on a non-Windows OS (same convention as app/input/keyboard_hook.py's
    # usage in app/gui/viewer_window.py).
    if sys.platform == "win32":
        from app.single_instance import acquire_single_instance_mutex

        acquire_single_instance_mutex()

    # Project plan, stage 8Г: a stale HKCU\...\Run entry (reinstalled into a
    # different folder, or upgraded from a manual `uv run` launch) would
    # otherwise silently stop the app from starting with Windows. Only from
    # a frozen build - doing this from a source checkout would overwrite a
    # real install's entry with a dev-interpreter command.
    if getattr(sys, "frozen", False):
        sync_autostart_command()

    # Read before anything else that might need it (project plan, stage
    # 7Г) - an invalid KDDESK_SERVER is a developer mistake, and
    # load_client_config() already logged it by the time it raises
    # SystemExit, so there's nothing useful a GUI window could add.
    config = load_client_config()

    # Loaded once for the whole run (project plan, stage 8А) - the same
    # stable device ID/key on every screen, not a fresh random one each
    # time. KDDESK_DEVICE_ID overrides just the ID (never written to disk);
    # the keypair underneath is still the persisted one either way.
    identity = load_or_create_identity()
    if config.device_id is not None:
        identity = dataclasses.replace(identity, device_id=config.device_id)
    trust_store = TrustStore()

    # Qt's event loop doesn't check for POSIX signals on its own; without
    # this timer periodically handing control back to the interpreter,
    # Ctrl+C in the terminal would never be noticed while a window is open.
    signal_timer = QTimer()
    signal_timer.timeout.connect(lambda: None)
    signal_timer.start(200)

    # All WebRTC/signaling work runs on this background thread, not the Qt
    # thread (project plan, stage 7Ф) - see app/gui/async_bridge.py's
    # docstring for why (a frozen GUI thread used to be able to kill an
    # active session).
    bridge = AsyncBridge()

    # Project plan, stage 8Ж: generated exactly once here, for this
    # process's entire lifetime - HostSession itself is constructed exactly
    # once per run (below) and never recreated on SignalingClient's own
    # reconnects, so this call also only ever runs once. Never move this
    # into anything that could re-run periodically (e.g. a reconnect
    # handler) - a password already given out to someone would silently
    # stop working under them the moment it changed.
    session_password = generate_session_password()

    # Project plan, stage 8Б (merged with 8В): registers with the signaling
    # server immediately, before any window is even shown - trusted-device
    # listening doesn't wait for the user to open the host screen or click
    # "Начать" (see HostSession's class docstring for the full model).
    host_session = HostSession(
        config.signaling_server, identity, trust_store, session_password=session_password
    )
    bridge.submit(host_session.start())

    # Project plan, stage 8Д.1: only in a frozen build (real installs are
    # the only thing an auto-update can safely replace) or with the
    # KDDESK_UPDATE_CHECK=1 escape hatch for testing from source - same
    # frozen-vs-source split sync_autostart_command() uses above, and for
    # the same reason (a source checkout has no installer to run).
    updater: Updater | None = None
    if getattr(sys, "frozen", False) or os.environ.get("KDDESK_UPDATE_CHECK") == "1":
        updater = Updater(__version__, TRUSTED_RELEASE_PUBLIC_KEYS)
        bridge.submit(updater.run_forever())

    window = MainWindow(
        bridge,
        config,
        identity,
        host_session,
        trust_store,
        updater,
        install_result,
        pending_update_target,
        args.after_update,
    )

    def disconnect_active_session() -> None:
        # Project plan, stage 9Д: same mechanism as HostScreen._stop_session
        # (host_screen.py) - stop_session() is what actually ends the
        # session and sends SessionEndMessage(reason="stopped"), so calling
        # it here from the tray works regardless of whether the window (or
        # even HostScreen) currently exists. Clearing password too rather
        # than only calling stop_session() keeps this consistent with
        # HostScreen's own "Остановить" button for the stranger case.
        host_session.password = None
        bridge.submit(host_session.stop_session())

    tray = SystemTray(app, window, on_disconnect=disconnect_active_session)
    window.set_tray(tray)
    tray.show()

    activation_server.set_activation_handler(window.show_from_tray)

    def on_about_to_quit() -> None:
        # Blocks briefly (same pattern as app/controller.py's console entry
        # point) - bridge.stop() right after a fire-and-forget submit()
        # could stop the background loop before shutdown() finishes
        # unregistering from the signaling server.
        try:
            bridge.submit(host_session.shutdown()).result(timeout=5.0)
        except Exception:
            logger.exception("Error while shutting down the host session")
        bridge.stop()

    app.aboutToQuit.connect(on_about_to_quit)

    # --after-update (project plan, stage 8Е) always shows the window - the
    # person who clicked "Обновить" is waiting to see the result, not a
    # background restart like --minimized's autostart case.
    if not args.minimized or args.after_update:
        window.show()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
