"""
app_state.py — Settings, Pairing Token, Session Persistence & Clipboard URL Helpers
=================================================================================
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import tempfile
from pathlib import Path
from urllib.parse import urlparse

from hydownload.storage.database import clean_group, persistent_source
from hydownload.storage.database import preferences as load_preferences
from hydownload.storage.database import write_preferences as save_preferences

logger = logging.getLogger(__name__)

APP_NAME = "HyDownload"
DISPLAY_TITLE = "HyDownload"
APP_VERSION = "4.0.0-alpha.3"

DEFAULT_DOWNLOAD_DIR = Path.home() / "Downloads" / "hydownload managers"
STATE_DIR = Path.home() / ".aria2"
SETTINGS_FILE = STATE_DIR / "hydownload_settings.json"
TOKEN_FILE = STATE_DIR / "hydownload_pairing_token"
SESSION_STATE_FILE = STATE_DIR / "hydownload_session_state.json"

CLIPBOARD_EXTENSIONS = (".torrent", ".rar", ".zip", ".7z", ".iso", ".dmg", ".part1.rar")


def protect_legacy_files(root=STATE_DIR):
    for name in ("hydownload.session", "hydownload_settings.json", "hydownload_session_state.json",
                 "hydownload_metrics.json", "hydownload_pairing_token", "hydownload.sqlite3"):
        path = root / name
        if not path.is_symlink() and path.is_file() and path.stat().st_nlink == 1:
            path.chmod(0o600)


def load_last_download_dir() -> Path:
    try:
        return Path(load_preferences().get("last_download_dir", DEFAULT_DOWNLOAD_DIR)).expanduser()
    except Exception:
        logger.warning("Could not read preferences")
        return DEFAULT_DOWNLOAD_DIR


def save_last_download_dir(path: str | Path) -> None:
    save_preferences({"last_download_dir": str(Path(path).expanduser().resolve())})


def rotate_pairing_token(token_file: Path = TOKEN_FILE) -> str:

    token_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    with tempfile.NamedTemporaryFile("w", dir=token_file.parent, delete=False) as temp:
        temp.write(token)
    os.replace(temp.name, token_file)
    return token


def get_or_create_pairing_token(token_file: Path = TOKEN_FILE) -> str:
    """Load or generate a persistent pairing key for session authentication."""
    try:
        if not token_file.is_symlink() and token_file.is_file():
            token_file.chmod(0o600)
            tok = token_file.read_text(encoding="utf-8").strip()
            if len(tok) >= 40:
                return tok
    except Exception as e:
        logger.debug("Could not read pairing token: %s", e)

    return rotate_pairing_token(token_file)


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
            "source_urls": {gid: persistent_source(u) for gid, u in source_urls.items()},
            "repack_groups": [clean_group(g) for g in repack_groups],
        }
        with tempfile.NamedTemporaryFile("w", encoding="utf8", dir=session_file.parent, delete=False) as f:
            json.dump(payload, f, indent=2)
        os.replace(f.name, session_file)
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
    try:
        parsed = urlparse(text)
    except ValueError:
        return False
    if parsed.scheme.lower() in ("http", "https"):
        path_lower = parsed.path.lower()
        return any(path_lower.endswith(ext) for ext in CLIPBOARD_EXTENSIONS)
    return False
