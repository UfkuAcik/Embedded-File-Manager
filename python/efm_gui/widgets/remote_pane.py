"""Remote embedded device file pane with Details/Icon views, multi-select, breadcrumb, filter, and Drag-and-Drop."""

from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from PyQt6.QtCore import QMimeData, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QAction, QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QStackedWidget,
    QStyle,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from efm_core import CapFlag, FileEntry
from ..theme import format_size
from .breadcrumb import BreadcrumbBar
from .local_pane import MIME_REMOTE_ITEMS


class _RemoteTree(QTreeWidget):
    def __init__(self, get_drag_items: Callable[[], List[dict]], on_urls_drop: Callable[[List[str]], None], parent=None):
        super().__init__(parent)
        self._get_drag_items = get_drag_items
        self._on_urls_drop = on_urls_drop
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.CopyAction)

    def mimeTypes(self) -> List[str]:
        return [MIME_REMOTE_ITEMS, "text/uri-list"]

    def mimeData(self, items) -> QMimeData:
        md = QMimeData()
        payload = json.dumps(self._get_drag_items()).encode("utf-8")
        md.setData(MIME_REMOTE_ITEMS, payload)
        return md

    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            paths = [u.toLocalFile() for u in event.mimeData().urls() if u.toLocalFile()]
            if paths:
                self._on_urls_drop(paths)
                event.acceptProposedAction()
                return
        event.ignore()


class _RemoteList(QListWidget):
    def __init__(self, get_drag_items: Callable[[], List[dict]], on_urls_drop: Callable[[List[str]], None], parent=None):
        super().__init__(parent)
        self._get_drag_items = get_drag_items
        self._on_urls_drop = on_urls_drop
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.CopyAction)

    def mimeTypes(self) -> List[str]:
        return [MIME_REMOTE_ITEMS, "text/uri-list"]

    def mimeData(self, items) -> QMimeData:
        md = QMimeData()
        payload = json.dumps(self._get_drag_items()).encode("utf-8")
        md.setData(MIME_REMOTE_ITEMS, payload)
        return md

    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            paths = [u.toLocalFile() for u in event.mimeData().urls() if u.toLocalFile()]
            if paths:
                self._on_urls_drop(paths)
                event.acceptProposedAction()
                return
        event.ignore()


class RemotePane(QWidget):
    navigate_requested = pyqtSignal(str)
    refresh_requested = pyqtSignal()
    mkdir_requested = pyqtSignal()
    upload_dialog_requested = pyqtSignal()
    upload_paths_requested = pyqtSignal(list)
    download_requested = pyqtSignal(list)  # list of item dicts
    delete_requested = pyqtSignal(list)
    rename_requested = pyqtSignal(dict)
    cut_requested = pyqtSignal(list)
    copy_requested = pyqtSignal(list)
    paste_requested = pyqtSignal()
    cancel_clipboard_requested = pyqtSignal()

    edit_text_requested = pyqtSignal(str)
    view_hex_requested = pyqtSignal(str, int)
    preview_image_requested = pyqtSignal(str)
    tail_log_requested = pyqtSignal(str)
    hash_requested = pyqtSignal(str)
    ota_requested = pyqtSignal(str)

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.current_drive = "sd0:"
        self.current_path = "sd0:/"
        self._connected = False
        self._caps_flags = CapFlag(0)
        self._entries: List[FileEntry] = []
        self._has_clipboard = False
        self._clipboard_label = ""

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(4)

        # Header
        hdr = QHBoxLayout()
        self.lbl_title = QLabel("<b>Embedded Device</b>")
        hdr.addWidget(self.lbl_title)
        hdr.addStretch(1)

        self.btn_up = QPushButton("↑")
        self.btn_up.setToolTip("Parent Folder (Backspace)")
        self.btn_up.setProperty("iconBtn", True)
        self.btn_up.setFixedSize(30, 26)
        self.btn_up.clicked.connect(self.go_up)
        self.btn_refresh = QPushButton("↻")
        self.btn_refresh.setToolTip("Refresh (F5)")
        self.btn_refresh.setProperty("iconBtn", True)
        self.btn_refresh.setFixedSize(30, 26)
        self.btn_refresh.clicked.connect(self.refresh_requested)
        self.btn_filter = QPushButton("🔍")
        self.btn_filter.setToolTip("Filter (Ctrl+F)")
        self.btn_filter.setProperty("iconBtn", True)
        self.btn_filter.setFixedSize(30, 26)
        self.combo_view = QComboBox()
        self.combo_view.addItems(["List", "Icons"])
        self.combo_view.currentIndexChanged.connect(self._on_view_changed)
        self.combo_sort = QComboBox()
        self.combo_sort.addItems(["Name", "Size ↑", "Size ↓"])
        self.combo_sort.currentIndexChanged.connect(self._populate)

        hdr.addWidget(self.btn_up)
        hdr.addWidget(self.btn_refresh)
        hdr.addWidget(self.btn_filter)
        hdr.addWidget(self.combo_view)
        hdr.addWidget(self.combo_sort)
        layout.addLayout(hdr)

        self.breadcrumb = BreadcrumbBar(self.current_path, is_local=False)
        self.breadcrumb.path_clicked.connect(self.navigate_to)
        self.breadcrumb.filter_changed.connect(lambda _t: self._populate())
        self.btn_filter.clicked.connect(self.breadcrumb.toggle_filter)
        layout.addWidget(self.breadcrumb)

        self.stack = QStackedWidget()
        self.tree_list = _RemoteTree(self.selected_drag_dicts, self._handle_local_urls_drop)
        self.tree_list.setHeaderLabels(["Name", "Modified", "Type", "Size"])
        self.tree_list.setIndentation(0)
        self.tree_list.setRootIsDecorated(False)
        self.tree_list.setAlternatingRowColors(True)
        self.tree_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree_list.setColumnWidth(0, 240)
        self.tree_list.setColumnWidth(1, 130)
        self.tree_list.setColumnWidth(2, 85)
        self.tree_list.setColumnWidth(3, 85)
        self.tree_list.itemDoubleClicked.connect(self._on_double_click)
        self.tree_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree_list.customContextMenuRequested.connect(
            lambda pos: self.show_context_menu(self.tree_list, pos)
        )

        self.file_list = _RemoteList(self.selected_drag_dicts, self._handle_local_urls_drop)
        self.file_list.setViewMode(QListView.ViewMode.IconMode)
        self.file_list.setResizeMode(QListView.ResizeMode.Adjust)
        self.file_list.setGridSize(QSize(115, 90))
        self.file_list.setIconSize(QSize(42, 42))
        self.file_list.setWordWrap(True)
        self.file_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.file_list.itemDoubleClicked.connect(self._on_double_click)
        self.file_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.file_list.customContextMenuRequested.connect(
            lambda pos: self.show_context_menu(self.file_list, pos)
        )

        self.stack.addWidget(self.tree_list)
        self.stack.addWidget(self.file_list)
        layout.addWidget(self.stack, 1)

        # Shortcuts scoped cleanly to RemotePane
        self.shortcut_filter = QShortcut(QKeySequence("Ctrl+F"), self)
        self.shortcut_filter.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.shortcut_filter.activated.connect(self.breadcrumb.toggle_filter)

        self.shortcut_up = QShortcut(QKeySequence("Backspace"), self)
        self.shortcut_up.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.shortcut_up.activated.connect(self.go_up)

    def _handle_local_urls_drop(self, local_paths: List[str]) -> None:
        if self._connected and local_paths:
            self.upload_paths_requested.emit(local_paths)

    def set_connected(self, connected: bool, caps_flags: CapFlag = CapFlag(0)) -> None:
        self._connected = connected
        self._caps_flags = caps_flags
        if not connected:
            self.clear_entries()

    def clear_entries(self) -> None:
        self._entries.clear()
        self.tree_list.clear()
        self.file_list.clear()

    def set_clipboard_state(self, active: bool, label: str = "") -> None:
        self._has_clipboard = active
        self._clipboard_label = label

    def set_drive(self, drive: str) -> None:
        drv = drive if drive.endswith(":") else f"{drive}:"
        self.current_drive = drv
        self.navigate_to(f"{drv}/")

    def set_path(self, path: str) -> None:
        self.current_path = path
        if path.lower().startswith("flash:"):
            self.current_drive = "flash:"
        elif path.lower().startswith("sd0:"):
            self.current_drive = "sd0:"
        self.breadcrumb.set_path(path)

    def navigate_to(self, path: str) -> None:
        self.set_path(path)
        self.navigate_requested.emit(path)

    def go_up(self) -> None:
        if not self._connected:
            return
        drv = self.current_drive
        rel = self.current_path[len(drv) :] if self.current_path.lower().startswith(drv.lower()) else self.current_path
        rel = "/" + rel.strip("/")
        if rel == "/":
            return
        parent = rel.rsplit("/", 1)[0] or "/"
        self.navigate_to(f"{drv}{parent}")

    def join_child(self, name: str) -> str:
        base = self.current_path.rstrip("/")
        if base.endswith(":"):
            return f"{base}/{name}"
        return f"{base}/{name}"

    def set_entries(self, entries: List[FileEntry]) -> None:
        self._entries = list(entries)
        self._populate()

    def current_items(self) -> List[FileEntry]:
        return list(self._entries)

    def _on_view_changed(self, idx: int) -> None:
        self.stack.setCurrentIndex(idx)
        self._populate()

    def _populate(self) -> None:
        self.tree_list.clear()
        self.file_list.clear()

        flt = self.breadcrumb.filter_text().lower()
        entries = [e for e in self._entries if not flt or flt in e.name.lower()]

        sm = self.combo_sort.currentIndex()
        if sm == 0:
            entries.sort(key=lambda x: (not x.is_dir, x.name.lower()))
        elif sm == 1:
            entries.sort(key=lambda x: (not x.is_dir, x.size))
        else:
            entries.sort(key=lambda x: (not x.is_dir, -x.size))

        is_icon = self.combo_view.currentIndex() == 1
        for e in entries:
            dt = datetime.fromtimestamp(e.mtime).strftime("%d/%m/%Y %H:%M") if e.mtime > 0 else ""
            if e.is_dir:
                icon = self.style().standardIcon(QStyle.StandardPixmap.SP_DirIcon)
                type_s = "Folder"
                size_s = ""
            else:
                icon = self.style().standardIcon(QStyle.StandardPixmap.SP_FileIcon)
                ext = os.path.splitext(e.name)[1].upper()
                type_s = f"{ext} File" if ext else "File"
                size_s = format_size(e.size)

            payload = {"name": e.name, "is_dir": e.is_dir, "size": e.size, "mtime": e.mtime}
            if is_icon:
                txt = f"{e.name}\n({size_s})" if size_s else e.name
                li = QListWidgetItem(icon, txt)
                li.setTextAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
                li.setData(Qt.ItemDataRole.UserRole, payload)
                self.file_list.addItem(li)
            else:
                ti = QTreeWidgetItem([e.name, dt, type_s, size_s])
                ti.setIcon(0, icon)
                ti.setData(0, Qt.ItemDataRole.UserRole, payload)
                self.tree_list.addTopLevelItem(ti)

    def current_view(self):
        return self.stack.currentWidget()

    def selected_items_data(self) -> List[Dict[str, Any]]:
        view = self.current_view()
        out = []
        for it in view.selectedItems():
            data = it.data(0, Qt.ItemDataRole.UserRole) if isinstance(it, QTreeWidgetItem) else it.data(Qt.ItemDataRole.UserRole)
            if data:
                out.append(data)
        return out

    def selected_drag_dicts(self) -> List[dict]:
        return [
            {
                "path": self.join_child(d["name"]),
                "name": d["name"],
                "is_dir": d["is_dir"],
                "size": d["size"],
            }
            for d in self.selected_items_data()
        ]

    def _on_double_click(self, item) -> None:
        if not self._connected:
            return
        data = item.data(0, Qt.ItemDataRole.UserRole) if isinstance(item, QTreeWidgetItem) else item.data(Qt.ItemDataRole.UserRole)
        if not data:
            return
        if data["is_dir"]:
            self.navigate_to(self.join_child(data["name"]))
            return

        rpath = self.join_child(data["name"])
        ext = os.path.splitext(data["name"])[1].lower()
        if ext in (".txt", ".json", ".ini", ".cfg", ".csv", ".yaml", ".yml", ".h", ".hpp", ".c", ".cpp", ".py", ".md"):
            self.edit_text_requested.emit(rpath)
        elif ext in (".log",):
            self.tail_log_requested.emit(rpath)
        elif ext in (".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp"):
            self.preview_image_requested.emit(rpath)
        else:
            self.download_requested.emit([data])

    def show_context_menu(self, view, pos) -> None:
        if not self._connected:
            return
        item_at = view.itemAt(pos)
        sel = self.selected_items_data()
        if item_at is not None and not sel:
            data = item_at.data(0, Qt.ItemDataRole.UserRole) if isinstance(item_at, QTreeWidgetItem) else item_at.data(Qt.ItemDataRole.UserRole)
            if data:
                sel = [data]

        menu = QMenu(self)
        if not sel:
            act_mk = QAction("New Folder", self)
            act_mk.triggered.connect(self.mkdir_requested)
            menu.addAction(act_mk)

            act_up = QAction("Upload Files from PC...", self)
            act_up.triggered.connect(self.upload_dialog_requested)
            menu.addAction(act_up)
        else:
            if len(sel) == 1:
                d = sel[0]
                rpath = self.join_child(d["name"])
                ext = os.path.splitext(d["name"])[1].lower()
                if not d["is_dir"]:
                    act_dl = QAction("Download...", self)
                    act_dl.triggered.connect(lambda: self.download_requested.emit(sel))
                    menu.addAction(act_dl)

                    act_edit = QAction("Edit Text / Config", self)
                    act_edit.triggered.connect(lambda: self.edit_text_requested.emit(rpath))
                    menu.addAction(act_edit)

                    act_hex = QAction("Hex Viewer", self)
                    act_hex.triggered.connect(lambda: self.view_hex_requested.emit(rpath, d["size"]))
                    menu.addAction(act_hex)

                    if ext in (".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp"):
                        act_img = QAction("Image Preview", self)
                        act_img.triggered.connect(lambda: self.preview_image_requested.emit(rpath))
                        menu.addAction(act_img)

                    act_tail = QAction("Live Log Tail (tail -f)", self)
                    act_tail.triggered.connect(lambda: self.tail_log_requested.emit(rpath))
                    menu.addAction(act_tail)

                    act_hash = QAction("Verify Integrity (CRC32 / SHA-256)", self)
                    act_hash.triggered.connect(lambda: self.hash_requested.emit(rpath))
                    menu.addAction(act_hash)

                    if ext == ".bin" and (self._caps_flags & CapFlag.OTA):
                        menu.addSeparator()
                        act_ota = QAction("⚡ Flash Firmware (OTA)", self)
                        act_ota.triggered.connect(lambda: self.ota_requested.emit(rpath))
                        menu.addAction(act_ota)

                    menu.addSeparator()

                act_ren = QAction("Rename (F2)", self)
                act_ren.triggered.connect(lambda: self.rename_requested.emit(d))
                menu.addAction(act_ren)
            else:
                act_dl_multi = QAction(f"Download Selected ({len(sel)} item(s))", self)
                act_dl_multi.triggered.connect(lambda: self.download_requested.emit(sel))
                menu.addAction(act_dl_multi)

            act_cut = QAction("Cut (Ctrl+X)", self)
            act_cut.triggered.connect(lambda: self.cut_requested.emit(sel))
            menu.addAction(act_cut)

            act_cp = QAction("Copy (Ctrl+C)", self)
            act_cp.triggered.connect(lambda: self.copy_requested.emit(sel))
            menu.addAction(act_cp)

            act_del = QAction(f"Delete ({len(sel)} item(s)) (Delete)", self)
            act_del.triggered.connect(lambda: self.delete_requested.emit(sel))
            menu.addAction(act_del)

        if self._has_clipboard:
            menu.addSeparator()
            act_paste = QAction(f"Paste ({self._clipboard_label})", self)
            act_paste.triggered.connect(self.paste_requested)
            menu.addAction(act_paste)

            act_cancel = QAction("Cancel Copy / Cut", self)
            act_cancel.triggered.connect(self.cancel_clipboard_requested)
            menu.addAction(act_cancel)

        # Correctly map coordinates via viewport() for BOTH tree_list and file_list
        menu.exec(view.viewport().mapToGlobal(pos))
