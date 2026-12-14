"""
app_state.py — Settings, Pairing Token, Session Persistence & Clipboard URL Helpers
=================================================================================
"""

from __future__ import annotations

import json
import logging
import os
import secrets
from pathlib import Path
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

APP_NAME = "hydownload managers"
DISPLAY_TITLE = "HyDownload Manager"
APP_VERSION = "3.2.0"

DEFAULT_DOWNLOAD_DIR = Path.home() / "Downloads" / "hydownload managers"
STATE_DIR = Path.home() / ".aria2"
SETTINGS_FILE = STATE_DIR / "hydownload_settings.json"
TOKEN_FILE = STATE_DIR / "hydownload_pairing_token"
SESSION_STATE_FILE = STATE_DIR / "hydownload_session_state.json"

CLIPBOARD_EXTENSIONS = (".torrent", ".rar", ".zip", ".7z", ".iso", ".dmg", ".part1.rar")


def load_last_download_dir() -> Path:
    """Load the last user-chosen download directory, falling back to DEFAULT_DOWNLOAD_DIR."""
    try:
        if SETTINGS_FILE.is_file():
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            saved = data.get("last_download_dir")
            if saved:
                return Path(saved).expanduser()
    except Exception as e:
        logger.debug("Could not load settings: %s", e)
    return DEFAULT_DOWNLOAD_DIR


def save_last_download_dir(path: str | Path) -> None:
    """Persist the last user-chosen download directory."""
    try:
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        data = {}
        if SETTINGS_FILE.is_file():
            try:
                with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                data = {}
        data["last_download_dir"] = str(Path(path).expanduser().resolve())
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        logger.debug("Could not save settings: %s", e)


def get_or_create_pairing_token(token_file: Path = TOKEN_FILE) -> str:
    """Load or generate a persistent pairing token for /add authentication."""
    try:
        if token_file.is_file():
            tok = token_file.read_text(encoding="utf-8").strip()
            if len(tok) >= 16:
                return tok
    except Exception as e:
        logger.debug("Could not read pairing token: %s", e)

    tok = secrets.token_urlsafe(32)
    try:
        token_file.parent.mkdir(parents=True, exist_ok=True)
        token_file.write_text(tok, encoding="utf-8")
        if os.name != "nt":
            os.chmod(token_file, 0o600)
    except Exception as e:
        logger.warning("Could not persist pairing token: %s", e)
    return tok


def load_session_state(session_file: Path = SESSION_STATE_FILE) -> dict:
    """Load persisted gids_order, source_urls, and repack_groups."""
    try:
        if session_file.is_file():
            with open(session_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
    except Exception as e:
        logger.warning("Could not load session state: %s", e)
    return {"gids_order": [], "source_urls": {}, "repack_groups": []}


def save_session_state(
    gids_order: list[str],
    source_urls: dict[str, str],
    repack_groups: list[dict],
    session_file: Path = SESSION_STATE_FILE,
) -> None:
    """Persist queue order, source URLs, and repack groups across restarts."""
    try:
        session_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "gids_order": list(gids_order),
            "source_urls": dict(source_urls),
            "repack_groups": repack_groups,
        }
        with open(session_file, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
    except Exception as e:
        logger.warning("Could not save session state: %s", e)


def is_clipboard_download_url(text: str) -> bool:
    """
    Detect magnet links or downloadable archive/torrent URLs,
    checking the parsed URL path so query strings (?token=...) don't hide extensions.
    """
    text = (text or "").strip()
    if not text:
        return False
    if text.lower().startswith("magnet:?"):
        return True
    parsed = urlparse(text)
    if parsed.scheme.lower() in ("http", "https"):
        path_lower = parsed.path.lower()
        return any(path_lower.endswith(ext) for ext in CLIPBOARD_EXTENSIONS)
    return False
