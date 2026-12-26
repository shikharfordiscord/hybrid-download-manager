"""Versioned per-user state. Only the worker writes the transfer journal."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path.home() / ".aria2"
DB = ROOT / "hydownload.sqlite3"


def persistent_source(url: str, authenticated=False) -> str:
    """Drop the whole locator if it may grant access, including its path."""
    if authenticated or not url:
        return ""
    try:
        p = urlsplit(url)
        if p.scheme == "magnet":
            xt = parse_qs(p.query).get("xt", [""])[0]
            import re

            return (
                "magnet:?xt=" + xt
                if re.fullmatch(r"urn:btih:(?:[a-fA-F0-9]{40}|[A-Za-z2-7]{32})", xt, re.I)
                else ""
            )
        if p.scheme.lower() in ("http", "https"):
            if p.hostname and not (p.username or p.password or p.query or p.fragment or ";" in p.path):
                return url
        elif Path(url).is_absolute() and url.lower().endswith(".torrent"):
            return url
    except (ValueError, TypeError):
        pass
    return ""


def connect(path=DB):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError("Use a local database file")
    if not path.exists():
        path.touch(mode=0o600)
    path.chmod(0o600)
    db = sqlite3.connect(path, timeout=4)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA secure_delete=ON")
    try:
        version = db.execute("PRAGMA user_version").fetchone()[0]
    except sqlite3.Error:
        db.close()
        raise
    if version > 1:
        db.close()
        raise RuntimeError("This database needs a newer HyDownload version.")
    if version == 0:
        db.executescript("""
        BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS settings(name TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS downloads(
            uid TEXT PRIMARY KEY, gid TEXT UNIQUE NOT NULL, source TEXT NOT NULL,
            folder TEXT NOT NULL, snapshot TEXT NOT NULL, position INTEGER NOT NULL,
            validator TEXT NOT NULL DEFAULT '', request_id TEXT UNIQUE);
        CREATE TABLE IF NOT EXISTS archive_groups(id TEXT PRIMARY KEY, record TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS archive_parts(
            parent TEXT REFERENCES archive_groups(id) ON DELETE CASCADE,
            position INTEGER, record TEXT NOT NULL, PRIMARY KEY(parent,position));
        CREATE TABLE IF NOT EXISTS transfer_events(time TEXT DEFAULT CURRENT_TIMESTAMP, message TEXT);
        PRAGMA user_version=1;
        COMMIT;
        """)
    return db


def preferences(path=DB):
    with closing(connect(path)) as db:
        data = {}
        for row in db.execute("SELECT * FROM settings"):
            try:
                data[row["name"]] = json.loads(row["value"])
            except (ValueError, TypeError):
                continue
    if "last_download_dir" not in data:
        old = path.parent / "hydownload_settings.json"
        if old.is_file():
            try:
                folder = json.loads(old.read_text(encoding="utf8")).get("last_download_dir")
                if isinstance(folder, str) and folder:
                    data["last_download_dir"] = folder
            except (ValueError, OSError, AttributeError):
                pass
    return data


def write_preferences(data, path=DB):
    with closing(connect(path)) as db, db:
        db.executemany(
            "INSERT OR REPLACE INTO settings VALUES(?,?)", [(k, json.dumps(v)) for k, v in data.items()]
        )


def clean_group(group):
    g = dict(group)
    g["parts"] = [dict(p, url=persistent_source(p["url"])) for p in g["parts"]]
    if g["status"] == "ERROR":
        g["status_message"] = "Archive requires attention"
    return g


class Journal:
    """Snapshots contain only display information, never headers or raw errors."""

    def __init__(self, path=DB):
        self.db = connect(path)
        self.path = path
        self._groups = None

    def log(self, message):
        with self.db:
            self.db.execute("INSERT INTO transfer_events(message) VALUES(?)", (message,))
            self.db.execute(
                "DELETE FROM transfer_events WHERE rowid <= (SELECT MAX(rowid)-200 FROM transfer_events)"
            )

    def events(self):
        return [
            f"{r[0]} UTC  {r[1]}"
            for r in self.db.execute("SELECT time,message FROM transfer_events ORDER BY rowid DESC LIMIT 60")
        ]

    def records(self):
        return [
            dict(r, snapshot=json.loads(r["snapshot"]))
            for r in self.db.execute("SELECT * FROM downloads ORDER BY position")
        ]

    def put(self, record):
        row = dict(record, snapshot=json.dumps(record["snapshot"]))
        with self.db:
            self.db.execute(
                """INSERT INTO downloads(uid,gid,source,folder,snapshot,position,validator,request_id)
                VALUES(:uid,:gid,:source,:folder,:snapshot,:position,:validator,:request_id)
                ON CONFLICT(uid) DO UPDATE SET gid=excluded.gid, source=excluded.source,
                folder=excluded.folder, snapshot=excluded.snapshot, validator=excluded.validator""",
                row,
            )

    def remove(self, uid):
        with self.db:
            self.db.execute("DELETE FROM downloads WHERE uid=?", (uid,))

    def groups(self):
        groups = []
        for row in self.db.execute("SELECT * FROM archive_groups ORDER BY rowid"):
            g = json.loads(row["record"])
            g["parts"] = [
                json.loads(p[0])
                for p in self.db.execute(
                    "SELECT record FROM archive_parts WHERE parent=? ORDER BY position", (row["id"],)
                )
            ]
            groups.append(g)
        return groups

    def save_groups(self, groups):
        if groups == self._groups:
            return
        with self.db:
            self.db.execute("DELETE FROM archive_groups")
            for group in groups:
                g = clean_group(group)
                parts = g.pop("parts")
                self.db.execute("INSERT INTO archive_groups VALUES(?,?)", (g["group_id"], json.dumps(g)))
                self.db.executemany(
                    "INSERT INTO archive_parts VALUES(?,?,?)",
                    [(g["group_id"], i, json.dumps(p)) for i, p in enumerate(parts)],
                )
        self._groups = groups

    def import_previous(self, folder):
        # The original files remain available for rollback. Never copy session
        # headers, logs or arbitrary aria2 options into the new database.
        if self.db.execute("SELECT 1 FROM settings WHERE name='v3_imported'").fetchone():
            return
        import secrets
        from uuid import uuid4

        old = self.path.parent / "hydownload_session_state.json"
        session = self.path.parent / "hydownload.session"
        data = json.loads(old.read_text(encoding="utf8")) if old.is_file() else {}
        groups = data.get("repack_groups", [])
        if not isinstance(groups, list) or not isinstance(data.get("source_urls", {}), dict):
            raise ValueError("Malformed old queue")
        active = {}
        if session.is_file():
            options: dict[str, str] = {}
            for line in session.read_text(encoding="utf8", errors="replace").splitlines():
                if not line.strip() or line.startswith("#"):
                    continue
                if not line[0].isspace():
                    options = {}
                    active[line.split()[0]] = options
                else:
                    key, _, value = line.strip().partition("=")
                    options[key] = value
        # Write imports in one transaction. A failed migration can be retried.
        with self.db:
            for g in groups:
                g = clean_group(g)
                parts = g.pop("parts")
                self.db.execute(
                    "INSERT OR IGNORE INTO archive_groups VALUES(?,?)", (g["group_id"], json.dumps(g))
                )
                for i, p in enumerate(parts):
                    self.db.execute(
                        "INSERT OR IGNORE INTO archive_parts VALUES(?,?,?)", (g["group_id"], i, json.dumps(p))
                    )
            grouped = {p["url"] for g in groups for p in g["parts"]}
            sources = data.get("source_urls", {})
            ordered = list(
                dict.fromkeys([sources[k] for k in data.get("gids_order", []) if k in sources] + list(active))
            )
            for i, url in enumerate(ordered):
                if not isinstance(url, str) or url in grouped:
                    continue
                opts = active.get(url, {})
                source = persistent_source(
                    url, bool({"header", "referer", "http-user", "http-passwd"} & opts.keys())
                )
                directory = Path(opts.get("dir", str(folder)))
                if not directory.is_absolute():
                    directory = Path(folder)
                # Legacy JSON includes completed history. Do not requeue it on launch.
                status = (
                    ("paused" if opts.get("pause") == "true" else "waiting") if url in active else "paused"
                )
                name = Path(urlsplit(url).path).name if source else "Private download"
                snap = {
                    "status": status if source else "authentication required",
                    "name": name or "Restored download",
                }
                self.db.execute(
                    "INSERT INTO downloads VALUES(?,?,?,?,?,?,?,?)",
                    (
                        uuid4().hex,
                        secrets.token_hex(8),
                        source,
                        str(directory),
                        json.dumps(snap),
                        i,
                        "",
                        None,
                    ),
                )
            self.db.execute("INSERT INTO settings VALUES('v3_imported','true')")

    def close(self):
        self.db.close()
