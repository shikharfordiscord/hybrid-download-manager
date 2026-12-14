"""
queue_manager.py — Queue Partitioning, Filtering & Tree Synchronization Helpers
==============================================================================
Keeps mixed-paste archive partitioning and QTreeWidget synchronization out of main_ui.py.
"""

from __future__ import annotations

from PyQt6.QtWidgets import QTreeWidget, QTreeWidgetItem

from download_controller import DownloadStats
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

COL_NAME = 0
COL_SIZE = 1
COL_SPEED = 2
COL_ETA = 3
COL_PROGRESS = 4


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
            return s.is_active
        if cat == "torrents":
            return s.num_peers > 0 or s.num_seeders > 0 or s.is_metadata
        if cat == "archives":
            return False
        if cat == "completed":
            return s.is_complete
    else:
        g: RepackGroup = obj
        if cat == "downloading":
            return g.status in (RepackStatus.DOWNLOADING, RepackStatus.VERIFYING, RepackStatus.EXTRACTING)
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
) -> None:
    """Incrementally sync QTreeWidget items without losing selection or expansion state."""
    desired: list[tuple[str, str, object]] = []
    for gid in gids_order:
        s = latest_stats.get(gid)
        if s and matches_category_filter(active_category, "download", s):
            desired.append(("download", gid, s))
    for grp in groups:
        if matches_category_filter(active_category, "repack_group", grp):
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
    is_torrent = s.num_peers > 0 or s.num_seeders > 0 or s.is_metadata or s.name.endswith(".torrent")
    proto = "TORRENT" if is_torrent else "HTTP 16x"
    item.setText(COL_NAME, s.name)
    item.setText(COL_SIZE, "Fetching..." if (s.is_metadata and s.total_bytes == 0) else s.total_human)
    item.setText(COL_SPEED, "0 B/s" if s.is_complete else s.download_speed_human)

    badge = ""
    if s.is_metadata:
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
    item.setData(3, ROLE_STATUS_RAW, s.status)
    item.setData(4, ROLE_PROGRESS, pct)
    item.setData(4, ROLE_IS_COMPLETE, s.is_complete)
    item.setData(4, ROLE_PROTOCOL, proto)


def _populate_repack_item(top: QTreeWidgetItem, grp: RepackGroup, latest_stats: dict[str, DownloadStats]) -> None:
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
    if grp.status == RepackStatus.VERIFYING:
        badge = "Verifying SHA-256"
    elif grp.status == RepackStatus.EXTRACTING:
        badge = "Extracting (7z)"
    elif grp.status == RepackStatus.ERROR:
        badge = "Error"
    elif grp.status == RepackStatus.QUEUED:
        badge = "Queued"

    pct = (done_b / total_b * 100.0) if total_b > 0 else grp.overall_progress
    if is_done:
        pct = 100.0

    top.setText(COL_NAME, f"{grp.title} (Archive Batch)")
    top.setText(COL_SIZE, DownloadStats._humanize_bytes(total_b) if total_b > 0 else f"{grp.total_parts} parts")
    top.setText(COL_SPEED, "0 KB/s" if (is_done or cur_speed == 0) else DownloadStats._humanize_speed(cur_speed))
    top.setText(COL_ETA, "")

    top.setData(0, ROLE_PROTOCOL, "ARCHIVE")
    top.setData(3, ROLE_ETA_BADGE, badge)
    top.setData(3, ROLE_IS_COMPLETE, is_done)
    top.setData(3, ROLE_STATUS_RAW, "error" if grp.status == RepackStatus.ERROR else "active")
    top.setData(4, ROLE_PROGRESS, pct)
    top.setData(4, ROLE_IS_COMPLETE, is_done)
    top.setData(4, ROLE_PROTOCOL, "ARCHIVE")

    for idx, part in enumerate(grp.parts):
        child = top.child(idx)
        if not child:
            continue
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
        child.setData(3, ROLE_IS_COMPLETE, p_done)
        child.setData(4, ROLE_PROGRESS, p_pct)
        child.setData(4, ROLE_IS_COMPLETE, p_done)
