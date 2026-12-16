"""Live local folder watcher with debounce, .efmignore, and atomic remote sync."""

from __future__ import annotations

import fnmatch
import os
import posixpath
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from .client import EfmClient
from .delta import delta_push_file
from .protocol import CapFlag
from .sync_engine import SyncAction, SyncEngine, SyncMode


DEFAULT_IGNORE_PATTERNS = [
    ".git/",
    ".git/**",
    "__pycache__/",
    "__pycache__/**",
    "*.pyc",
    "*.pyo",
    "*.tmp",
    "*.swp",
    "*.swo",
    "*~",
    ".DS_Store",
    "Thumbs.db",
    "*.efm.tmp",
]


@dataclass
class WatchEvent:
    timestamp: float
    action: str  # "upload" | "delete" | "skip" | "error" | "sync"
    local_path: str
    remote_path: str
    detail: str = ""


class IgnoreMatcher:
    """Matches relative POSIX paths against built-in and .efmignore patterns."""

    def __init__(self, root_dir: Optional[str] = None, extra_patterns: Optional[List[str]] = None):
        patterns = list(DEFAULT_IGNORE_PATTERNS)
        if root_dir:
            ignore_file = os.path.join(root_dir, ".efmignore")
            if os.path.isfile(ignore_file):
                with open(ignore_file, "r", encoding="utf-8", errors="ignore") as f:
                    for raw in f:
                        line = raw.strip()
                        if not line or line.startswith("#"):
                            continue
                        patterns.append(line)
        if extra_patterns:
            patterns.extend(p.strip() for p in extra_patterns if p and p.strip())
        self.patterns = patterns

    def is_ignored(self, rel_posix: str, is_dir: bool = False) -> bool:
        norm = rel_posix.replace("\\", "/").strip("/")
        if not norm or norm == ".":
            return False
        parts = norm.split("/")
        base = parts[-1]
        if base == ".efmignore":
            return True

        for raw_pat in self.patterns:
            pat = raw_pat.replace("\\", "/").lstrip("/")
            dir_only = pat.endswith("/")
            if dir_only:
                dpat = pat.rstrip("/")
                if any(fnmatch.fnmatch(seg, dpat) for seg in (parts if is_dir else parts[:-1])):
                    return True
                if norm == dpat or norm.startswith(dpat + "/"):
                    return True
                continue

            if "/" in pat:
                if fnmatch.fnmatch(norm, pat) or norm.startswith(pat.rstrip("*") + "/"):
                    return True
            else:
                if fnmatch.fnmatch(base, pat) or any(fnmatch.fnmatch(seg, pat) for seg in parts[:-1]):
                    return True
        return False


def _join_remote_dir(remote_dir: str, rel_posix: str) -> str:
    base = remote_dir.strip()
    if base.endswith(":"):
        base += "/"
    rel = rel_posix.replace("\\", "/").lstrip("/")
    if not rel:
        return base
    return f"{base.rstrip('/')}/{rel}" if base != "/" else f"/{rel}"


class FolderWatcher:
    """Watches a local folder and atomically syncs changes to the device."""

    def __init__(
        self,
        client: EfmClient,
        local_dir: str,
        remote_dir: str,
        debounce_ms: int = 300,
        delete_remote: bool = False,
        compress: bool = True,
        initial_sync: bool = False,
        on_event: Optional[Callable[[WatchEvent], None]] = None,
        poll_interval_s: float = 0.08,
    ):
        self.client = client
        self.local_dir = os.path.abspath(local_dir)
        self.remote_dir = remote_dir
        self.debounce_ms = max(20, int(debounce_ms))
        self.delete_remote = bool(delete_remote)
        self.compress = bool(compress)
        self.initial_sync = bool(initial_sync)
        self.on_event = on_event
        self.poll_interval_s = max(0.03, float(poll_interval_s))

        self.ignore = IgnoreMatcher(self.local_dir)
        self.backend_name = "polling"
        self._lock = threading.Lock()
        # rel_posix -> (deadline_monotonic, op: "upsert"|"delete")
        self._pending: Dict[str, Tuple[float, str]] = {}
        self._ensured_dirs: set[str] = set()
        self._last_snapshot: Dict[str, Tuple[int, int]] = {}
        self._stop_evt = threading.Event()
        self._flush_thread: Optional[threading.Thread] = None
        self._poll_thread: Optional[threading.Thread] = None
        self._observer = None
        self.stats = {"uploads": 0, "deletes": 0, "errors": 0, "skipped": 0}

    @property
    def is_running(self) -> bool:
        return self._flush_thread is not None and self._flush_thread.is_alive()

    def _emit(self, action: str, local_path: str, remote_path: str, detail: str = "") -> None:
        if action == "upload":
            self.stats["uploads"] += 1
        elif action == "delete":
            self.stats["deletes"] += 1
        elif action == "error":
            self.stats["errors"] += 1
        elif action == "skip":
            self.stats["skipped"] += 1
        if self.on_event is not None:
            try:
                self.on_event(WatchEvent(time.time(), action, local_path, remote_path, detail))
            except Exception:
                pass

    def _rel_posix(self, abs_or_path: str) -> Optional[str]:
        try:
            rel = os.path.relpath(os.path.abspath(abs_or_path), self.local_dir)
        except ValueError:
            return None
        if rel == ".." or rel.startswith(".." + os.sep):
            return None
        return rel.replace("\\", "/")

    def _enqueue(self, abs_path: str, op: str, is_dir: bool = False) -> None:
        rel = self._rel_posix(abs_path)
        if not rel or rel == ".":
            return
        if is_dir:
            if op == "delete" and self.delete_remote and not self.ignore.is_ignored(rel, is_dir=True):
                with self._lock:
                    self._pending[rel] = (time.monotonic() + self.debounce_ms / 1000.0, "delete_dir")
            return
        if self.ignore.is_ignored(rel, is_dir=False):
            return
        with self._lock:
            self._pending[rel] = (time.monotonic() + self.debounce_ms / 1000.0, op)

    def _scan_local(self) -> Dict[str, Tuple[int, int]]:
        snap: Dict[str, Tuple[int, int]] = {}
        if not os.path.isdir(self.local_dir):
            return snap
        stack = [self.local_dir]
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for ent in it:
                        rel = self._rel_posix(ent.path)
                        if not rel:
                            continue
                        is_d = ent.is_dir(follow_symlinks=False)
                        if self.ignore.is_ignored(rel, is_dir=is_d):
                            continue
                        if is_d:
                            stack.append(ent.path)
                        elif ent.is_file(follow_symlinks=False):
                            try:
                                st = ent.stat(follow_symlinks=False)
                                snap[rel] = (st.st_mtime_ns, st.st_size)
                            except OSError:
                                pass
            except OSError:
                pass
        return snap

    def _ensure_remote_parent(self, remote_file: str) -> None:
        if ":" in remote_file:
            drv, rest = remote_file.split(":", 1)
            drv_prefix = drv + ":"
        else:
            drv_prefix = ""
            rest = remote_file
        parent_rel = posixpath.dirname(rest)
        if not parent_rel or parent_rel == "/":
            return
        parent_full = f"{drv_prefix}{parent_rel}"
        if parent_full not in self._ensured_dirs:
            self.client.mkdir(parent_full, recursive=True)
            self._ensured_dirs.add(parent_full)

    def _perform_initial_sync(self) -> None:
        self.client.mkdir(self.remote_dir, recursive=True)
        engine = SyncEngine(self.client)
        items = engine.scan(
            self.local_dir,
            self.remote_dir,
            mode=SyncMode.MIRROR_PUSH if self.delete_remote else SyncMode.PUSH,
        )
        can_delta = bool(self.client.caps and (self.client.caps.caps & CapFlag.DELTA_SYNC))
        for item in items:
            rel = item.rel_path.replace("\\", "/")
            if self.ignore.is_ignored(rel, is_dir=False):
                continue
            rpath = _join_remote_dir(self.remote_dir, rel)
            lpath = os.path.join(self.local_dir, *rel.split("/"))
            if item.action in (SyncAction.UPLOAD_NEW, SyncAction.UPLOAD_MODIFIED) and os.path.isfile(lpath):
                self._ensure_remote_parent(rpath)
                if item.action == SyncAction.UPLOAD_MODIFIED and can_delta and os.path.getsize(lpath) > 16384:
                    st = delta_push_file(self.client, lpath, rpath, compress=self.compress)
                    self._emit("upload", lpath, rpath, f"initial delta {st.literal_bytes}/{st.total_bytes} B")
                else:
                    self.client.upload_file(lpath, rpath, compress=self.compress, atomic=True)
                    self._emit("upload", lpath, rpath, "initial sync")
            elif item.action == SyncAction.DELETE_EXTRA and self.delete_remote:
                self.client.delete(rpath, recursive=True)
                self._emit("delete", lpath, rpath, "initial sync mirror")
        self._emit("sync", self.local_dir, self.remote_dir, "Initial sync complete")

    def _flush_due(self) -> None:
        now = time.monotonic()
        due: List[Tuple[str, str]] = []
        with self._lock:
            for rel, (deadline, op) in list(self._pending.items()):
                if now >= deadline:
                    due.append((rel, op))
                    del self._pending[rel]

        for rel, op in due:
            lpath = os.path.join(self.local_dir, *rel.split("/"))
            rpath = _join_remote_dir(self.remote_dir, rel)
            try:
                if op == "upsert":
                    if not os.path.isfile(lpath):
                        continue
                    self._ensure_remote_parent(rpath)
                    can_delta = bool(self.client.caps and (self.client.caps.caps & CapFlag.DELTA_SYNC))
                    if can_delta and os.path.getsize(lpath) > 16384:
                        st = delta_push_file(self.client, lpath, rpath, compress=self.compress)
                        self._emit(
                            "upload",
                            lpath,
                            rpath,
                            f"{st.total_bytes} B (delta literal={st.literal_bytes} B)",
                        )
                    else:
                        tp = self.client.upload_file(lpath, rpath, compress=self.compress, atomic=True)
                        self._emit("upload", lpath, rpath, f"{tp.total_bytes} B (atomic)")
                elif op in ("delete", "delete_dir") and self.delete_remote:
                    self.client.delete(rpath, recursive=True)
                    self._ensured_dirs.clear()
                    self._emit("delete", lpath, rpath, "deleted")
            except Exception as exc:
                self._emit("error", lpath, rpath, str(exc))

    def _flush_loop(self) -> None:
        while not self._stop_evt.is_set():
            self._flush_due()
            self._stop_evt.wait(0.025)

    def _poll_loop(self) -> None:
        while not self._stop_evt.is_set():
            cur = self._scan_local()
            prev = self._last_snapshot
            for rel, meta in cur.items():
                if rel not in prev or prev[rel] != meta:
                    self._enqueue(os.path.join(self.local_dir, *rel.split("/")), "upsert", is_dir=False)
            if self.delete_remote:
                for rel in prev:
                    if rel not in cur:
                        self._enqueue(os.path.join(self.local_dir, *rel.split("/")), "delete", is_dir=False)
            self._last_snapshot = cur
            self._stop_evt.wait(self.poll_interval_s)

    def start(self) -> None:
        if self.is_running:
            return
        os.makedirs(self.local_dir, exist_ok=True)
        # Refresh .efmignore in case created right before start()
        self.ignore = IgnoreMatcher(self.local_dir)
        self._stop_evt.clear()

        if self.initial_sync:
            self._perform_initial_sync()

        self._last_snapshot = self._scan_local()
        self._flush_thread = threading.Thread(target=self._flush_loop, name="EfmWatchFlush", daemon=True)
        self._flush_thread.start()

        try:
            from watchdog.events import FileSystemEventHandler  # type: ignore
            from watchdog.observers import Observer  # type: ignore

            outer = self

            class _Handler(FileSystemEventHandler):
                def on_created(self, event) -> None:
                    outer._enqueue(event.src_path, "upsert", is_dir=event.is_directory)

                def on_modified(self, event) -> None:
                    if not event.is_directory:
                        outer._enqueue(event.src_path, "upsert", is_dir=False)

                def on_deleted(self, event) -> None:
                    outer._enqueue(event.src_path, "delete", is_dir=event.is_directory)

                def on_moved(self, event) -> None:
                    if outer.delete_remote:
                        outer._enqueue(event.src_path, "delete", is_dir=event.is_directory)
                    outer._enqueue(event.dest_path, "upsert", is_dir=event.is_directory)

            obs = Observer()
            obs.schedule(_Handler(), self.local_dir, recursive=True)
            obs.start()
            self._observer = obs
            self.backend_name = "watchdog"
        except ImportError:
            self.backend_name = "polling"
            self._poll_thread = threading.Thread(target=self._poll_loop, name="EfmWatchPoll", daemon=True)
            self._poll_thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        if self._observer is not None:
            try:
                self._observer.stop()
                self._observer.join(timeout=1.5)
            except Exception:
                pass
            self._observer = None
        for t in (self._poll_thread, self._flush_thread):
            if t is not None and t.is_alive():
                t.join(timeout=1.5)
        self._poll_thread = None
        self._flush_thread = None
