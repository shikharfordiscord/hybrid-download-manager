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

import hashlib
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import unquote, urlparse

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
    "mkv", "mp4", "avi", "mov", "webm",
    "mp3", "flac", "wav",
    "pdf", "epub",
    "jpg", "jpeg", "png",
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
    parsed = urlparse(url)
    path = parsed.path if parsed.scheme else url
    filename = Path(unquote(path)).name
    # Strip URL parameters if present in raw string
    filename = filename.split("?")[0].split("#")[0]
    return filename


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
            part_num = int(num_str) if num_str else 1
            ext = m.groupdict().get("ext") or Path(filename).suffix.lstrip(".")
            return base, part_num, ext

    path = Path(filename)
    return path.stem, 1, path.suffix.lstrip(".")


# ════════════════════════════════════════════════════════════════════════
#  Data Models
# ════════════════════════════════════════════════════════════════════════

class RepackStatus(Enum):
    QUEUED       = auto()
    DOWNLOADING  = auto()
    VERIFYING    = auto()
    EXTRACTING   = auto()
    COMPLETED    = auto()
    ERROR        = auto()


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
    sequential: bool = True       # Download 1 part at a time to avoid throttling
    current_part_index: int = 0
    total_bytes: int = 0
    completed_bytes: int = 0
    extraction_progress: float = 0.0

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
        self._lock = threading.Lock()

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
                continue

            base, part_num, ext = parse_multipart_name(filename)
            clean_base = re.sub(r"[._-]+", " ", base).strip().title()
            family = _archive_family(filename, ext)

            key = (clean_base, family)
            grouped.setdefault(key, []).append({
                "url": clean_line,
                "filename": filename,
                "part": part_num,
                "ext": ext,
            })
            families_by_base.setdefault(clean_base, set()).add(family)

        clusters: dict[str, list[dict]] = {}
        for (clean_base, family), items in grouped.items():
            items.sort(key=lambda item: item["part"])
            out_key = (
                f"{clean_base} ({family.upper()})"
                if len(families_by_base.get(clean_base, ())) > 1
                else clean_base
            )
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
        dest = Path(download_dir or self.default_dir / title).expanduser().resolve()
        dest.mkdir(parents=True, exist_ok=True)

        ext_dest = Path(extract_dir or dest / "_extracted").expanduser().resolve() if auto_extract else None

        group_id = hashlib.md5(
            f"{title}_{len(link_items)}_{dest}_{secrets.token_hex(4)}".encode()
        ).hexdigest()[:10]

        parts = [
            RepackPart(
                url=item["url"],
                filename=item["filename"],
                part_num=item["part"]
            )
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
            return list(self.groups.values())

    def to_serializable(self) -> list[dict]:
        """Serialize repack groups for session persistence across restarts."""
        with self._lock:
            out = []
            for grp in self.groups.values():
                out.append({
                    "group_id": grp.group_id,
                    "title": grp.title,
                    "download_dir": str(grp.download_dir),
                    "extract_dir": str(grp.extract_dir) if grp.extract_dir else None,
                    "status": grp.status.name,
                    "status_message": grp.status_message,
                    "auto_extract": grp.auto_extract,
                    "auto_verify": grp.auto_verify,
                    "sequential": grp.sequential,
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
                })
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
                    status = RepackStatus[status_name] if status_name in RepackStatus.__members__ else RepackStatus.QUEUED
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
            for f in (s.files or []):
                try:
                    stats_by_path[str(Path(f).resolve())] = s
                except Exception:
                    pass

        with self._lock:
            for group in self.groups.values():
                for part in group.parts:
                    if part.completed:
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
                    candidates = [p for p in (part.file_path, group.download_dir / part.filename) if p is not None]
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
                    if group.completed_parts == group.total_parts and group.total_parts > 0:
                        self._on_all_parts_downloaded(group)
                    elif group.sequential:
                        if not any((not p.completed and p.gid is not None) for p in group.parts):
                            self._queue_next_part(group)
                    else:
                        for part in group.parts:
                            if not part.completed and part.gid is None:
                                self._dispatch_part(group, part)

    # ── Queue Execution ────────────────────────────────────────────────

    def start_group(self, group_id: str) -> None:
        """Begin downloading the repack group."""
        with self._lock:
            group = self.groups.get(group_id)
            if not group or not group.parts:
                return

            group.status = RepackStatus.DOWNLOADING
            group.status_message = "Starting downloads..."

            if group.sequential:
                self._queue_next_part(group)
            else:
                for part in group.parts:
                    self._dispatch_part(group, part)

    def _queue_next_part(self, group: RepackGroup) -> None:
        """Queue the next uncompleted part in sequential mode (caller holds _lock)."""
        for part in group.parts:
            if not part.completed and part.gid is None:
                self._dispatch_part(group, part)
                group.status_message = f"Downloading Part {part.part_num} of {group.total_parts}"
                return

        self._on_all_parts_downloaded(group)

    def _dispatch_part(self, group: RepackGroup, part: RepackPart) -> None:
        """Submit a single part to aria2."""
        try:
            dl = self.ctrl.add(part.url, download_dir=group.download_dir)
            part.gid = dl.gid
            logger.info("Dispatched part %d for group '%s' (GID: %s)", part.part_num, group.title, dl.gid)
        except Exception as e:
            logger.error("Failed to queue part %d: %s", part.part_num, e)
            group.status = RepackStatus.ERROR
            group.status_message = f"Part {part.part_num} error: {e}"

    # ── Status Sync Callback (Called during UI poll loop) ───────────────

    def update_status(self) -> None:
        """Polls active groups and checks for part completions."""
        with self._lock:
            for group in list(self.groups.values()):
                if group.status != RepackStatus.DOWNLOADING:
                    continue

                all_done = True

                for part in group.parts:
                    if part.completed:
                        continue

                    if part.gid:
                        try:
                            stats = self.ctrl.get_stats(part.gid)
                            if stats.is_complete:
                                part.completed = True
                                # Use the actual path aria2 saved to (handles Content-Disposition / redirects)
                                part.file_path = (
                                    Path(stats.files[0]) if stats.files else (group.download_dir / part.filename)
                                )
                                logger.info("Part %d completed: %s", part.part_num, part.file_path.name)
                                if group.sequential:
                                    self._queue_next_part(group)
                                    all_done = False  # _queue_next_part already handles completion if no parts remain
                                    break
                            elif stats.is_error:
                                group.status = RepackStatus.ERROR
                                group.status_message = f"Part {part.part_num} failed: {stats.error_message}"
                                return
                            else:
                                all_done = False
                        except Exception as e:
                            if "not found" in str(e).lower():
                                part.gid = None
                            all_done = False
                    else:
                        all_done = False

                if all_done and group.completed_parts == group.total_parts:
                    self._on_all_parts_downloaded(group)

    # ── Post-Download Pipeline (Checksums & Extraction) ────────────────

    def _on_all_parts_downloaded(self, group: RepackGroup) -> None:
        """Fired when 100% of parts in a group are downloaded (caller holds _lock)."""
        # Guard against duplicate post-processing when polling ticks while worker starts
        if group.status != RepackStatus.DOWNLOADING:
            return
        group.status = RepackStatus.VERIFYING if group.auto_verify else RepackStatus.EXTRACTING
        group.status_message = "Preparing post-processing..."
        logger.info("Group '%s' finished all %d downloads", group.title, group.total_parts)

        thread = threading.Thread(target=self._post_process_worker, args=(group,), daemon=True)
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
            logger.info("Group '%s' finished: %s", group.title, group.status_message)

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
        checksum_files = list(group.download_dir.glob("*.sha256")) + list(group.download_dir.glob("*.md5"))
        if not checksum_files:
            logger.info("No checksum file found in %s; skipping verification.", group.download_dir)
            return False

        verified_any = False
        for cfile in checksum_files:
            is_sha = cfile.suffix.lower() == ".sha256"
            hasher_factory = hashlib.sha256 if is_sha else hashlib.md5
            logger.info("Verifying against %s ...", cfile.name)

            with open(cfile, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    parts = line.split()
                    if len(parts) >= 2:
                        expected_hash = parts[0].strip().lower()
                        target_fname = Path(parts[-1].strip().lstrip("*")).name
                        target_file = group.download_dir / target_fname

                        if target_file.is_file():
                            with self._lock:
                                group.status_message = f"Verifying {target_fname}..."
                            computed = self._compute_hash(target_file, hasher_factory)
                            if computed.lower() != expected_hash:
                                raise ValueError(
                                    f"Checksum mismatch for {target_fname}!\n"
                                    f"Expected: {expected_hash}\nGot: {computed}"
                                )
                            verified_any = True
                            logger.info("✓ %s verified successfully", target_fname)

        return verified_any

    @staticmethod
    def _compute_hash(path: Path, hasher_factory: Callable) -> str:
        """Compute file hash in 1MB chunks."""
        h = hasher_factory()
        with open(path, "rb") as f:
            while chunk := f.read(1024 * 1024):
                h.update(chunk)
        return h.hexdigest()

    def extract_group(self, group: RepackGroup) -> None:
        """Finds the primary archive part and extracts it using 7z / 7zz / unar."""
        if not self._seven_zip_bin:
            if sys.platform == "win32":
                hint = "choco install 7zip  (or install from https://www.7-zip.org/)"
            else:
                hint = "brew install sevenzip"
            raise RuntimeError(
                f"7z/7zz not found! Install with: {hint}"
            )

        # Find the starting file (part1, part01, or first .rar/.7z/.001)
        first_file = self._find_first_part(group)
        if not first_file:
            raise FileNotFoundError(f"Could not locate initial archive part in {group.download_dir}")

        out_dir = group.extract_dir or (group.download_dir / "_extracted")
        out_dir.mkdir(parents=True, exist_ok=True)

        logger.info("Extracting %s -> %s using %s", first_file.name, out_dir, self._seven_zip_bin)
        with self._lock:
            group.status_message = f"Extracting {first_file.name}..."

        # Run 7z extraction: x = extract with full paths, -y = assume yes on all queries, -o = out dir
        if "7z" in Path(self._seven_zip_bin).name:
            cmd = [self._seven_zip_bin, "x", "-y", f"-o{out_dir}", str(first_file)]
        else: # unar
            cmd = [self._seven_zip_bin, "-o", str(out_dir), "-f", str(first_file)]

        popen_kwargs: dict = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

        proc = subprocess.Popen(cmd, **popen_kwargs)
        stdout, stderr = proc.communicate()

        if proc.returncode != 0:
            raise RuntimeError(f"Extraction failed with exit code {proc.returncode}:\n{stderr or stdout}")

        logger.info("Extraction complete for %s", group.title)
        with self._lock:
            group.extraction_progress = 100.0

    @staticmethod
    def _find_first_part(group: RepackGroup) -> Optional[Path]:
        """Identifies the root volume of the multi-part archive (prefers .rar over .r00)."""
        files = [
            p.file_path if (p.file_path and p.file_path.is_file()) else (group.download_dir / p.filename)
            for p in group.parts
        ]
        files = [f for f in files if f.is_file()]
        if not files:
            files = list(group.download_dir.glob("*"))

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
