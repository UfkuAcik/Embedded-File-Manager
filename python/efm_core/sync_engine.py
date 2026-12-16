"""Recursive Local <-> Device Diff & Sync engine (Push, Pull, and Mirror modes)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Dict, List, Optional, Tuple

from .client import EfmClient, FileEntry, compute_local_hash
from .delta import delta_push_file
from .protocol import CapFlag


class SyncMode(str, Enum):
    PUSH = "push"
    PULL = "pull"
    MIRROR_PUSH = "mirror_push"
    MIRROR_PULL = "mirror_pull"


class SyncAction(str, Enum):
    UPLOAD_NEW = "UPLOAD_NEW"
    UPLOAD_MODIFIED = "UPLOAD_MODIFIED"
    DOWNLOAD_NEW = "DOWNLOAD_NEW"
    DOWNLOAD_MODIFIED = "DOWNLOAD_MODIFIED"
    DELETE_EXTRA = "DELETE_EXTRA"
    IDENTICAL = "IDENTICAL"


@dataclass
class SyncItem:
    rel_path: str
    action: SyncAction
    local_size: Optional[int]
    remote_size: Optional[int]
    local_mtime: Optional[int]
    remote_mtime: Optional[int]
    reason: str = ""


@dataclass
class SyncSummary:
    uploaded: int = 0
    downloaded: int = 0
    deleted: int = 0
    skipped: int = 0
    errors: List[str] = None  # type: ignore

    def __post_init__(self) -> None:
        if self.errors is None:
            self.errors = []


def _join_remote(base: str, rel: str) -> str:
    b = base.rstrip("/")
    r = rel.lstrip("/")
    if b.endswith(":"):
        return f"{b}/{r}" if r else f"{b}/"
    return f"{b}/{r}" if r else (b or "/")


class SyncEngine:
    """Computes diffs and executes unidirectional or mirror synchronization."""

    def __init__(self, client: EfmClient):
        self.client = client

    def _scan_local(self, local_dir: str) -> Dict[str, Tuple[int, int]]:
        out: Dict[str, Tuple[int, int]] = {}
        if not os.path.isdir(local_dir):
            return out
        for root, _, files in os.walk(local_dir):
            for fname in files:
                full = os.path.join(root, fname)
                rel = os.path.relpath(full, local_dir).replace("\\", "/")
                st = os.stat(full)
                out[rel] = (st.st_size, int(st.st_mtime))
        return out

    def _scan_remote(self, remote_dir: str) -> Dict[str, Tuple[int, int]]:
        out: Dict[str, Tuple[int, int]] = {}
        stack = [("", remote_dir)]
        while stack:
            rel_prefix, cur_remote = stack.pop()
            try:
                entries: List[FileEntry] = self.client.list_dir(cur_remote)
            except Exception:
                if not rel_prefix:
                    return out
                continue
            for e in entries:
                rel = f"{rel_prefix}/{e.name}" if rel_prefix else e.name
                child_remote = _join_remote(cur_remote, e.name)
                if e.is_dir:
                    stack.append((rel, child_remote))
                else:
                    out[rel] = (e.size, e.mtime)
        return out

    def scan(
        self,
        local_dir: str,
        remote_dir: str,
        mode: SyncMode = SyncMode.PUSH,
        verify_hash: bool = False,
        mtime_tolerance_s: int = 2,
    ) -> List[SyncItem]:
        local_map = self._scan_local(local_dir)
        remote_map = self._scan_remote(remote_dir)
        all_rels = sorted(set(local_map.keys()) | set(remote_map.keys()))
        items: List[SyncItem] = []

        for rel in all_rels:
            l_info = local_map.get(rel)
            r_info = remote_map.get(rel)

            if l_info is not None and r_info is None:
                if mode in (SyncMode.PUSH, SyncMode.MIRROR_PUSH):
                    items.append(SyncItem(rel, SyncAction.UPLOAD_NEW, l_info[0], None, l_info[1], None, "Missing on device"))
                elif mode == SyncMode.MIRROR_PULL:
                    items.append(SyncItem(rel, SyncAction.DELETE_EXTRA, l_info[0], None, l_info[1], None, "Extra local file"))
                else:
                    items.append(SyncItem(rel, SyncAction.IDENTICAL, l_info[0], None, l_info[1], None, "Local-only (ignored)"))
                continue

            if l_info is None and r_info is not None:
                if mode in (SyncMode.PULL, SyncMode.MIRROR_PULL):
                    items.append(SyncItem(rel, SyncAction.DOWNLOAD_NEW, None, r_info[0], None, r_info[1], "Missing locally"))
                elif mode == SyncMode.MIRROR_PUSH:
                    items.append(SyncItem(rel, SyncAction.DELETE_EXTRA, None, r_info[0], None, r_info[1], "Extra remote file"))
                else:
                    items.append(SyncItem(rel, SyncAction.IDENTICAL, None, r_info[0], None, r_info[1], "Remote-only (ignored)"))
                continue

            assert l_info is not None and r_info is not None
            l_sz, l_mt = l_info
            r_sz, r_mt = r_info

            is_diff = False
            reason = "Match"
            if l_sz != r_sz:
                is_diff = True
                reason = f"Size differs ({l_sz} vs {r_sz})"
            elif verify_hash:
                lh = compute_local_hash(os.path.join(local_dir, rel), "crc32").digest_hex
                rh = self.client.hash_file(_join_remote(remote_dir, rel), "crc32").digest_hex
                if lh != rh:
                    is_diff = True
                    reason = f"CRC32 differs ({lh} vs {rh})"
            elif r_mt > 0 and l_mt > 0 and abs(l_mt - r_mt) > mtime_tolerance_s:
                if mode in (SyncMode.PUSH, SyncMode.MIRROR_PUSH) and l_mt > r_mt + mtime_tolerance_s:
                    is_diff = True
                    reason = "Local file is newer"
                elif mode in (SyncMode.PULL, SyncMode.MIRROR_PULL) and r_mt > l_mt + mtime_tolerance_s:
                    is_diff = True
                    reason = "Remote file is newer"

            if not is_diff:
                items.append(SyncItem(rel, SyncAction.IDENTICAL, l_sz, r_sz, l_mt, r_mt, reason))
            elif mode in (SyncMode.PUSH, SyncMode.MIRROR_PUSH):
                items.append(SyncItem(rel, SyncAction.UPLOAD_MODIFIED, l_sz, r_sz, l_mt, r_mt, reason))
            else:
                items.append(SyncItem(rel, SyncAction.DOWNLOAD_MODIFIED, l_sz, r_sz, l_mt, r_mt, reason))

        return items

    def execute(
        self,
        local_dir: str,
        remote_dir: str,
        mode: SyncMode = SyncMode.PUSH,
        verify_hash: bool = False,
        dry_run: bool = False,
        items: Optional[List[SyncItem]] = None,
        progress_cb: Optional[Callable[[int, int, SyncItem], None]] = None,
    ) -> Tuple[List[SyncItem], SyncSummary]:
        if items is None:
            items = self.scan(local_dir, remote_dir, mode=mode, verify_hash=verify_hash)

        summary = SyncSummary()
        actionable = [it for it in items if it.action != SyncAction.IDENTICAL]
        total = len(actionable)
        summary.skipped = len(items) - total

        if not dry_run and mode in (SyncMode.PUSH, SyncMode.MIRROR_PUSH):
            self.client.mkdir(remote_dir, recursive=True)
        if not dry_run and mode in (SyncMode.PULL, SyncMode.MIRROR_PULL):
            os.makedirs(local_dir, exist_ok=True)

        for idx, it in enumerate(actionable):
            lpath = os.path.join(local_dir, it.rel_path)
            rpath = _join_remote(remote_dir, it.rel_path)
            if progress_cb is not None:
                progress_cb(idx, total, it)
            if dry_run:
                continue
            try:
                if it.action == SyncAction.UPLOAD_NEW:
                    self.client.upload_file(lpath, rpath)
                    summary.uploaded += 1
                elif it.action == SyncAction.UPLOAD_MODIFIED:
                    use_delta = bool(
                        os.path.isfile(lpath)
                        and os.path.getsize(lpath) > 16384
                        and self.client.caps
                        and (self.client.caps.caps & CapFlag.DELTA_SYNC)
                    )
                    if use_delta:
                        delta_push_file(self.client, lpath, rpath)
                    else:
                        self.client.upload_file(lpath, rpath)
                    summary.uploaded += 1
                elif it.action in (SyncAction.DOWNLOAD_NEW, SyncAction.DOWNLOAD_MODIFIED):
                    self.client.download_file(rpath, lpath)
                    summary.downloaded += 1
                elif it.action == SyncAction.DELETE_EXTRA:
                    if mode == SyncMode.MIRROR_PUSH:
                        self.client.delete(rpath, recursive=True)
                    elif mode == SyncMode.MIRROR_PULL:
                        if os.path.isfile(lpath):
                            os.remove(lpath)
                    summary.deleted += 1
            except Exception as exc:
                summary.errors.append(f"{it.rel_path}: {exc}")

        if progress_cb is not None and actionable:
            progress_cb(total, total, actionable[-1])
        return items, summary
