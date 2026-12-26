"""
repack_manager.py — Smart Multi-Part Archive Parser & Auto-Extractor
====================================================================
Specialized engine for handling multi-part split archive sets
(e.g., .part01.rar ... .part30.rar, .001 ... .030, .r00 ... .r30).

Features:
  1. Multi-part link clustering (groups split archives by base name)
  2. Batch grouping into a unified RepackGroup / ArchiveGroup
  3. Sequential or parallel queue scheduling
  4. Post-download SHA256 / MD5 checksum verification (matches .md5 / .sha256)
  5. Auto-extraction using 7zz / unar / zipfile when all parts finish
"""

from __future__ import annotations

import copy
import hashlib
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import unquote, urlparse

from hydownload.archives.volumes import marker
from hydownload.guard import filename as safe_filename

logger = logging.getLogger(__name__)


# ════════════════════════════════════════════════════════════════════════
#  Archive Pattern Matching & Normalization
# ════════════════════════════════════════════════════════════════════════

# Common multi-part archive regex patterns
RE_PART_PATTERNS = [
    # .part01.rar / .part1.rar / .part001.rar
    re.compile(r"^(?P<base>.+?)\.part(?P<num>\d+)\.(?P<ext>rar|zip|7z)$", re.IGNORECASE),
    # .rar, .r00, .r01, .r02 ...
    re.compile(r"^(?P<base>.+?)\.(?:r(?P<num>\d{2,3})|rar)$", re.IGNORECASE),
    # .7z.001, .zip.001, .001
    re.compile(r"^(?P<base>.+?)(?:\.(?:7z|zip|rar|tar))?\.(?P<num>\d{3,4})$", re.IGNORECASE),
    # _part01 / -part1
    re.compile(r"^(?P<base>.+?)[._-]part_?(?P<num>\d+)(?:\.(?P<ext>[a-zA-Z0-9]+))?$", re.IGNORECASE),
    # .z01, .z02 ...
    re.compile(r"^(?P<base>.+?)\.z(?P<num>\d{2,3})$", re.IGNORECASE),
]

NON_ARCHIVE_EXTS = {
    "mkv",
    "mp4",
    "avi",
    "mov",
    "webm",
    "mp3",
    "flac",
    "wav",
    "pdf",
    "epub",
    "jpg",
    "jpeg",
    "png",
}


def _archive_family(filename: str, ext: str) -> str:
    """Classify an archive filename into its container family so mixed types don't merge."""
    e = (ext or "").lower()
    if e == "rar" or re.search(r"\.r\d{2,3}$", filename, re.I):
        return "rar"
    if e == "zip" or re.search(r"\.z\d{2,3}$", filename, re.I):
        return "zip"
    if e == "7z" or re.search(r"\.7z\.\d{3,4}$", filename, re.I):
        return "7z"
    if re.search(r"\.\d{3,4}$", filename):
        return "split"
    return e or "other"


def extract_filename_from_url(url: str) -> str:
    """Extract and unquote filename from URL or file path."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return ""
    path = parsed.path if parsed.scheme else url
    filename = Path(unquote(path)).name
    # Strip URL parameters if present in raw string
    filename = filename.split("?")[0].split("#")[0]
    return safe_filename(filename) if filename else ""


def parse_multipart_name(filename: str) -> tuple[str, int, str]:
    """
    Parses a filename into (base_name, part_number, extension).
    If not recognized as multi-part (or matches a non-archive media/doc ext), returns (stem, 1, ext).
    """
    suffix = Path(filename).suffix.lstrip(".").lower()
    if suffix in NON_ARCHIVE_EXTS:
        return Path(filename).stem, 1, suffix

    for pat in RE_PART_PATTERNS:
        m = pat.match(filename)
        if m:
            base = m.group("base").rstrip("._-")
            num_str = m.groupdict().get("num")
            part_num = int(num_str) if num_str and len(num_str) <= 5 else (10000 if num_str else 1)
            ext = m.groupdict().get("ext") or Path(filename).suffix.lstrip(".")
            return base, part_num, ext

    path = Path(filename)
    return path.stem, 1, path.suffix.lstrip(".")


# ════════════════════════════════════════════════════════════════════════
#  Data Models
# ════════════════════════════════════════════════════════════════════════


class RepackStatus(Enum):
    QUEUED = auto()
    DOWNLOADING = auto()
    VERIFYING = auto()
    EXTRACTING = auto()
    COMPLETED = auto()
    ERROR = auto()


@dataclass
class RepackPart:
    url: str
    filename: str
    part_num: int
    gid: Optional[str] = None
    completed: bool = False
    file_path: Optional[Path] = None
    file_size: int = 0
    checksum: Optional[str] = None


@dataclass
class RepackGroup:
    group_id: str
    title: str
    parts: list[RepackPart] = field(default_factory=list)
    download_dir: Path = field(default_factory=lambda: Path.home() / "Downloads" / "hydownload managers")
    extract_dir: Optional[Path] = None
    status: RepackStatus = RepackStatus.QUEUED
    status_message: str = "Queued"
    auto_extract: bool = True
    auto_verify: bool = True
    sequential: bool = True  # Download 1 part at a time to avoid throttling
    current_part_index: int = 0
    total_bytes: int = 0
    completed_bytes: int = 0
    extraction_progress: float = 0.0
    verified_parts: int = 0
    paused: bool = False
    parallelism: int = 2

    @property
    def total_parts(self) -> int:
        return len(self.parts)

    @property
    def completed_parts(self) -> int:
        return sum(1 for p in self.parts if p.completed)

    @property
    def overall_progress(self) -> float:
        if self.total_parts == 0:
            return 0.0
        return (self.completed_parts / self.total_parts) * 100.0


# ════════════════════════════════════════════════════════════════════════
#  Repack Manager Engine
# ════════════════════════════════════════════════════════════════════════


class RepackManager:
    """Orchestrates multi-part link clustering, sequential queuing, and auto-extraction."""

    def __init__(self, download_controller, default_dir: Path | str = "~/Downloads/hydownload managers"):
        self.ctrl = download_controller
        self.default_dir = Path(default_dir).expanduser().resolve()
        self.groups: dict[str, RepackGroup] = {}
        self._seven_zip_bin = self._find_7z()
        self._lock = threading.RLock()
        self._cancel = {}
        self._workers = {}
        self._processing = threading.Semaphore(1)

    @staticmethod
    def _find_7z() -> Optional[str]:
        """Locate 7z / 7zz on the current platform, including inside app bundles."""
        import sys

        is_win = sys.platform == "win32"

        # 1. PyInstaller frozen environment (_MEIPASS — works on macOS and Windows)
        if hasattr(sys, "_MEIPASS"):
            for name in ("7z.exe" if is_win else "7zz", "7z"):
                b7z = Path(sys._MEIPASS) / "bin" / name
                if b7z.is_file():
                    return str(b7z)

        exe_dir = Path(sys.executable).parent

        if is_win:
            # 2. Windows: check next to the .exe (dev mode staging)
            for name in ("7z.exe", "7zz.exe"):
                dev_p = exe_dir / "bin" / name
                if dev_p.is_file():
                    return str(dev_p)

            # 3. Windows: common 7-Zip install locations
            win_candidates = [
                Path("C:/Program Files/7-Zip/7z.exe"),
                Path("C:/Program Files (x86)/7-Zip/7z.exe"),
                Path(os.environ.get("LOCALAPPDATA", "")) / "7-Zip" / "7z.exe",
                Path(os.environ.get("PROGRAMFILES", "")) / "7-Zip" / "7z.exe",
            ]
            for p in win_candidates:
                if p.is_file():
                    return str(p)

            # 4. Windows: PATH search
            for name in ("7z", "7zz"):
                found = shutil.which(name)
                if found:
                    return found
        else:
            # 2. macOS .app bundle paths
            contents_dir = exe_dir.parent
            for sub in ("Resources/bin/7zz", "Frameworks/bin/7zz", "MacOS/bin/7zz"):
                app_p = contents_dir / sub
                if app_p.is_file():
                    return str(app_p)

            # 3. macOS: PATH and standard Homebrew locations
            for candidate in ("7zz", "7z", "/opt/homebrew/bin/7zz", "/usr/local/bin/7zz", "unar"):
                p = shutil.which(candidate) or (candidate if os.path.isfile(candidate) else None)
                if p:
                    return str(p)

        return None

    # ── Multi-Part Parser & Clustering ─────────────────────────────────

    def parse_links_blob(self, raw_text: str) -> dict[str, list[dict]]:
        """
        Takes raw multi-line pasted text (containing 1 to 100+ URLs or file paths),
        extracts valid URLs/paths, and groups them automatically by base archive name
        and container family.

        Returns:
            dict mapping group_name -> list of {"url": url, "filename": name, "part": num, "ext": ext}
        """
        lines = [line.strip() for line in raw_text.strip().splitlines() if line.strip()]
        grouped: dict[tuple[str, str], list[dict]] = {}
        families_by_base: dict[str, set[str]] = {}

        for line in lines:
            clean_line = line.strip("<>\"' \t")
            if not clean_line:
                continue

            filename = extract_filename_from_url(clean_line)
            if not filename:
                filename = "download"

            base, part_num, ext = parse_multipart_name(filename)
            clean_base = re.sub(r"[._-]+", " ", base).strip().title()
            family = _archive_family(filename, ext)

            key = (clean_base, family)
            grouped.setdefault(key, []).append(
                {
                    "url": clean_line,
                    "filename": filename,
                    "part": part_num,
                    "ext": ext,
                }
            )
            families_by_base.setdefault(clean_base, set()).add(family)

        clusters: dict[str, list[dict]] = {}
        for (clean_base, family), items in grouped.items():
            items.sort(key=lambda item: item["part"])
            out_key = (
                f"{clean_base} ({family.upper()})"
                if len(families_by_base.get(clean_base, ())) > 1
                else clean_base
            )
            if not any(marker(i["filename"]) for i in items):
                for idx, item in enumerate(items):
                    key = out_key
                    while key in clusters:
                        idx += 1
                        key = f"{out_key} ({idx})"
                    clusters[key] = [item]
            else:
                clusters[out_key] = items

        return clusters

    def create_group(
        self,
        title: str,
        link_items: list[dict],
        download_dir: Optional[Path | str] = None,
        extract_dir: Optional[Path | str] = None,
        auto_extract: bool = True,
        auto_verify: bool = True,
        sequential: bool = True,
    ) -> RepackGroup:
        """Create and register a new RepackGroup."""
        from hydownload.archives.volumes import safe_destination
        dest = Path(download_dir).expanduser().resolve() if download_dir else safe_destination(self.default_dir, title)
        if any(safe_filename(item["filename"]) != item["filename"] for item in link_items):
            raise ValueError("Unsafe archive volume")
        dest.mkdir(parents=True, exist_ok=True)

        ext_dest = (
            (Path(extract_dir).expanduser().resolve() if extract_dir else dest / "_extracted")
            if auto_extract
            else None
        )

        group_id = hashlib.md5(
            f"{title}_{len(link_items)}_{dest}_{secrets.token_hex(4)}".encode()
        ).hexdigest()[:10]

        parts = [
            RepackPart(url=item["url"], filename=item["filename"], part_num=item["part"])
            for item in sorted(link_items, key=lambda x: x["part"])
        ]

        group = RepackGroup(
            group_id=group_id,
            title=title,
            parts=parts,
            download_dir=dest,
            extract_dir=ext_dest,
            status=RepackStatus.QUEUED,
            auto_extract=auto_extract,
            auto_verify=auto_verify,
            sequential=sequential,
        )

        with self._lock:
            self.groups[group_id] = group

        logger.info("Created RepackGroup '%s' with %d parts in %s", title, len(parts), dest)
        return group

    def get_groups_snapshot(self) -> list[RepackGroup]:
        """Thread-safe snapshot of all repack groups for UI rendering."""
        with self._lock:
            return copy.deepcopy(list(self.groups.values()))

    def to_serializable(self) -> list[dict]:
        """Serialize repack groups for session persistence across restarts."""
        with self._lock:
            out = []
            for grp in self.groups.values():
                out.append(
                    {
                        "group_id": grp.group_id,
                        "title": grp.title,
                        "download_dir": str(grp.download_dir),
                        "extract_dir": str(grp.extract_dir) if grp.extract_dir else None,
                        "status": grp.status.name,
                        "status_message": grp.status_message,
                        "auto_extract": grp.auto_extract,
                        "auto_verify": grp.auto_verify,
                        "sequential": grp.sequential,
                        "paused": grp.paused,
                        "verified_parts": grp.verified_parts,
                        "parts": [
                            {
                                "url": p.url,
                                "filename": p.filename,
                                "part_num": p.part_num,
                                "gid": p.gid,
                                "completed": p.completed,
                                "file_path": str(p.file_path) if p.file_path else None,
                            }
                            for p in grp.parts
                        ],
                    }
                )
            return out

    def load_serialized(self, items: list[dict]) -> None:
        """Restore repack groups from a saved session."""
        with self._lock:
            for item in items:
                try:
                    parts = [
                        RepackPart(
                            url=p["url"],
                            filename=p["filename"],
                            part_num=int(p["part_num"]),
                            gid=p.get("gid"),
                            completed=bool(p.get("completed", False)),
                            file_path=Path(p["file_path"]) if p.get("file_path") else None,
                        )
                        for p in item.get("parts", [])
                    ]
                    status_name = item.get("status", "QUEUED")
                    status = (
                        RepackStatus[status_name]
                        if status_name in RepackStatus.__members__
                        else RepackStatus.QUEUED
                    )
                    # If app closed mid-verify/extract, allow re-checking on next poll
                    if status in (RepackStatus.VERIFYING, RepackStatus.EXTRACTING):
                        status = RepackStatus.DOWNLOADING
                    grp = RepackGroup(
                        group_id=item["group_id"],
                        title=item["title"],
                        parts=parts,
                        download_dir=Path(item["download_dir"]),
                        extract_dir=Path(item["extract_dir"]) if item.get("extract_dir") else None,
                        status=status,
                        status_message=item.get("status_message", "Queued"),
                        auto_extract=bool(item.get("auto_extract", True)),
                        auto_verify=bool(item.get("auto_verify", True)),
                        sequential=bool(item.get("sequential", True)),
                        paused=bool(item.get("paused", False)),
                        verified_parts=int(item.get("verified_parts", 0)),
                    )
                    self.groups[grp.group_id] = grp
                except Exception as e:
                    logger.warning("Could not restore repack group: %s", e)

    def rebind_restored_downloads(self, all_stats: list) -> None:
        """
        Reconcile restored RepackPart entries against fresh aria2 GIDs after restart.
        Matches by GID first, then by resolved file path.
        """
        stats_by_gid = {s.gid: s for s in all_stats}
        stats_by_path: dict[str, object] = {}
        for s in all_stats:
            for f in s.files or []:
                try:
                    stats_by_path[str(Path(f).resolve())] = s
                except Exception:
                    pass

        with self._lock:
            for group in self.groups.values():
                for part in group.parts:
                    if part.completed:
                        actual = part.file_path or group.download_dir / part.filename
                        if group.status == RepackStatus.DOWNLOADING and not actual.is_file():
                            part.completed = False
                            part.gid = None
                        else:
                            continue

                    if part.gid and part.gid in stats_by_gid:
                        st = stats_by_gid[part.gid]
                        if st.is_complete:
                            part.completed = True
                            part.file_path = (
                                Path(st.files[0]) if st.files else (group.download_dir / part.filename)
                            )
                        continue

                    matched = None
                    matched_cand = None
                    candidates = [
                        p for p in (part.file_path, group.download_dir / part.filename) if p is not None
                    ]
                    for cand in candidates:
                        try:
                            resolved_key = str(cand.resolve())
                        except Exception:
                            continue
                        if resolved_key in stats_by_path:
                            matched = stats_by_path[resolved_key]
                            matched_cand = cand
                            break

                    if matched is not None:
                        part.gid = matched.gid
                        if matched.is_complete:
                            part.completed = True
                            part.file_path = Path(matched.files[0]) if matched.files else matched_cand
                    else:
                        part.gid = None

                if group.status == RepackStatus.DOWNLOADING:
                    self._fill(group)

    def start_group(self, group_id):
        with self._lock:
            group = self.groups[group_id]
            if group.status in {RepackStatus.EXTRACTING, RepackStatus.VERIFYING}:
                return
            group.paused = False
            group.status = RepackStatus.DOWNLOADING
            self._fill(group)

    def _fill(self, group):
        if group.paused:
            return
        pending = [p for p in group.parts if not p.completed]
        if not pending:
            if group.parts:
                self._on_all_parts_downloaded(group)
            return
        slots = (1 if group.sequential else group.parallelism) - sum(bool(p.gid) for p in pending)
        for part in pending:
            if slots <= 0:
                break
            if part.gid:
                continue
            if not part.url:
                group.status = RepackStatus.ERROR
                group.status_message = f"Part {part.part_num} needs a fresh link"
                return
            try:
                part.gid = self.ctrl.add(part.url, download_dir=group.download_dir).gid
                slots -= 1
                group.status_message = f"Downloading part {part.part_num} of {group.total_parts}"
            except Exception:
                group.status = RepackStatus.ERROR
                group.status_message = f"Could not queue part {part.part_num}"
                return

    def update_status(self, snapshots=None, parallelism=2):
        """Reuse the engine poll. The fallback is for direct controller clients."""
        with self._lock:
            for group in self.groups.values():
                if group.status != RepackStatus.DOWNLOADING or group.paused:
                    continue
                group.parallelism = max(1, min(4, parallelism))
                for part in group.parts:
                    if part.completed or not part.gid:
                        continue
                    st = snapshots.get(part.gid) if snapshots is not None else self.ctrl.get_stats(part.gid)
                    if st is None:
                        continue
                    if st.is_error or getattr(st, "status", "") == "removed":
                        group.status = RepackStatus.ERROR
                        group.status_message = f"Part {part.part_num} failed"
                        break
                    if st.is_complete:
                        part.completed = True
                        part.file_path = Path(st.files[0]) if st.files else group.download_dir / part.filename
                if group.status == RepackStatus.DOWNLOADING:
                    self._fill(group)

    def cancel_processing(self, gid):
        with self._lock:
            if gid in self._cancel:
                self._cancel[gid].set()

    def stop(self):
        with self._lock:
            for flag in self._cancel.values():
                flag.set()
            workers = list(self._workers.values())
        for worker in workers:
            worker.join(3)

    def force_extract(self, gid):
        with self._lock:
            g = self.groups[gid]
            if not g.total_parts or g.completed_parts != g.total_parts:
                raise ValueError("Wait for all parts to finish.")
            if gid in self._workers:
                return
            g.auto_extract = True
            g.status = RepackStatus.DOWNLOADING
            self._on_all_parts_downloaded(g)

    def _run_processing(self, group):
        try:
            with self._processing:
                if not self._cancel[group.group_id].is_set():
                    self._post_process_worker(group)
        finally:
            with self._lock:
                self._cancel.pop(group.group_id, None)
                self._workers.pop(group.group_id, None)

    def _on_all_parts_downloaded(self, group: RepackGroup) -> None:
        """Fired when 100% of parts in a group are downloaded (caller holds _lock)."""
        # Guard against duplicate post-processing when polling ticks while worker starts
        if group.status != RepackStatus.DOWNLOADING:
            return
        group.status = RepackStatus.VERIFYING if group.auto_verify else RepackStatus.EXTRACTING
        group.status_message = "Preparing post-processing..."
        logger.info("Group '%s' finished all %d downloads", group.title, group.total_parts)

        self._cancel[group.group_id] = threading.Event()
        thread = threading.Thread(target=self._run_processing, args=(group,), daemon=True)
        self._workers[group.group_id] = thread
        thread.start()

    def _post_process_worker(self, group: RepackGroup) -> None:
        """Background thread for checksum verification and auto-extraction."""
        try:
            verified = False
            if group.auto_verify:
                with self._lock:
                    group.status = RepackStatus.VERIFYING
                    group.status_message = "Verifying checksums..."
                verified = self._verify_group_checksums(group)

            extracted = False
            if group.auto_extract:
                with self._lock:
                    group.status = RepackStatus.EXTRACTING
                    group.status_message = "Extracting multi-part archive..."
                self.extract_group(group)
                extracted = True

            with self._lock:
                group.status = RepackStatus.COMPLETED
                if extracted:
                    group.status_message = (
                        "Extracted (checksum verified)" if verified else "Extracted (not verified)"
                    )
                else:
                    group.status_message = (
                        "Completed (checksum verified)" if verified else "Completed (not verified)"
                    )
                if not verified and group.auto_verify and group.verified_parts:
                    group.status_message = (
                        "Extracted" if extracted else "Completed"
                    ) + f" (partially verified {group.verified_parts}/{group.total_parts})"
        except InterruptedError:
            with self._lock:
                group.status = RepackStatus.DOWNLOADING
                group.status_message = "Processing interrupted"

        except Exception as e:
            logger.error("Post-processing failed for '%s': %s", group.title, e, exc_info=True)
            with self._lock:
                group.status = RepackStatus.ERROR
                group.status_message = f"Post-processing failed: {e}"

    def _verify_group_checksums(self, group: RepackGroup) -> bool:
        """
        Looks for .sha256 or .md5 files in download_dir and verifies parts.
        Returns True if at least one checksum file was found and verified, False otherwise.
        """
        targets = {}
        group.verified_parts = 0
        root = group.download_dir.resolve()
        for part in group.parts:
            target = part.file_path or root / part.filename
            if not target.is_file() or target.is_symlink() or target.resolve().parent != root:
                raise FileNotFoundError(f"Missing or unsafe part {part.filename}")
            targets[target.name] = target
        verified = set()
        for manifest in [*root.glob("*.sha256"), *root.glob("*.md5")]:
            if manifest.is_symlink() or not manifest.is_file():
                continue
            factory = hashlib.sha256 if manifest.suffix.lower() == ".sha256" else hashlib.md5
            with manifest.open(encoding="utf-8-sig", errors="replace") as stream:
                for line in stream:
                    cols = line.strip().split(maxsplit=1)
                    if len(cols) != 2 or line.lstrip().startswith("#"):
                        continue
                    name = cols[1].lstrip("*").removeprefix("./")
                    if name not in targets:
                        continue
                    with self._lock:
                        group.status_message = f"Verifying {name}…"
                    if (
                        self._compute_hash(targets[name], factory, self._cancel.get(group.group_id))
                        != cols[0].lower()
                    ):
                        raise ValueError(f"Checksum mismatch for {name}")
                    verified.add(name)
                    group.verified_parts = len(verified)
        return bool(verified) and len(verified) == len(group.parts)

    @staticmethod
    def _compute_hash(path: Path, hasher_factory: Callable, cancel=None) -> str:
        """Compute file hash in 1MB chunks."""
        h = hasher_factory()
        with open(path, "rb") as f:
            while chunk := f.read(1024 * 1024):
                if cancel and cancel.is_set():
                    raise InterruptedError
                h.update(chunk)
        return h.hexdigest()

    def extract_group(self, group: RepackGroup) -> None:
        """Finds the primary archive part and extracts it using 7z / 7zz / unar."""
        if not self._seven_zip_bin:
            if sys.platform == "win32":
                hint = "choco install 7zip  (or install from https://www.7-zip.org/)"
            else:
                hint = "brew install sevenzip"
            raise RuntimeError(f"7z/7zz not found! Install with: {hint}")

        # Find the starting file (part1, part01, or first .rar/.7z/.001)
        first_file = self._find_first_part(group)
        if not first_file:
            raise FileNotFoundError(f"Could not locate initial archive part in {group.download_dir}")

        out_dir = group.extract_dir or (group.download_dir / "_extracted")
        if out_dir.resolve().parent != group.download_dir.resolve():
            raise ValueError("Invalid extraction destination")
        if out_dir.exists() or out_dir.is_symlink():
            raise FileExistsError("Extraction destination exists. Move it before extracting again.")
        if "7z" not in Path(self._seven_zip_bin).name:
            raise RuntimeError("Install 7-Zip for safe extraction")
        for part in group.parts:
            path = part.file_path or group.download_dir / part.filename
            if (
                path.is_symlink()
                or not path.is_file()
                or path.resolve().parent != group.download_dir.resolve()
            ):
                raise FileNotFoundError("Missing or unsafe archive volume")
        cancel = self._cancel.get(group.group_id, threading.Event())
        out_dir.parent.mkdir(parents=True, exist_ok=True)
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

        def run(args):
            with tempfile.TemporaryFile() as output:
                with subprocess.Popen(
                    [self._seven_zip_bin, *args],
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    creationflags=flags,
                ) as proc:
                    while proc.poll() is None:
                        if cancel.wait(0.1):
                            proc.kill()
                            raise InterruptedError
                        if output.tell() > 32 * 1024 * 1024:
                            proc.kill()
                            raise RuntimeError("Archive listing too large")
                    if proc.returncode:
                        raise RuntimeError("7-Zip failed. Check the volumes and any password requirements.")
                output.seek(0)
                content = output.read(32 * 1024 * 1024 + 1)
                if len(content) > 32 * 1024 * 1024:
                    raise RuntimeError("Archive listing too large")
                return content.decode("utf8", "replace")

        listing = run(["l", "-slt", "-ba", "-sccUTF-8", "--", str(first_file)])
        total = 0
        for line in listing.splitlines():
            key, _, value = line.partition(" = ")
            if key == "Size" and value.isdigit():
                total += int(value)
            if key == "Path" and (
                any(safe_filename(part) != part for part in value.replace(chr(92), "/").rstrip("/").split("/"))
                or
                value.startswith(("/", chr(92)))
                or ":" in value
                or ".." in value.replace(chr(92), "/").split("/")
            ):
                raise ValueError("Unsafe archive member")
            if (key in ("Symbolic Link", "Hard Link") and value) or (
                key == "Attributes" and any(v.startswith("l") for v in value.split())
            ):
                raise ValueError("Archive links are unsupported")
        if total > shutil.disk_usage(out_dir.parent).free:
            raise OSError("Insufficient free space to extract archive")
        with tempfile.TemporaryDirectory(dir=out_dir.parent, prefix=".hy-") as stage:
            contents = Path(stage) / "files"
            group.status_message = f"Extracting {first_file.name}…"
            run(["x", "-aos", "-bso0", "-bsp0", f"-o{contents}", "--", str(first_file)])
            if cancel.is_set():
                raise InterruptedError
            if any(p.is_symlink() for p in contents.rglob("*")):
                raise ValueError("Archive links are unsupported")
            if out_dir.exists():
                raise FileExistsError("Destination exists")
            contents.rename(out_dir)
        group.extract_dir = out_dir
        group.extraction_progress = 100

    @staticmethod
    def _find_first_part(group: RepackGroup) -> Optional[Path]:
        """Identifies the root volume of the multi-part archive (prefers .rar over .r00)."""
        files = [
            p.file_path if (p.file_path and p.file_path.is_file()) else (group.download_dir / p.filename)
            for p in group.parts
        ]
        files = [f for f in files if f.is_file()]
        if not files:
            return None

        # 1. Explicit .part01.rar / .part1.rar / .001
        for f in files:
            name = f.name.lower()
            if re.search(r"\.part0*1\.(rar|7z|zip)$", name) or name.endswith(".001"):
                return f

        # 2. Old-style split RAR: .rar MUST come before .r00
        for f in files:
            if f.suffix.lower() in (".rar", ".7z", ".zip"):
                return f

        # 3. Fallback to .r00 if no .rar was present
        for f in files:
            if f.name.lower().endswith(".r00"):
                return f

        return files[0] if files else None
