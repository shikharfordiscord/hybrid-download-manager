"""
platform_service.py — Cross-Platform OS Integration & Power Management
=======================================================================
Replaces macos_service.py with a unified abstraction that works on both
macOS and Windows 10/11 without breaking any existing macOS behaviour.

Provides:
  1. Sleep prevention (caffeinate on macOS, SetThreadExecutionState on Windows)
  2. Desktop notifications (osascript on macOS, QSystemTrayIcon on Windows)
  3. File-manager reveal (Finder on macOS, Explorer on Windows)
  4. Resource-path resolution (app bundle on macOS, _MEIPASS/exe-dir on Windows)
  5. UI helpers: monospace font, Qt application style
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# ── Platform flags ───────────────────────────────────────────────────────
IS_WINDOWS: bool = sys.platform == "win32"
IS_MACOS:   bool = sys.platform == "darwin"


# ════════════════════════════════════════════════════════════════════════
#  Resource Path Resolution
# ════════════════════════════════════════════════════════════════════════

def get_resource_path(relative_path: str) -> Path:
    """
    Resolves bundled resource paths reliably across all execution contexts:

    macOS (frozen .app bundle):
        Contents/Resources/<relative>  or  Contents/Frameworks/<relative>
    Windows (PyInstaller frozen .exe):
        sys._MEIPASS/<relative>
    Development (source checkout):
        <script directory>/<relative>
    """
    # 1. PyInstaller frozen environment (_MEIPASS works on BOTH macOS and Windows)
    if hasattr(sys, "_MEIPASS"):
        meipass_p = Path(sys._MEIPASS) / relative_path
        if meipass_p.exists():
            return meipass_p

    if IS_MACOS:
        # 2. macOS .app bundle: executable lives in Contents/MacOS/
        exe_dir = Path(sys.executable).parent
        contents_dir = exe_dir.parent  # Contents/
        for sub in ("Resources", "Frameworks"):
            candidate = contents_dir / sub / relative_path
            if candidate.exists():
                return candidate
    else:
        # 2. Windows: look next to the .exe
        exe_dir = Path(sys.executable).parent
        candidate = exe_dir / relative_path
        if candidate.exists():
            return candidate

    # 3. Source / development fallback
    dev_p = Path(__file__).parent.resolve() / relative_path
    if dev_p.exists():
        return dev_p

    return Path.cwd() / relative_path


# ════════════════════════════════════════════════════════════════════════
#  Sleep Prevention
# ════════════════════════════════════════════════════════════════════════

class SleepPreventer:
    """
    Prevents the OS from entering sleep mode while downloads are active.

    macOS  — spawns `caffeinate -d -i -m -u` as a subprocess.
    Windows — calls SetThreadExecutionState via ctypes.
    """

    # Windows execution-state flags (from winbase.h) — system sleep only (display may sleep)
    _ES_CONTINUOUS       = 0x80000000
    _ES_SYSTEM_REQUIRED  = 0x00000001
    _AWAKE_FLAGS = _ES_CONTINUOUS | _ES_SYSTEM_REQUIRED

    def __init__(self) -> None:
        self._proc: Optional[subprocess.Popen] = None   # macOS only
        self._enabled: bool = True
        self._active: bool = False

    # ── Public properties ────────────────────────────────────────────────

    @property
    def enabled(self) -> bool:
        return self._enabled

    @enabled.setter
    def enabled(self, value: bool) -> None:
        self._enabled = value
        if not value:
            self.stop()

    @property
    def is_preventing_sleep(self) -> bool:
        if IS_MACOS:
            return self._proc is not None and self._proc.poll() is None
        return self._active

    # ── start / stop ────────────────────────────────────────────────────

    def start(self) -> None:
        """Begin preventing system sleep."""
        if not self._enabled or self.is_preventing_sleep:
            return
        try:
            if IS_MACOS:
                # -i: prevent system idle sleep
                # -m: prevent disk idle sleep
                # -s: prevent system sleep on AC power
                # -w <pid>: exit automatically if this process exits/crashes
                # (intentionally omit -d/-u so the display can still sleep normally)
                self._proc = subprocess.Popen(
                    ["caffeinate", "-i", "-m", "-s", "-w", str(os.getpid())],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                logger.info("caffeinate active (pid=%d, watching=%d) — system sleep prevented.",
                            self._proc.pid, os.getpid())
            elif IS_WINDOWS:
                import ctypes
                ctypes.windll.kernel32.SetThreadExecutionState(self._AWAKE_FLAGS)
                self._active = True
                logger.info("SetThreadExecutionState: sleep prevented on Windows.")
        except Exception as e:
            logger.warning("Could not start sleep prevention: %s", e)

    def stop(self) -> None:
        """Allow the system to sleep normally."""
        try:
            if IS_MACOS:
                if self._proc and self._proc.poll() is None:
                    self._proc.terminate()
                    try:
                        self._proc.wait(timeout=1.0)
                    except Exception:
                        self._proc.kill()
                    logger.info("caffeinate stopped — normal sleep restored.")
                self._proc = None
            elif IS_WINDOWS and self._active:
                import ctypes
                ctypes.windll.kernel32.SetThreadExecutionState(self._ES_CONTINUOUS)
                self._active = False
                logger.info("SetThreadExecutionState cleared — normal sleep restored.")
        except Exception as e:
            logger.warning("Could not stop sleep prevention: %s", e)

    def sync_with_download_count(self, active_downloads_count: int) -> None:
        """Dynamically start or stop based on queue activity."""
        if active_downloads_count > 0:
            self.start()
        else:
            self.stop()


# Keep the old class name as an alias so any existing references still work
CaffeinateManager = SleepPreventer


# ════════════════════════════════════════════════════════════════════════
#  Desktop Notifications
# ════════════════════════════════════════════════════════════════════════

def send_notification(
    title: str,
    message: str,
    subtitle: str = "",
    tray_icon=None,          # QSystemTrayIcon instance (required on Windows)
) -> None:
    """
    Send a native desktop notification.

    macOS  — AppleScript `display notification` with Glass sound.
    Windows — QSystemTrayIcon.showMessage() (no extra dependency).
    """
    try:
        if IS_MACOS:
            # Pass user-controlled strings strictly as argv arguments, never interpolated into source
            if subtitle:
                script = (
                    "on run argv\n"
                    'display notification (item 1 of argv) with title (item 2 of argv) '
                    'subtitle (item 3 of argv) sound name "Glass"\n'
                    "end run"
                )
                cmd = ["osascript", "-e", script, "--", str(message), str(title), str(subtitle)]
            else:
                script = (
                    "on run argv\n"
                    'display notification (item 1 of argv) with title (item 2 of argv) '
                    'sound name "Glass"\n'
                    "end run"
                )
                cmd = ["osascript", "-e", script, "--", str(message), str(title)]
            subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        elif IS_WINDOWS:
            if tray_icon is not None:
                from PyQt6.QtWidgets import QSystemTrayIcon
                tray_icon.showMessage(
                    title,
                    message,
                    QSystemTrayIcon.MessageIcon.Information,
                    5000,
                )
            else:
                logger.debug("No tray_icon supplied for Windows notification.")
        else:
            logger.debug("Notification: [%s] %s", title, message)
    except Exception as e:
        logger.debug("Failed to send notification: %s", e)


# Legacy alias used in main_ui.py (keeps call-sites unchanged)
def send_macos_notification(title: str, message: str, subtitle: str = "") -> None:
    """Backward-compatible wrapper — calls send_notification on macOS."""
    send_notification(title, message, subtitle, tray_icon=None)


# ════════════════════════════════════════════════════════════════════════
#  File-Manager Reveal
# ════════════════════════════════════════════════════════════════════════

def reveal_in_file_manager(path: str | Path) -> None:
    """
    Open the system file manager with the given file or folder selected.

    macOS   — `open -R <path>`      (Finder)
    Windows — `explorer /select,<path>`  (File Explorer)
    """
    try:
        p = Path(path).expanduser().resolve()
        if IS_MACOS:
            if p.exists():
                subprocess.Popen(["open", "-R", str(p)])
            else:
                subprocess.Popen(["open", str(p.parent)])
        elif IS_WINDOWS:
            if p.exists():
                subprocess.Popen(["explorer", f"/select,{p}"],
                                 creationflags=subprocess.CREATE_NO_WINDOW)
            else:
                subprocess.Popen(["explorer", str(p.parent)],
                                 creationflags=subprocess.CREATE_NO_WINDOW)
        else:
            # Linux / other POSIX
            subprocess.Popen(["xdg-open", str(p.parent)])
    except Exception as e:
        logger.error("Could not reveal %s in file manager: %s", path, e)


# Legacy alias so existing call-sites (reveal_in_finder) keep working
reveal_in_finder = reveal_in_file_manager


# ════════════════════════════════════════════════════════════════════════
#  UI Helpers
# ════════════════════════════════════════════════════════════════════════

def get_monospace_font() -> tuple[str, int]:
    """Return (font_family, point_size) for a good monospace font on this OS."""
    if IS_MACOS:
        return "Menlo", 11
    elif IS_WINDOWS:
        return "Consolas", 10
    else:
        return "Monospace", 10


def get_app_style() -> str:
    """Return the best Qt application style name for this OS."""
    if IS_MACOS:
        return "macOS"
    elif IS_WINDOWS:
        return "Fusion"
    return "Fusion"


def get_sleep_label() -> str:
    """Return the platform-appropriate sleep-prevention checkbox label."""
    if IS_MACOS:
        return "Prevent Mac sleep during active downloads (caffeinate)"
    return "Prevent sleep during active downloads"


def get_reveal_label() -> str:
    """Return the platform-appropriate 'reveal in file manager' action label."""
    if IS_MACOS:
        return "Reveal in Finder"
    return "Show in Explorer"


# ════════════════════════════════════════════════════════════════════════
#  Default Magnet / Torrent OS Handler Registration
# ════════════════════════════════════════════════════════════════════════

BUNDLE_ID = "com.hydownload.managers"
TORRENT_PROG_ID = "HyDownloadManager.Torrent"


def _windows_handler_command() -> str:
    """Build the quoted shell open command used for Windows URL/file handlers."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" "%1"'
    main_py = Path(__file__).parent.resolve() / "main_ui.py"
    return f'"{sys.executable}" "{main_py}" "%1"'


def _index_macos_app_bundle() -> Path:
    """Resolve and index the active .app bundle in macOS LaunchServices."""
    cand = Path(sys.executable).resolve().parent.parent.parent
    if cand.suffix == ".app" and cand.exists():
        app_bundle = cand
    else:
        app_bundle = Path("/Applications/HyDownload.app")

    lsregister = Path(
        "/System/Library/Frameworks/CoreServices.framework/Frameworks/"
        "LaunchServices.framework/Support/lsregister"
    )
    if app_bundle.exists() and lsregister.exists():
        subprocess.run(
            [str(lsregister), "-f", str(app_bundle)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    return app_bundle


def register_magnet_handler() -> tuple[bool, str]:
    """
    Register HyDownload Manager as the default OS handler for magnet: links.
    Returns (success, human_message).
    """
    try:
        if IS_MACOS:
            import ctypes

            _index_macos_app_bundle()

            cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
            cs = ctypes.CDLL("/System/Library/Frameworks/CoreServices.framework/CoreServices")

            cf.CFStringCreateWithCString.restype = ctypes.c_void_p
            cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
            cf.CFRelease.argtypes = [ctypes.c_void_p]

            cs.LSSetDefaultHandlerForURLScheme.restype = ctypes.c_int32
            cs.LSSetDefaultHandlerForURLScheme.argtypes = [ctypes.c_void_p, ctypes.c_void_p]

            kCFStringEncodingUTF8 = 0x08000100
            scheme_ref = cf.CFStringCreateWithCString(None, b"magnet", kCFStringEncodingUTF8)
            bundle_ref = cf.CFStringCreateWithCString(None, BUNDLE_ID.encode("utf-8"), kCFStringEncodingUTF8)
            try:
                status = cs.LSSetDefaultHandlerForURLScheme(scheme_ref, bundle_ref)
            finally:
                if scheme_ref:
                    cf.CFRelease(scheme_ref)
                if bundle_ref:
                    cf.CFRelease(bundle_ref)

            if status == 0:
                return True, "magnet: link handler registered on macOS."
            return False, f"magnet: handler failed (LaunchServices status {status}; ensure app is in /Applications)."

        elif IS_WINDOWS:
            import winreg

            cmd = _windows_handler_command()
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\magnet") as key:
                winreg.SetValueEx(key, "", 0, winreg.REG_SZ, "URL:Magnet Link")
                winreg.SetValueEx(key, "URL Protocol", 0, winreg.REG_SZ, "")
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\magnet\shell\open\command") as key:
                winreg.SetValueEx(key, "", 0, winreg.REG_SZ, cmd)

            return True, "magnet: URL scheme registered on Windows."

        return False, "magnet: registration is only supported on macOS and Windows."
    except Exception as e:
        logger.error("Failed to register magnet handler: %s", e)
        return False, f"magnet: handler registration failed ({e})."


def register_torrent_file_association() -> tuple[bool, str]:
    """
    Register HyDownload Manager as the handler for .torrent files.
    Returns (success, human_message).
    """
    try:
        if IS_MACOS:
            import ctypes

            _index_macos_app_bundle()

            ut = ctypes.CDLL("/System/Library/Frameworks/CoreServices.framework/CoreServices")
            cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")

            cf.CFStringCreateWithCString.restype = ctypes.c_void_p
            cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
            cf.CFRelease.argtypes = [ctypes.c_void_p]

            ut.UTTypeCreatePreferredIdentifierForTag.restype = ctypes.c_void_p
            ut.UTTypeCreatePreferredIdentifierForTag.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
            ut.LSSetDefaultRoleHandlerForContentType.restype = ctypes.c_int32
            ut.LSSetDefaultRoleHandlerForContentType.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p]

            kCFStringEncodingUTF8 = 0x08000100
            kLSRolesViewer = 0x00000002
            tag_class = cf.CFStringCreateWithCString(None, b"public.filename-extension", kCFStringEncodingUTF8)
            ext_ref = cf.CFStringCreateWithCString(None, b"torrent", kCFStringEncodingUTF8)
            bundle_ref = cf.CFStringCreateWithCString(None, BUNDLE_ID.encode("utf-8"), kCFStringEncodingUTF8)
            uti_ref = None
            try:
                uti_ref = ut.UTTypeCreatePreferredIdentifierForTag(tag_class, ext_ref, None)
                status = ut.LSSetDefaultRoleHandlerForContentType(uti_ref, kLSRolesViewer, bundle_ref)
            finally:
                for ref in (tag_class, ext_ref, bundle_ref, uti_ref):
                    if ref:
                        cf.CFRelease(ref)

            if status == 0:
                return True, ".torrent file association registered on macOS."
            return False, f".torrent association failed (LaunchServices status {status})."

        elif IS_WINDOWS:
            import winreg

            cmd = _windows_handler_command()
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\.torrent") as key:
                winreg.SetValueEx(key, "", 0, winreg.REG_SZ, TORRENT_PROG_ID)
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\{TORRENT_PROG_ID}") as key:
                winreg.SetValueEx(key, "", 0, winreg.REG_SZ, "BitTorrent File")
            with winreg.CreateKey(
                winreg.HKEY_CURRENT_USER, rf"Software\Classes\{TORRENT_PROG_ID}\shell\open\command"
            ) as key:
                winreg.SetValueEx(key, "", 0, winreg.REG_SZ, cmd)

            return True, ".torrent file association registered on Windows."

        return False, ".torrent registration is only supported on macOS and Windows."
    except Exception as e:
        logger.error("Failed to register .torrent association: %s", e)
        return False, f".torrent file association failed ({e})."


def register_default_handlers() -> tuple[bool, str]:
    """
    Register both magnet: URL and .torrent file associations independently
    and return combined status so partial failures are clearly reported.
    """
    mag_ok, mag_msg = register_magnet_handler()
    tor_ok, tor_msg = register_torrent_file_association()
    combined = f"• {mag_msg}\n• {tor_msg}"
    return (mag_ok and tor_ok), combined
