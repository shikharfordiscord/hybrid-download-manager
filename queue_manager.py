"""
queue_manager.py — Queue State, Session Persistence, Filtering & Tree Sync
========================================================================
Projects immutable worker snapshots into the transfer tree and inspector.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

from PyQt6.QtWidgets import QTreeWidget, QTreeWidgetItem

from download_controller import DownloadController, DownloadStats
from repack_manager import RepackGroup, RepackManager, RepackStatus
from ui_components import (
    ROLE_ETA_BADGE,
    ROLE_ID,
    ROLE_IS_COMPLETE,
    ROLE_KIND,
    ROLE_PROGRESS,
    ROLE_PROTOCOL,
    ROLE_STATUS_RAW,
)

logger = logging.getLogger(__name__)

COL_NAME = 0
COL_SIZE = 1
COL_SPEED = 2
COL_ETA = 3
COL_PROGRESS = 4


@dataclass(frozen=True)
class PollRefreshSummary:
    """Computed UI update bundle produced by QueueCoordinator.refresh_from_poll."""

    category_counts: dict[str, int]
    dl_bps: float
    ul_bps: float
    dl_speed_str: str
    ul_speed_str: str
    active_tasks: int
    newly_completed: list[DownloadStats]


def partition_pasted_links(
    raw_text: str,
    repack_mgr: RepackManager,
) -> tuple[dict[str, list[dict]], list[str]]:
    """
    Split pasted lines into:
      1. archive_clusters: dict of base_name -> items (ONLY clusters with >= 2 parts)
      2. single_urls: list of standalone URLs/lines that are NOT part of a >=2-part archive
    Prevents mixed pastes from sending unrelated single links into archive handling
    and preserves magnet: URIs (which have no URL path filename).
    """
    single_urls: list[str] = []
    other_lines: list[str] = []

    for raw_line in raw_text.splitlines():
        clean = raw_line.strip("<>\"' \t")
        if not clean:
            continue
        if clean.lower().startswith("magnet:"):
            single_urls.append(clean)
        else:
            other_lines.append(clean)

    clusters = repack_mgr.parse_links_blob("\n".join(other_lines))
    archive_clusters: dict[str, list[dict]] = {}

    for base, items in clusters.items():
        if len(items) >= 2:
            archive_clusters[base] = items
        else:
            for item in items:
                single_urls.append(item["url"])

    return archive_clusters, single_urls


def matches_category_filter(cat: str, kind: str, obj) -> bool:
    """Return True if a download or repack group belongs in the active sidebar category."""
    if cat == "all":
        return True
    if kind == "download":
        s: DownloadStats = obj
        if cat == "downloading":
            return s.status in ("active", "fetching metadata", "seeding")
        if cat == "queued":
            return s.status in ("waiting", "queued", "retrying")
        if cat == "paused":
            return s.status == "paused"
        if cat == "failed":
            return s.is_error or s.status == "authentication required"
        if cat == "files":
            return not matches_category_filter("torrents", kind, s)
        if cat == "torrents":
            return getattr(s, "is_torrent", False) or s.is_metadata or s.num_peers > 0
        if cat == "archives":
            return False
        if cat == "completed":
            return s.is_complete
    else:
        g: RepackGroup = obj
        if cat == "files":
            return False
        if cat == "paused":
            return g.paused
        if cat == "queued":
            return g.status == RepackStatus.QUEUED
        if cat == "failed":
            return g.status == RepackStatus.ERROR
        if cat == "downloading":
            return not g.paused and g.status in (
                RepackStatus.DOWNLOADING,
                RepackStatus.VERIFYING,
                RepackStatus.EXTRACTING,
            )
        if cat == "torrents":
            return False
        if cat == "archives":
            return True
        if cat == "completed":
            return g.status == RepackStatus.COMPLETED
    return True


def sync_transfer_tree(
    tree: QTreeWidget,
    gids_order: list[str],
    latest_stats: dict[str, DownloadStats],
    groups: list[RepackGroup],
    active_category: str,
    selected_items: list[tuple[str, str]],
    search: str = "",
) -> None:
    """Incrementally sync QTreeWidget items without losing selection or expansion state."""
    desired: list[tuple[str, str, object]] = []
    for gid in gids_order:
        s = latest_stats.get(gid)
        if (
            s
            and search.casefold() in s.name.casefold()
            and matches_category_filter(active_category, "download", s)
        ):
            desired.append(("download", gid, s))
    for grp in groups:
        if (
            search.casefold() in grp.title.casefold()
            or any(search.casefold() in p.filename.casefold() for p in grp.parts)
        ) and matches_category_filter(active_category, "repack_group", grp):
            desired.append(("repack_group", grp.group_id, grp))

    existing_keys = [
        (tree.topLevelItem(i).data(0, ROLE_KIND), tree.topLevelItem(i).data(0, ROLE_ID))
        for i in range(tree.topLevelItemCount())
    ]
    target_keys = [(k, i) for k, i, _ in desired]

    if existing_keys != target_keys:
        expanded_groups = {
            tree.topLevelItem(i).data(0, ROLE_ID)
            for i in range(tree.topLevelItemCount())
            if tree.topLevelItem(i).isExpanded()
        }
        selected_keys = set(selected_items)

        tree.blockSignals(True)
        tree.clear()
        for kind, item_id, obj in desired:
            top = QTreeWidgetItem()
            top.setData(0, ROLE_KIND, kind)
            top.setData(0, ROLE_ID, item_id)
            tree.addTopLevelItem(top)
            if kind == "repack_group":
                grp: RepackGroup = obj
                for part in grp.parts:
                    child = QTreeWidgetItem()
                    child.setData(0, ROLE_KIND, "repack_part")
                    child.setData(0, ROLE_ID, part.gid or part.filename)
                    top.addChild(child)
                top.setExpanded(item_id in expanded_groups or grp.status != RepackStatus.COMPLETED)
            if (kind, item_id) in selected_keys:
                top.setSelected(True)
        tree.blockSignals(False)

    for idx, (kind, _item_id, obj) in enumerate(desired):
        top = tree.topLevelItem(idx)
        if not top:
            continue
        if kind == "download":
            _populate_download_item(top, obj)
        else:
            _populate_repack_item(top, obj, latest_stats)


def _populate_download_item(item: QTreeWidgetItem, s: DownloadStats) -> None:
    is_torrent = (
        getattr(s, "is_torrent", False)
        or s.num_peers > 0
        or s.num_seeders > 0
        or s.is_metadata
        or s.name.endswith(".torrent")
    )
    proto = "TORRENT" if is_torrent else "HTTP"
    item.setText(COL_NAME, s.name)
    item.setText(COL_SIZE, "Fetching..." if (s.is_metadata and s.total_bytes == 0) else s.total_human)
    item.setText(COL_SPEED, "0 B/s" if s.is_complete else s.download_speed_human)

    badge = ""
    if getattr(s, "seeding", False):
        badge = "Seeding"
    elif s.status in ("authentication required", "retrying", "seeding", "checking"):
        badge = s.status.capitalize()
    elif s.is_metadata:
        badge = "Fetching Metadata"
    elif s.status == "paused":
        badge = "Paused"
    elif s.is_error:
        badge = "Error"
    elif s.status == "waiting":
        badge = "Waiting"

    item.setText(COL_ETA, "" if (badge or s.is_complete) else s.eta_human)
    pct = 0.0 if s.is_metadata else (100.0 if s.is_complete else s.progress)

    item.setData(0, ROLE_PROTOCOL, proto)
    item.setData(3, ROLE_ETA_BADGE, badge)
    item.setData(3, ROLE_IS_COMPLETE, s.is_complete)
    item.setData(3, ROLE_STATUS_RAW, "seeding" if s.seeding else s.status)
    item.setData(4, ROLE_PROGRESS, pct)
    item.setData(4, ROLE_IS_COMPLETE, s.is_complete)
    item.setData(4, ROLE_PROTOCOL, proto)


def _populate_repack_item(
    top: QTreeWidgetItem, grp: RepackGroup, latest_stats: dict[str, DownloadStats]
) -> None:
    total_b = 0
    done_b = 0
    cur_speed = 0
    for p in grp.parts:
        st = latest_stats.get(p.gid) if p.gid else None
        if st:
            total_b += st.total_bytes
            done_b += st.completed_bytes
            if not st.is_complete:
                cur_speed += st.download_speed

    is_done = grp.status == RepackStatus.COMPLETED
    badge = ""
    if grp.paused:
        badge = "Paused"
    elif grp.status == RepackStatus.VERIFYING:
        badge = "Verifying"
    elif grp.status == RepackStatus.EXTRACTING:
        badge = "Extracting (7z)"
    elif grp.status == RepackStatus.ERROR:
        badge = "Error"
    elif grp.status == RepackStatus.QUEUED:
        badge = "Queued"

    pct = sum(
        100 if p.completed else latest_stats[p.gid].progress if p.gid in latest_stats else 0
        for p in grp.parts
    ) / max(1, grp.total_parts)
    if is_done:
        pct = 100.0

    top.setText(COL_NAME, f"{grp.title} (Archive Batch)")
    top.setText(
        COL_SIZE, DownloadStats._humanize_bytes(total_b) if total_b > 0 else f"{grp.total_parts} parts"
    )
    top.setText(
        COL_SPEED, "0 KB/s" if (is_done or cur_speed == 0) else DownloadStats._humanize_speed(cur_speed)
    )
    top.setText(COL_ETA, "")

    top.setData(0, ROLE_PROTOCOL, "ARCHIVE")
    top.setData(3, ROLE_ETA_BADGE, badge)
    top.setData(3, ROLE_IS_COMPLETE, is_done)
    top.setData(
        3,
        ROLE_STATUS_RAW,
        "paused"
        if grp.paused
        else ("active" if grp.status == RepackStatus.DOWNLOADING else grp.status.name.lower()),
    )
    top.setData(4, ROLE_PROGRESS, pct)
    top.setData(4, ROLE_IS_COMPLETE, is_done)
    top.setData(4, ROLE_PROTOCOL, "ARCHIVE")

    for idx, part in enumerate(grp.parts):
        child = top.child(idx)
        if not child:
            continue
        child.setData(0, ROLE_ID, part.gid or part.filename)
        st = latest_stats.get(part.gid) if part.gid else None
        p_done = part.completed or (st is not None and st.is_complete)
        p_size = st.total_human if (st and st.total_bytes > 0) else "—"
        p_spd = "" if (p_done or not st) else st.download_speed_human
        p_pct = 100.0 if p_done else (st.progress if st else 0.0)

        child.setText(COL_NAME, part.filename)
        child.setText(COL_SIZE, p_size)
        child.setText(COL_SPEED, p_spd)
        child.setText(COL_ETA, "" if p_done else (st.eta_human if st else "Queued"))
        child.setData(0, ROLE_PROTOCOL, "")
        child.setData(3, ROLE_ETA_BADGE, "")
        child.setData(3, ROLE_STATUS_RAW, "complete" if p_done else st.status if st else "queued")
        child.setData(3, ROLE_IS_COMPLETE, p_done)
        child.setData(4, ROLE_PROGRESS, p_pct)
        child.setData(4, ROLE_IS_COMPLETE, p_done)


class QueueCoordinator:
    """Owns display ordering, poll aggregation and inspector telemetry."""

    def __init__(self, ctrl: DownloadController, repack_mgr: RepackManager) -> None:
        self.ctrl = ctrl
        self.repack_mgr = repack_mgr
        self.gids_order: list[str] = []
        self.source_urls: dict[str, str] = {}
        self.latest_stats: dict[str, DownloadStats] = {}
        self.last_completed_gids: set[str] = set()

    @staticmethod
    def _repack_gids(groups: list[RepackGroup]) -> set[str]:
        gids: set[str] = set()
        for grp in groups:
            for p in grp.parts:
                if p.gid:
                    gids.add(p.gid)
        return gids

    def process_poll_update(
        self, all_stats: list[DownloadStats], global_stats: dict, groups=None
    ) -> tuple[PollRefreshSummary, list[RepackGroup]]:
        """Reconcile metadata transitions, compute category counts & newly completed items."""
        if groups is None:
            groups = self.repack_mgr.get_groups_snapshot() if self.repack_mgr else []

        self.last_completed_gids.update(global_stats.get("restored_gids", ()))
        meta_replaced: set[str] = set()
        for s in all_stats:
            if s.is_metadata and s.followed_by:
                for target_gid in s.followed_by:
                    meta_replaced.add(s.gid)
                    if s.gid in self.source_urls:
                        self.source_urls[target_gid] = self.source_urls.pop(s.gid)
                    if s.gid in self.gids_order and target_gid not in self.gids_order:
                        idx = self.gids_order.index(s.gid)
                        self.gids_order[idx] = target_gid

        repack_gids = self._repack_gids(groups)
        existing_gids = set(self.gids_order)
        newly_completed: list[DownloadStats] = []

        for s in all_stats:
            if s.gid in meta_replaced or s.gid in repack_gids:
                continue
            if s.gid not in existing_gids:
                self.gids_order.append(s.gid)
                existing_gids.add(s.gid)

            if s.is_complete and not s.is_metadata and s.gid not in self.last_completed_gids:
                self.last_completed_gids.add(s.gid)
                newly_completed.append(s)

        self.gids_order = [g for g in self.gids_order if g not in meta_replaced and g not in repack_gids]
        self.latest_stats = {s.gid: s for s in all_stats}

        standalone = [self.latest_stats[g] for g in self.gids_order if g in self.latest_stats]
        self.gids_order = [s.gid for s in standalone]
        self.last_completed_gids.intersection_update(self.latest_stats)
        counts = {
            cat: sum(matches_category_filter(cat, "download", s) for s in standalone)
            + sum(matches_category_filter(cat, "repack_group", g) for g in groups)
            for cat in (
                "all",
                "downloading",
                "torrents",
                "archives",
                "completed",
                "paused",
                "failed",
                "queued",
                "files",
            )
        }
        dl_bps = float(global_stats.get("download_speed", 0))
        ul_bps = float(global_stats.get("upload_speed", 0))
        summary = PollRefreshSummary(
            category_counts=counts,
            dl_bps=dl_bps,
            ul_bps=ul_bps,
            dl_speed_str=DownloadStats._humanize_speed(int(dl_bps)),
            ul_speed_str=DownloadStats._humanize_speed(int(ul_bps)),
            active_tasks=int(global_stats.get("num_active", 0)),
            newly_completed=newly_completed,
        )
        return summary, groups

    def refresh_tree(
        self,
        tree: QTreeWidget,
        active_category: str,
        selected_items: list[tuple[str, str]],
        groups: Optional[list[RepackGroup]] = None,
        search: str = "",
    ) -> None:
        if groups is None:
            groups = self.repack_mgr.get_groups_snapshot() if self.repack_mgr else []
        sync_transfer_tree(
            tree,
            self.gids_order,
            self.latest_stats,
            groups,
            active_category,
            selected_items,
            search,
        )

    def get_inspector_state(
        self,
        selected_items: list[tuple[str, str]],
        groups: Optional[list[RepackGroup]] = None,
    ) -> dict:
        """Compute chunk-map & telemetry text for the current selection (or active transfer)."""
        if groups is None:
            groups = self.repack_mgr.get_groups_snapshot() if self.repack_mgr else []

        if not selected_items:
            active = [s for s in self.latest_stats.values() if s.is_active]
            target = active[0] if active else next(iter(self.latest_stats.values()), None)
            if target:
                avg_s = target.avg_speed_human if target.avg_speed > 0 else "0.0 B/s"
                peak_s = target.max_speed_human if target.max_speed > 0 else "0.0 B/s"
                return {
                    "progress": target.progress,
                    "connections": target.connections,
                    "is_complete": target.is_complete,
                    "bitfield": target.bitfield,
                    "title": None,
                    "stats_text": f"Average {avg_s}, Peak {peak_s}",
                    "archive_meta": None,
                }
            return {
                "progress": 0.0,
                "connections": 0,
                "is_complete": False,
                "bitfield": "",
                "title": "Transfer Progress Bar",
                "stats_text": "Average —, Peak —",
                "archive_meta": None,
            }

        kind, item_id = selected_items[0]
        if kind == "download":
            st = self.latest_stats.get(item_id)
            if st:
                avg_s = st.avg_speed_human if st.avg_speed > 0 else "0.0 B/s"
                peak_s = st.max_speed_human if st.max_speed > 0 else "0.0 B/s"
                return {
                    "progress": st.progress,
                    "connections": st.connections,
                    "is_complete": st.is_complete,
                    "bitfield": st.bitfield,
                    "title": None,
                    "stats_text": f"Average {avg_s}, Peak {peak_s}",
                    "archive_meta": None,
                }
        elif kind == "repack_group":
            grp = next((g for g in groups if g.group_id == item_id), None)
            if grp:
                done = grp.status == RepackStatus.COMPLETED
                ext = str(grp.extract_dir or grp.download_dir)
                verify_txt = "SHA-256/MD5 Auto-Verify" if grp.auto_verify else "Verify Off"
                return {
                    "progress": 100.0 if done else grp.overall_progress,
                    "connections": sum(
                        self.latest_stats[p.gid].connections for p in grp.parts if p.gid in self.latest_stats
                    ),
                    "is_complete": done,
                    "bitfield": "",
                    "title": "Archive Batch Progress",
                    "stats_text": f"Parts: {grp.completed_parts}/{grp.total_parts}  |  Status: {grp.status_message}",
                    "archive_meta": f"{verify_txt}  •  7z Output: {ext}",
                }

        return {
            "progress": 0.0,
            "connections": 0,
            "is_complete": False,
            "bitfield": "",
            "title": "Transfer Progress Bar",
            "stats_text": "Average —, Peak —",
            "archive_meta": None,
        }
