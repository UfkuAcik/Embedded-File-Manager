"""Main PyQt6 Desktop Window (Dual-Pane / Single-Pane browser, Transfer Queue, and Developer Tools)."""

from __future__ import annotations

import os
from typing import Dict, List, Optional

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QAction, QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from efm_core import CapFlag, DeviceCapabilities, DriveInfo, MockDevice
from .theme import format_size
from .tools import (
    DiagDialog,
    DiffSyncDialog,
    HashDialog,
    HexViewerDialog,
    ImagePreviewDialog,
    LogViewerDialog,
    MountDialog,
    OtaDialog,
    SearchDialog,
    TextEditorDialog,
    WatchDialog,
)
from .widgets import ConnectionBar, LocalPane, RemotePane, SerialMonitorDock, TransferQueueDock
from .worker import ConnectionSpec, DeviceController


class RenameDialog(QDialog):
    def __init__(self, old_name: str, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setWindowTitle("Rename")
        self.resize(340, 110)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("New Name:"))
        self.line_edit = QLineEdit(old_name)
        layout.addWidget(self.line_edit)
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)
        if "." in old_name and not old_name.startswith("."):
            self.line_edit.setSelection(0, len(old_name.rsplit(".", 1)[0]))
        else:
            self.line_edit.selectAll()

    def get_name(self) -> str:
        return self.line_edit.text().strip()


class MainWindow(QMainWindow):
    def __init__(self, mock_device: Optional[MockDevice] = None):
        super().__init__()
        self.setWindowTitle("Embedded File Manager")
        self.resize(1280, 820)
        self._mock_device = mock_device
        self._dual_pane = True
        self._clipboard_paths: List[str] = []
        self._clipboard_mode: Optional[str] = None  # "COPY" | "MOVE"
        self._last_remote_dir = "sd0:/"
        self._open_dialogs: List[QDialog] = []

        self.controller = DeviceController(self)
        self._setup_ui()
        self._wire_signals()
        self._apply_capability_state(0, connected=False)

        if mock_device is not None:
            self.connect_mock(mock_device)

    def _setup_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(4, 4, 4, 4)
        root.setSpacing(4)

        self.conn_bar = ConnectionBar()
        root.addWidget(self.conn_bar)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.local_pane = LocalPane()
        self.remote_pane = RemotePane()
        self.splitter.addWidget(self.local_pane)
        self.splitter.addWidget(self.remote_pane)
        self.splitter.setSizes([560, 720])
        root.addWidget(self.splitter, 1)

        # Collapsible Transfer Queue Dock & Multiplexed Serial Monitor Dock (tabified)
        self.transfer_dock = TransferQueueDock(self)
        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, self.transfer_dock)
        self.serial_monitor_dock = SerialMonitorDock(self)
        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, self.serial_monitor_dock)
        self.tabifyDockWidget(self.transfer_dock, self.serial_monitor_dock)
        self.transfer_dock.raise_()

        # Menus & Toolbar
        self._setup_menus_and_toolbar()

        # Status Bar
        self.lbl_status = QLabel("Disconnected")
        self.cap_bar = QProgressBar()
        self.cap_bar.setFixedWidth(220)
        self.cap_bar.setValue(0)
        self.cap_bar.setFormat("Capacity: Unknown")
        self.statusBar().addWidget(self.lbl_status, 1)
        self.statusBar().addPermanentWidget(self.cap_bar)

        # Shortcuts
        self.sc_copy = QShortcut(QKeySequence("Ctrl+C"), self.remote_pane)
        self.sc_copy.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.sc_copy.activated.connect(lambda: self._clip_from_selection("COPY"))

        self.sc_cut = QShortcut(QKeySequence("Ctrl+X"), self.remote_pane)
        self.sc_cut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.sc_cut.activated.connect(lambda: self._clip_from_selection("MOVE"))

        self.sc_paste = QShortcut(QKeySequence("Ctrl+V"), self.remote_pane)
        self.sc_paste.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.sc_paste.activated.connect(self._paste_remote)

        self.sc_rename = QShortcut(QKeySequence("F2"), self.remote_pane)
        self.sc_rename.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.sc_rename.activated.connect(self._rename_selected_remote)

        self.sc_delete = QShortcut(QKeySequence("Delete"), self.remote_pane)
        self.sc_delete.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.sc_delete.activated.connect(self._delete_selected_remote)

        self.sc_refresh = QShortcut(QKeySequence("F5"), self)
        self.sc_refresh.activated.connect(self._refresh_both)

    def _setup_menus_and_toolbar(self) -> None:
        mb = self.menuBar()
        m_file = mb.addMenu("File")
        self.act_new_folder = QAction("New Device Folder", self)
        self.act_new_folder.setIconText("New Folder")
        self.act_new_folder.triggered.connect(self._mkdir_remote)
        self.act_upload_files = QAction("Upload Files...", self)
        self.act_upload_files.setIconText("Upload Files")
        self.act_upload_files.triggered.connect(self._upload_dialog)
        self.act_upload_dir = QAction("Upload Folder...", self)
        self.act_upload_dir.setIconText("Upload Folder")
        self.act_upload_dir.triggered.connect(self._upload_dir_dialog)
        m_file.addAction(self.act_new_folder)
        m_file.addAction(self.act_upload_files)
        m_file.addAction(self.act_upload_dir)

        m_view = mb.addMenu("View")
        self.act_toggle_dual = QAction("Dual Pane (Local + Device)", self, checkable=True)
        self.act_toggle_dual.setIconText("Dual Pane")
        self.act_toggle_dual.setChecked(True)
        self.act_toggle_dual.setShortcut(QKeySequence("F9"))
        self.act_toggle_dual.toggled.connect(self.set_dual_pane)
        self.act_toggle_queue = self.transfer_dock.toggleViewAction()
        self.act_toggle_queue.setText("Transfer Queue Panel")
        self.act_toggle_monitor = self.serial_monitor_dock.toggleViewAction()
        self.act_toggle_monitor.setText("Serial Monitor Panel")
        m_view.addAction(self.act_toggle_dual)
        m_view.addAction(self.act_toggle_queue)
        m_view.addAction(self.act_toggle_monitor)

        m_tools = mb.addMenu("Tools")
        self.act_search = QAction("🔍 Recursive Search...", self)
        self.act_search.setIconText("🔍 Search")
        self.act_search.triggered.connect(self.open_search_dialog)
        self.act_sync = QAction("🔄 Folder Diff && Sync...", self)
        self.act_sync.setIconText("🔄 Diff && Sync")
        self.act_sync.triggered.connect(self.open_diff_sync_dialog)
        self.act_diag = QAction("📊 Hardware Diagnostics...", self)
        self.act_diag.setIconText("📊 Diagnostics")
        self.act_diag.triggered.connect(self.open_diag_dialog)
        self.act_mount = QAction("💾 Mount as Drive", self)
        self.act_mount.setIconText("💾 Mount Drive")
        self.act_mount.setToolTip("Mount device drive locally as a WebDAV / FUSE virtual drive")
        self.act_mount.triggered.connect(self.open_mount_dialog)
        self.act_watch = QAction("👁 Watch && Auto-Sync", self)
        self.act_watch.setIconText("👁 Watch && Sync")
        self.act_watch.setToolTip("Watch local folder and atomically sync changes to the board")
        self.act_watch.triggered.connect(self.open_watch_dialog)
        m_tools.addAction(self.act_search)
        m_tools.addAction(self.act_sync)
        m_tools.addAction(self.act_diag)
        m_tools.addSeparator()
        m_tools.addAction(self.act_mount)
        m_tools.addAction(self.act_watch)

        tb = self.addToolBar("Main Toolbar")
        tb.setMovable(False)
        tb.addAction(self.act_toggle_dual)
        tb.addSeparator()
        tb.addAction(self.act_new_folder)
        tb.addAction(self.act_upload_files)
        tb.addAction(self.act_upload_dir)
        tb.addSeparator()
        tb.addAction(self.act_search)
        tb.addAction(self.act_sync)
        tb.addAction(self.act_diag)
        tb.addSeparator()
        tb.addAction(self.act_mount)
        tb.addAction(self.act_watch)

    def _wire_signals(self) -> None:
        # Connection bar
        self.conn_bar.connect_requested.connect(self.controller.connect_device)
        self.conn_bar.disconnect_requested.connect(self.controller.disconnect_device)
        self.conn_bar.auto_reconnect_toggled.connect(self.controller.set_auto_reconnect)
        self.conn_bar.drive_changed.connect(self.remote_pane.set_drive)
        self.conn_bar.unmount_requested.connect(self._unmount_drive)
        self.conn_bar.remount_requested.connect(self._remount_drive)

        # Controller events
        self.controller.connected_signal.connect(self._on_connected)
        self.controller.disconnected_signal.connect(self._on_disconnected)
        self.controller.drives_signal.connect(self._on_drives_updated)
        self.controller.disk_info_signal.connect(self._on_disk_info)
        self.controller.status_signal.connect(self.lbl_status.setText)
        self.controller.error_signal.connect(lambda m: QMessageBox.warning(self, "Error", m))
        self.controller.transfer_added_signal.connect(self.transfer_dock.add_job)
        self.controller.transfer_updated_signal.connect(self.transfer_dock.update_job)
        self.controller.transfer_finished_signal.connect(self._on_transfer_finished)
        self.controller.log_received_signal.connect(self.serial_monitor_dock.append_log)
        self.controller.mount_state_changed.connect(
            lambda active, _info: self._set_mount_action_state(active)
        )
        self.controller.watch_state_changed.connect(
            lambda active, _info: self._set_watch_action_state(active)
        )
        self.serial_monitor_dock.console_input_submitted.connect(self.controller.send_console_input)

        # Transfer dock buttons
        self.transfer_dock.pause_clicked.connect(self.controller.pause_transfers)
        self.transfer_dock.resume_clicked.connect(self.controller.resume_transfers)
        self.transfer_dock.abort_clicked.connect(self.controller.request_abort_active)

        # Local pane actions
        self.local_pane.upload_requested.connect(self._upload_paths)
        self.local_pane.download_drop_requested.connect(self._download_dropped_remote_items)

        # Remote pane actions
        self.remote_pane.navigate_requested.connect(self._load_remote_dir)
        self.remote_pane.refresh_requested.connect(lambda: self._load_remote_dir(self.remote_pane.current_path))
        self.remote_pane.mkdir_requested.connect(self._mkdir_remote)
        self.remote_pane.upload_dialog_requested.connect(self._upload_dialog)
        self.remote_pane.upload_paths_requested.connect(self._upload_paths)
        self.remote_pane.download_requested.connect(self._download_items)
        self.remote_pane.delete_requested.connect(self._delete_remote_items)
        self.remote_pane.rename_requested.connect(self._rename_remote_item)
        self.remote_pane.cut_requested.connect(lambda items: self._set_clipboard(items, "MOVE"))
        self.remote_pane.copy_requested.connect(lambda items: self._set_clipboard(items, "COPY"))
        self.remote_pane.paste_requested.connect(self._paste_remote)
        self.remote_pane.cancel_clipboard_requested.connect(self._clear_clipboard)

        # Developer tool launches from RemotePane
        self.remote_pane.edit_text_requested.connect(self.open_text_editor)
        self.remote_pane.view_hex_requested.connect(self.open_hex_viewer)
        self.remote_pane.preview_image_requested.connect(self.open_image_preview)
        self.remote_pane.tail_log_requested.connect(self.open_log_viewer)
        self.remote_pane.hash_requested.connect(self.open_hash_dialog)
        self.remote_pane.ota_requested.connect(self.open_ota_dialog)

    def connect_mock(self, mock_device: MockDevice) -> None:
        self.controller.connect_device(ConnectionSpec(kind="mock", mock_device=mock_device))

    def set_dual_pane(self, enabled: bool) -> None:
        self._dual_pane = bool(enabled)
        self.local_pane.setVisible(self._dual_pane)
        if self.act_toggle_dual.isChecked() != self._dual_pane:
            self.act_toggle_dual.setChecked(self._dual_pane)

    def _set_mount_action_state(self, active: bool) -> None:
        self.act_mount.setText("💾 Mount as Drive (Active)" if active else "💾 Mount as Drive")
        self.act_mount.setIconText("💾 Mount (Active)" if active else "💾 Mount Drive")

    def _set_watch_action_state(self, active: bool) -> None:
        self.act_watch.setText("👁 Watch && Auto-Sync (Active)" if active else "👁 Watch && Auto-Sync")
        self.act_watch.setIconText("👁 Watch (Active)" if active else "👁 Watch && Sync")

    def _apply_capability_state(self, caps: int, connected: bool) -> None:
        """Enable or disable menus and toolbar actions according to connection state and device capabilities."""
        for act in (
            self.act_new_folder,
            self.act_upload_files,
            self.act_upload_dir,
            self.act_search,
            self.act_sync,
            self.act_diag,
            self.act_mount,
            self.act_watch,
        ):
            act.setEnabled(connected)

    def _require_connected_cap(self, required_cap: Optional[CapFlag] = None, label: str = "") -> bool:
        if not self.controller.is_connected:
            QMessageBox.information(self, "Connection Required", "Please connect to a device first.")
            return False
        if required_cap is not None:
            dev_caps = self.controller.capabilities.caps if self.controller.capabilities else 0
            if not (dev_caps & int(required_cap)):
                QMessageBox.warning(
                    self,
                    "Unsupported Feature",
                    f"The connected device does not report '{label or required_cap.name}' capability.",
                )
                return False
        return True

    def _on_connected(self, caps: DeviceCapabilities) -> None:
        self.conn_bar.set_connected_state(True, caps.drives)
        self.remote_pane.set_connected(True, caps.caps)
        self.serial_monitor_dock.set_connected(True)
        self._apply_capability_state(caps.caps, connected=True)
        target = self._last_remote_dir
        if not any(target.lower().startswith(d.lower()) for d in caps.drives):
            target = f"{caps.drives[0]}/" if caps.drives else "sd0:/"
        self.remote_pane.set_path(target)
        self._load_remote_dir(target)

    def _on_disconnected(self, reason: str) -> None:
        self.conn_bar.set_connected_state(False)
        self.remote_pane.set_connected(False)  # Clears BOTH tree_list and file_list
        self.serial_monitor_dock.set_connected(False)
        self._apply_capability_state(0, connected=False)
        self.cap_bar.setValue(0)
        self.cap_bar.setFormat("Capacity: Unknown")
        if reason:
            self.lbl_status.setText(reason)

    def _on_drives_updated(self, drives: List[DriveInfo]) -> None:
        mounted = [d.name for d in drives if d.mounted]
        if mounted:
            self.conn_bar.set_connected_state(True, mounted)

    def _on_disk_info(self, info: DriveInfo) -> None:
        if info.total_bytes > 0:
            pct = min(100, int((info.used_bytes / info.total_bytes) * 100))
            self.cap_bar.setValue(pct)
            self.cap_bar.setFormat(
                f"{info.name} {format_size(info.used_bytes)} / {format_size(info.total_bytes)}"
            )
        else:
            self.cap_bar.setValue(0)
            self.cap_bar.setFormat("Capacity: Unknown")

    def _refresh_both(self) -> None:
        self.local_pane.refresh()
        if self.controller.is_connected:
            self._load_remote_dir(self.remote_pane.current_path)

    def _load_remote_dir(self, path: str) -> None:
        if not self.controller.is_connected:
            return
        self._last_remote_dir = path
        self.remote_pane.set_path(path)
        drv = self.remote_pane.current_drive
        self.controller.run_task(
            lambda cli: (cli.list_dir(path), cli.disk_info(drv)),
            on_success=self._on_dir_and_info_loaded,
            on_error=lambda exc: QMessageBox.warning(self, "Directory Read Error", str(exc)),
        )

    def _on_dir_and_info_loaded(self, res) -> None:
        entries, dinfo = res
        self.remote_pane.set_entries(entries)
        self._on_disk_info(dinfo)

    def _on_transfer_finished(self, direction: str, _dst: str) -> None:
        if direction == "UPLOAD" and self.controller.is_connected:
            self._load_remote_dir(self.remote_pane.current_path)
        elif direction == "DOWNLOAD":
            self.local_pane.refresh()

    # -------------------------------------------------------------------------
    # Remote File Actions
    # -------------------------------------------------------------------------
    def _mkdir_remote(self) -> None:
        if not self.controller.is_connected:
            return
        name, ok = QInputDialog.getText(self, "New Folder", "Folder Name:")
        if ok and name.strip():
            rpath = self.remote_pane.join_child(name.strip())
            self.controller.run_task(
                lambda cli: cli.mkdir(rpath, recursive=True),
                on_success=lambda _r: self._load_remote_dir(self.remote_pane.current_path),
            )

    def _upload_dialog(self) -> None:
        if not self.controller.is_connected:
            return
        paths, _ = QFileDialog.getOpenFileNames(self, "Select Files to Upload")
        if paths:
            self._upload_paths(paths)

    def _upload_dir_dialog(self) -> None:
        if not self.controller.is_connected:
            return
        d = QFileDialog.getExistingDirectory(self, "Select Folder to Upload")
        if d:
            self._upload_paths([d])

    def _upload_paths(self, local_paths: List[str]) -> None:
        if not self.controller.is_connected:
            return
        existing = {e.name for e in self.remote_pane.current_items()}
        for lpath in local_paths:
            if not os.path.exists(lpath):
                continue
            bname = os.path.basename(lpath.rstrip("\\/"))
            if os.path.isdir(lpath):
                remote_root = self.remote_pane.join_child(bname)
                dirs_to_make = [remote_root]
                files_to_send: List[tuple[str, str]] = []
                for root, dirs, files in os.walk(lpath):
                    rel = os.path.relpath(root, lpath).replace("\\", "/")
                    cur_r = remote_root if rel == "." else f"{remote_root}/{rel}"
                    for sd in dirs:
                        dirs_to_make.append(f"{cur_r}/{sd}")
                    for fn in files:
                        files_to_send.append((os.path.join(root, fn), f"{cur_r}/{fn}"))
                self.controller.run_task(
                    lambda cli, dm=dirs_to_make: [cli.mkdir(p, recursive=True) for p in dm],
                    on_success=lambda _r, fs=files_to_send: [self.controller.enqueue_upload(lp, rp) for lp, rp in fs],
                )
            elif os.path.isfile(lpath):
                target_name = bname
                if target_name in existing:
                    msg = QMessageBox(self)
                    msg.setWindowTitle("File Already Exists")
                    msg.setText(f"'{target_name}' already exists at the destination. What would you like to do?")
                    b_over = msg.addButton("Overwrite", QMessageBox.ButtonRole.AcceptRole)
                    b_skip = msg.addButton("Skip", QMessageBox.ButtonRole.RejectRole)
                    b_ren = msg.addButton("Rename", QMessageBox.ButtonRole.ActionRole)
                    msg.exec()
                    clicked = msg.clickedButton()
                    if clicked == b_skip:
                        continue
                    if clicked == b_ren:
                        dlg = RenameDialog(target_name, self)
                        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.get_name():
                            target_name = dlg.get_name()
                        else:
                            continue
                self.controller.enqueue_upload(lpath, self.remote_pane.join_child(target_name))

    def _download_items(self, items: List[dict]) -> None:
        if not self.controller.is_connected or not items:
            return
        if len(items) == 1 and not items[0]["is_dir"]:
            d = items[0]
            local_path, _ = QFileDialog.getSaveFileName(self, "Save File", os.path.join(self.local_pane.current_path, d["name"]))
            if local_path:
                self.controller.enqueue_download(self.remote_pane.join_child(d["name"]), local_path, total_bytes=d["size"])
            return
        target_dir = QFileDialog.getExistingDirectory(self, "Select Download Folder", self.local_pane.current_path)
        if target_dir:
            drag_items = [
                {"path": self.remote_pane.join_child(d["name"]), "name": d["name"], "is_dir": d["is_dir"], "size": d["size"]}
                for d in items
            ]
            self._download_dropped_remote_items(drag_items, target_dir)

    def _download_dropped_remote_items(self, remote_items: List[dict], target_local_dir: str) -> None:
        if not self.controller.is_connected:
            return

        def _collect_and_download(cli) -> List[tuple[str, str, int]]:
            plan: List[tuple[str, str, int]] = []
            for it in remote_items:
                rpath = it["path"]
                ltarget = os.path.join(target_local_dir, it["name"])
                if not it["is_dir"]:
                    plan.append((rpath, ltarget, it.get("size", 0)))
                else:
                    stack = [(rpath, ltarget)]
                    while stack:
                        cr, cl = stack.pop()
                        os.makedirs(cl, exist_ok=True)
                        for child in cli.list_dir(cr):
                            rc = f"{cr.rstrip('/')}/{child.name}"
                            lc = os.path.join(cl, child.name)
                            if child.is_dir:
                                stack.append((rc, lc))
                            else:
                                plan.append((rc, lc, child.size))
            return plan

        self.controller.run_task(
            _collect_and_download,
            on_success=lambda plan: [self.controller.enqueue_download(r, l, total_bytes=s) for r, l, s in plan],
        )

    def _delete_remote_items(self, items: List[dict]) -> None:
        if not self.controller.is_connected or not items:
            return
        names = ", ".join(d["name"] for d in items[:3]) + ("..." if len(items) > 3 else "")
        reply = QMessageBox.question(
            self,
            "Confirm Delete",
            f"Permanently delete {len(items)} selected item(s) ({names}) from the device? (Folders are deleted recursively)",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        paths = [self.remote_pane.join_child(d["name"]) for d in items]
        self.controller.run_task(
            lambda cli: [cli.delete(p, recursive=True) for p in paths],
            on_success=lambda _r: self._load_remote_dir(self.remote_pane.current_path),
        )

    def _delete_selected_remote(self) -> None:
        sel = self.remote_pane.selected_items_data()
        if sel:
            self._delete_remote_items(sel)

    def _rename_remote_item(self, d: dict) -> None:
        if not self.controller.is_connected:
            return
        dlg = RenameDialog(d["name"], self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            new_name = dlg.get_name()
            if new_name and new_name != d["name"]:
                old_p = self.remote_pane.join_child(d["name"])
                new_p = self.remote_pane.join_child(new_name)
                self.controller.run_task(
                    lambda cli: cli.rename_move(old_p, new_p),
                    on_success=lambda _r: self._load_remote_dir(self.remote_pane.current_path),
                )

    def _rename_selected_remote(self) -> None:
        sel = self.remote_pane.selected_items_data()
        if len(sel) == 1:
            self._rename_remote_item(sel[0])

    def _clip_from_selection(self, mode: str) -> None:
        sel = self.remote_pane.selected_items_data()
        if sel:
            self._set_clipboard(sel, mode)

    def _set_clipboard(self, items: List[dict], mode: str) -> None:
        self._clipboard_paths = [self.remote_pane.join_child(d["name"]) for d in items]
        self._clipboard_mode = mode
        label = f"{'Copy' if mode == 'COPY' else 'Cut'}: {len(items)} item(s)"
        self.remote_pane.set_clipboard_state(True, label)
        self.lbl_status.setText(label)

    def _clear_clipboard(self) -> None:
        self._clipboard_paths.clear()
        self._clipboard_mode = None
        self.remote_pane.set_clipboard_state(False)

    def _paste_remote(self) -> None:
        if not self.controller.is_connected or not self._clipboard_paths or not self._clipboard_mode:
            return
        ops: List[tuple[str, str]] = []
        for src in self._clipboard_paths:
            name = src.rsplit("/", 1)[-1]
            dst = self.remote_pane.join_child(name)
            if src != dst:
                ops.append((src, dst))
        if not ops:
            self._clear_clipboard()
            return
        mode = self._clipboard_mode
        self._clear_clipboard()

        def _do(cli):
            for s, d in ops:
                if mode == "MOVE":
                    cli.rename_move(s, d)
                else:
                    cli.copy(s, d)

        self.controller.run_task(_do, on_success=lambda _r: self._load_remote_dir(self.remote_pane.current_path))

    def _unmount_drive(self, drive: str) -> None:
        if not self.controller.is_connected:
            return
        self.controller.run_task(
            lambda cli: cli.unmount(drive),
            on_success=lambda _r: (
                self.remote_pane.clear_entries(),
                self.lbl_status.setText(f"{drive} safely unmounted."),
            ),
        )

    def _remount_drive(self, drive: str) -> None:
        if not self.controller.is_connected:
            return
        self.controller.run_task(
            lambda cli: cli.remount(drive),
            on_success=lambda res: (
                self.lbl_status.setText(f"{drive} mounted (mounted={res[0]}, {res[1]})."),
                self._load_remote_dir(f"{drive}/"),
            ),
        )

    # -------------------------------------------------------------------------
    # Developer Tools Launchers
    # -------------------------------------------------------------------------
    def _track_dialog(self, dlg: QDialog) -> QDialog:
        self._open_dialogs.append(dlg)
        dlg.finished.connect(lambda _code, d=dlg: self._open_dialogs.remove(d) if d in self._open_dialogs else None)
        dlg.show()
        return dlg

    def open_text_editor(self, remote_path: str) -> Optional[TextEditorDialog]:
        if not self._require_connected_cap():
            return None
        dlg = TextEditorDialog(self.controller, remote_path, self)
        dlg.saved_signal.connect(lambda _p: self._load_remote_dir(self.remote_pane.current_path))
        return self._track_dialog(dlg)  # type: ignore

    def open_hex_viewer(self, remote_path: str, file_size: int = 0) -> Optional[HexViewerDialog]:
        if not self._require_connected_cap():
            return None
        dlg = HexViewerDialog(self.controller, remote_path, file_size=file_size, parent=self)
        return self._track_dialog(dlg)  # type: ignore

    def open_image_preview(self, remote_path: str) -> Optional[ImagePreviewDialog]:
        if not self._require_connected_cap():
            return None
        dlg = ImagePreviewDialog(self.controller, remote_path, parent=self)
        return self._track_dialog(dlg)  # type: ignore

    def open_log_viewer(self, remote_path: str) -> Optional[LogViewerDialog]:
        if not self._require_connected_cap():
            return None
        dlg = LogViewerDialog(self.controller, remote_path, parent=self)
        return self._track_dialog(dlg)  # type: ignore

    def open_hash_dialog(self, remote_path: str) -> Optional[HashDialog]:
        if not self._require_connected_cap():
            return None
        dlg = HashDialog(self.controller, remote_path, parent=self)
        return self._track_dialog(dlg)  # type: ignore

    def open_ota_dialog(self, remote_path: str) -> Optional[OtaDialog]:
        if not self._require_connected_cap(CapFlag.OTA, "OTA"):
            return None
        dlg = OtaDialog(self.controller, remote_path, parent=self)
        return self._track_dialog(dlg)  # type: ignore

    def open_search_dialog(self) -> Optional[SearchDialog]:
        if not self._require_connected_cap():
            return None
        dlg = SearchDialog(self.controller, root_path=f"{self.remote_pane.current_drive}/", parent=self)
        dlg.navigate_to_result.connect(self._load_remote_dir)
        return self._track_dialog(dlg)  # type: ignore

    def open_diff_sync_dialog(self) -> Optional[DiffSyncDialog]:
        if not self._require_connected_cap():
            return None
        dlg = DiffSyncDialog(self.controller, self.local_pane.current_path, self.remote_pane.current_path, parent=self)
        dlg.sync_completed.connect(self._refresh_both)
        return self._track_dialog(dlg)  # type: ignore

    def open_diag_dialog(self) -> Optional[DiagDialog]:
        if not self._require_connected_cap():
            return None
        dlg = DiagDialog(self.controller, parent=self)
        return self._track_dialog(dlg)  # type: ignore

    def open_mount_dialog(self) -> Optional[MountDialog]:
        if not self._require_connected_cap():
            return None
        dlg = MountDialog(self.controller, default_drive=self.remote_pane.current_drive, parent=self)
        return self._track_dialog(dlg)  # type: ignore

    def open_watch_dialog(self) -> Optional[WatchDialog]:
        if not self._require_connected_cap():
            return None
        dlg = WatchDialog(self.controller, self.local_pane.current_path, self.remote_pane.current_path, parent=self)
        return self._track_dialog(dlg)  # type: ignore

    def closeEvent(self, event) -> None:
        for dlg in list(self._open_dialogs):
            dlg.close()
        self.controller.shutdown()
        event.accept()
