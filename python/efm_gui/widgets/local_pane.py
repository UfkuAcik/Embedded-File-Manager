"""Local PC file browser pane with Details/Icon views, sorting, Ctrl+F filter, and Drag-and-Drop."""

from __future__ import annotations

import json
import os
import shutil
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from PyQt6.QtCore import QDir, QMimeData, QSize, Qt, QUrl, pyqtSignal
from PyQt6.QtGui import QAction, QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QStyle,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..theme import format_size
from .breadcrumb import BreadcrumbBar

MIME_REMOTE_ITEMS = "application/x-efm-remote-items"


class _LocalTree(QTreeWidget):
    def __init__(self, get_selected_paths: Callable[[], List[str]], on_remote_drop: Callable[[List[dict]], None], parent=None):
        super().__init__(parent)
        self._get_selected_paths = get_selected_paths
        self._on_remote_drop = on_remote_drop
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.CopyAction)

    def mimeTypes(self) -> List[str]:
        return ["text/uri-list", MIME_REMOTE_ITEMS]

    def mimeData(self, items) -> QMimeData:
        md = QMimeData()
        paths = self._get_selected_paths()
        md.setUrls([QUrl.fromLocalFile(p) for p in paths])
        return md

    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasFormat(MIME_REMOTE_ITEMS):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:
        if event.mimeData().hasFormat(MIME_REMOTE_ITEMS):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:
        if event.mimeData().hasFormat(MIME_REMOTE_ITEMS):
            raw = bytes(event.mimeData().data(MIME_REMOTE_ITEMS)).decode("utf-8", errors="replace")
            try:
                items = json.loads(raw)
                if isinstance(items, list) and items:
                    self._on_remote_drop(items)
                    event.acceptProposedAction()
                    return
            except Exception:
                pass
        event.ignore()


class _LocalList(QListWidget):
    def __init__(self, get_selected_paths: Callable[[], List[str]], on_remote_drop: Callable[[List[dict]], None], parent=None):
        super().__init__(parent)
        self._get_selected_paths = get_selected_paths
        self._on_remote_drop = on_remote_drop
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.CopyAction)

    def mimeTypes(self) -> List[str]:
        return ["text/uri-list", MIME_REMOTE_ITEMS]

    def mimeData(self, items) -> QMimeData:
        md = QMimeData()
        paths = self._get_selected_paths()
        md.setUrls([QUrl.fromLocalFile(p) for p in paths])
        return md

    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasFormat(MIME_REMOTE_ITEMS):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:
        if event.mimeData().hasFormat(MIME_REMOTE_ITEMS):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:
        if event.mimeData().hasFormat(MIME_REMOTE_ITEMS):
            raw = bytes(event.mimeData().data(MIME_REMOTE_ITEMS)).decode("utf-8", errors="replace")
            try:
                items = json.loads(raw)
                if isinstance(items, list) and items:
                    self._on_remote_drop(items)
                    event.acceptProposedAction()
                    return
            except Exception:
                pass
        event.ignore()


class LocalPane(QWidget):
    upload_requested = pyqtSignal(list)  # list of local paths
    download_drop_requested = pyqtSignal(list, str)  # list of remote item dicts, target_local_dir

    def __init__(self, initial_dir: Optional[str] = None, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.current_path = os.path.abspath(initial_dir or os.path.expanduser("~"))
        self._items: List[Dict[str, Any]] = []

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(4)

        # Header controls
        hdr = QHBoxLayout()
        hdr.addWidget(QLabel("<b>Local PC</b>"))
        hdr.addStretch(1)
        self.btn_home = QPushButton("⌂")
        self.btn_home.setToolTip("Home Folder")
        self.btn_home.setProperty("iconBtn", True)
        self.btn_home.setFixedSize(30, 26)
        self.btn_home.clicked.connect(lambda: self.navigate_to(os.path.expanduser("~")))
        self.btn_up = QPushButton("↑")
        self.btn_up.setToolTip("Parent Folder")
        self.btn_up.setProperty("iconBtn", True)
        self.btn_up.setFixedSize(30, 26)
        self.btn_up.clicked.connect(self.go_up)
        self.btn_refresh = QPushButton("↻")
        self.btn_refresh.setToolTip("Refresh")
        self.btn_refresh.setProperty("iconBtn", True)
        self.btn_refresh.setFixedSize(30, 26)
        self.btn_refresh.clicked.connect(self.refresh)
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

        hdr.addWidget(self.btn_home)
        hdr.addWidget(self.btn_up)
        hdr.addWidget(self.btn_refresh)
        hdr.addWidget(self.btn_filter)
        hdr.addWidget(self.combo_view)
        hdr.addWidget(self.combo_sort)
        layout.addLayout(hdr)

        self.breadcrumb = BreadcrumbBar(self.current_path, is_local=True)
        self.breadcrumb.path_clicked.connect(self.navigate_to)
        self.breadcrumb.filter_changed.connect(lambda _t: self._populate())
        self.btn_filter.clicked.connect(self.breadcrumb.toggle_filter)
        layout.addWidget(self.breadcrumb)

        self.stack = QStackedWidget()
        self.tree_list = _LocalTree(self.selected_paths, self._handle_remote_drop)
        self.tree_list.setHeaderLabels(["Name", "Modified", "Type", "Size"])
        self.tree_list.setIndentation(0)
        self.tree_list.setRootIsDecorated(False)
        self.tree_list.setAlternatingRowColors(True)
        self.tree_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree_list.setColumnWidth(0, 220)
        self.tree_list.setColumnWidth(1, 130)
        self.tree_list.setColumnWidth(2, 85)
        self.tree_list.setColumnWidth(3, 85)
        self.tree_list.itemDoubleClicked.connect(self._on_double_click)
        self.tree_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree_list.customContextMenuRequested.connect(
            lambda pos: self._show_context_menu(self.tree_list, pos)
        )

        self.file_list = _LocalList(self.selected_paths, self._handle_remote_drop)
        self.file_list.setViewMode(QListView.ViewMode.IconMode)
        self.file_list.setResizeMode(QListView.ResizeMode.Adjust)
        self.file_list.setGridSize(QSize(115, 90))
        self.file_list.setIconSize(QSize(42, 42))
        self.file_list.setWordWrap(True)
        self.file_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.file_list.itemDoubleClicked.connect(self._on_double_click)
        self.file_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.file_list.customContextMenuRequested.connect(
            lambda pos: self._show_context_menu(self.file_list, pos)
        )

        self.stack.addWidget(self.tree_list)
        self.stack.addWidget(self.file_list)
        layout.addWidget(self.stack, 1)

        self.shortcut_filter = QShortcut(QKeySequence("Ctrl+F"), self)
        self.shortcut_filter.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.shortcut_filter.activated.connect(self.breadcrumb.toggle_filter)

        self.refresh()

    def _handle_remote_drop(self, remote_items: List[dict]) -> None:
        self.download_drop_requested.emit(remote_items, self.current_path)

    def _on_view_changed(self, idx: int) -> None:
        self.stack.setCurrentIndex(idx)
        self._populate()

    def navigate_to(self, path: str) -> None:
        if os.path.isdir(path):
            self.current_path = os.path.abspath(path)
            self.breadcrumb.set_path(self.current_path)
            self.refresh()

    def go_up(self) -> None:
        parent = os.path.dirname(self.current_path)
        if parent and parent != self.current_path:
            self.navigate_to(parent)

    def refresh(self) -> None:
        self._items.clear()
        try:
            with os.scandir(self.current_path) as it:
                for entry in it:
                    try:
                        st = entry.stat()
                        is_d = entry.is_dir()
                        self._items.append(
                            {
                                "name": entry.name,
                                "path": entry.path,
                                "is_dir": is_d,
                                "size": 0 if is_d else st.st_size,
                                "mtime": int(st.st_mtime),
                            }
                        )
                    except OSError:
                        continue
        except OSError:
            pass
        self._populate()

    def _populate(self) -> None:
        self.tree_list.clear()
        self.file_list.clear()

        flt = self.breadcrumb.filter_text().lower()
        items = [i for i in self._items if not flt or flt in i["name"].lower()]

        sm = self.combo_sort.currentIndex()
        if sm == 0:
            items.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
        elif sm == 1:
            items.sort(key=lambda x: (not x["is_dir"], x["size"]))
        else:
            items.sort(key=lambda x: (not x["is_dir"], -x["size"]))

        is_icon = self.combo_view.currentIndex() == 1
        for item in items:
            dt = datetime.fromtimestamp(item["mtime"]).strftime("%d/%m/%Y %H:%M") if item["mtime"] > 0 else ""
            if item["is_dir"]:
                icon = self.style().standardIcon(QStyle.StandardPixmap.SP_DirIcon)
                type_s = "Folder"
                size_s = ""
            else:
                icon = self.style().standardIcon(QStyle.StandardPixmap.SP_FileIcon)
                ext = os.path.splitext(item["name"])[1].upper()
                type_s = f"{ext} File" if ext else "File"
                size_s = format_size(item["size"])

            if is_icon:
                txt = f"{item['name']}\n({size_s})" if size_s else item["name"]
                li = QListWidgetItem(icon, txt)
                li.setTextAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
                li.setData(Qt.ItemDataRole.UserRole, item)
                self.file_list.addItem(li)
            else:
                ti = QTreeWidgetItem([item["name"], dt, type_s, size_s])
                ti.setIcon(0, icon)
                ti.setData(0, Qt.ItemDataRole.UserRole, item)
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

    def selected_paths(self) -> List[str]:
        return [d["path"] for d in self.selected_items_data()]

    def _on_double_click(self, item) -> None:
        data = item.data(0, Qt.ItemDataRole.UserRole) if isinstance(item, QTreeWidgetItem) else item.data(Qt.ItemDataRole.UserRole)
        if data and data["is_dir"]:
            self.navigate_to(data["path"])

    def _show_context_menu(self, view, pos) -> None:
        menu = QMenu(self)
        sel = self.selected_items_data()
        if sel:
            act_upload = QAction(f"Upload to Device ({len(sel)} item(s))", self)
            act_upload.triggered.connect(lambda: self.upload_requested.emit([d["path"] for d in sel]))
            menu.addAction(act_upload)
            menu.addSeparator()

        act_mkdir = QAction("New Folder", self)
        act_mkdir.triggered.connect(self._mkdir_local)
        menu.addAction(act_mkdir)

        if len(sel) == 1:
            d = sel[0]
            act_ren = QAction("Rename", self)
            act_ren.triggered.connect(lambda: self._rename_local(d))
            menu.addAction(act_ren)

        if sel:
            act_del = QAction("Delete", self)
            act_del.triggered.connect(lambda: self._delete_local(sel))
            menu.addAction(act_del)

        menu.exec(view.viewport().mapToGlobal(pos))

    def _mkdir_local(self) -> None:
        name, ok = QInputDialog.getText(self, "New Local Folder", "Folder Name:")
        if ok and name.strip():
            os.makedirs(os.path.join(self.current_path, name.strip()), exist_ok=True)
            self.refresh()

    def _rename_local(self, d: Dict[str, Any]) -> None:
        new_name, ok = QInputDialog.getText(self, "Rename", "New Name:", text=d["name"])
        if ok and new_name.strip() and new_name.strip() != d["name"]:
            os.rename(d["path"], os.path.join(self.current_path, new_name.strip()))
            self.refresh()

    def _delete_local(self, items: List[Dict[str, Any]]) -> None:
        reply = QMessageBox.question(
            self,
            "Confirm Local Delete",
            f"Delete {len(items)} selected local item(s)?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        for d in items:
            if d["is_dir"]:
                shutil.rmtree(d["path"], ignore_errors=True)
            else:
                try:
                    os.remove(d["path"])
                except OSError:
                    pass
        self.refresh()
