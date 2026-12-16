"""Folder Diff & Sync Dialog powered by SyncEngine."""

from __future__ import annotations

from typing import List, Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from efm_core import SyncAction, SyncEngine, SyncItem, SyncMode
from ..theme import format_size
from ..worker import DeviceController

_ACTION_COLORS = {
    SyncAction.UPLOAD_NEW: QColor("#3fb950"),
    SyncAction.UPLOAD_MODIFIED: QColor("#d29922"),
    SyncAction.DOWNLOAD_NEW: QColor("#58a6ff"),
    SyncAction.DOWNLOAD_MODIFIED: QColor("#d29922"),
    SyncAction.DELETE_EXTRA: QColor("#f85149"),
    SyncAction.IDENTICAL: QColor("#8b949e"),
}

_ACTION_LABELS = {
    SyncAction.UPLOAD_NEW: "New (Upload)",
    SyncAction.UPLOAD_MODIFIED: "Modified (Upload)",
    SyncAction.DOWNLOAD_NEW: "New (Download)",
    SyncAction.DOWNLOAD_MODIFIED: "Modified (Download)",
    SyncAction.DELETE_EXTRA: "Extra (Delete)",
    SyncAction.IDENTICAL: "Identical",
}


class DiffSyncDialog(QDialog):
    sync_completed = pyqtSignal()

    def __init__(
        self,
        controller: DeviceController,
        local_dir: str,
        remote_dir: str,
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.controller = controller
        self._items: List[SyncItem] = []

        self.setWindowTitle("Folder Diff & Sync")
        self.resize(860, 560)

        layout = QVBoxLayout(self)

        row1 = QHBoxLayout()
        self.edit_local = QLineEdit(local_dir)
        btn_browse = QPushButton("Browse...")
        btn_browse.clicked.connect(self._pick_local)
        self.edit_remote = QLineEdit(remote_dir)
        row1.addWidget(QLabel("Local:"))
        row1.addWidget(self.edit_local, 1)
        row1.addWidget(btn_browse)
        row1.addWidget(QLabel("Device:"))
        row1.addWidget(self.edit_remote, 1)
        layout.addLayout(row1)

        row2 = QHBoxLayout()
        self.combo_mode = QComboBox()
        self.combo_mode.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.combo_mode.addItem("Push (Local -> Device)", SyncMode.PUSH)
        self.combo_mode.addItem("Pull (Device -> Local)", SyncMode.PULL)
        self.combo_mode.addItem("Mirror Push (Local -> Device)", SyncMode.MIRROR_PUSH)
        self.combo_mode.addItem("Mirror Pull (Device -> Local)", SyncMode.MIRROR_PULL)
        self.chk_hash = QCheckBox("Verify CRC32 Hash")
        self.btn_scan = QPushButton("🔍 Compare (Scan)")
        self.btn_scan.clicked.connect(self.scan)
        self.btn_sync = QPushButton("⚡ Synchronize")
        self.btn_sync.setObjectName("PrimaryBtn")
        self.btn_sync.setEnabled(False)
        self.btn_sync.clicked.connect(self.execute_sync)

        row2.addWidget(QLabel("Mode:"))
        row2.addWidget(self.combo_mode)
        row2.addWidget(self.chk_hash)
        row2.addStretch(1)
        row2.addWidget(self.btn_scan)
        row2.addWidget(self.btn_sync)
        layout.addLayout(row2)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["File (Relative Path)", "Action", "Local Size", "Device Size", "Reason"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in range(1, 5):
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.table, 1)

        bot = QHBoxLayout()
        self.lbl_status = QLabel("Click 'Compare (Scan)' to inspect differences.")
        self.progress = QProgressBar()
        self.progress.setFixedWidth(220)
        bot.addWidget(self.lbl_status, 1)
        bot.addWidget(self.progress)
        layout.addLayout(bot)

    def _pick_local(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Select Local Folder", self.edit_local.text())
        if d:
            self.edit_local.setText(d)

    def scan(self) -> None:
        local_dir = self.edit_local.text().strip()
        remote_dir = self.edit_remote.text().strip()
        mode = self.combo_mode.currentData()
        verify_hash = self.chk_hash.isChecked()

        self.btn_scan.setEnabled(False)
        self.btn_sync.setEnabled(False)
        self.lbl_status.setText("Scanning...")
        self.controller.run_task(
            lambda cli: SyncEngine(cli).scan(local_dir, remote_dir, mode=mode, verify_hash=verify_hash),
            on_success=self._on_scanned,
            on_error=self._on_error,
        )

    def _on_scanned(self, items: List[SyncItem]) -> None:
        self._items = items
        self.table.setRowCount(0)
        actionable = 0
        for row, it in enumerate(items):
            self.table.insertRow(row)
            self.table.setItem(row, 0, QTableWidgetItem(it.rel_path))
            st_item = QTableWidgetItem(_ACTION_LABELS.get(it.action, it.action.value))
            st_item.setForeground(_ACTION_COLORS.get(it.action, QColor("#dfe1e5")))
            self.table.setItem(row, 1, st_item)
            self.table.setItem(row, 2, QTableWidgetItem(format_size(it.local_size) if it.local_size is not None else "-"))
            self.table.setItem(row, 3, QTableWidgetItem(format_size(it.remote_size) if it.remote_size is not None else "-"))
            self.table.setItem(row, 4, QTableWidgetItem(it.reason))
            if it.action != SyncAction.IDENTICAL:
                actionable += 1

        self.btn_scan.setEnabled(True)
        self.btn_sync.setEnabled(actionable > 0)
        self.lbl_status.setText(f"Scanned {len(items)} item(s) — {actionable} action(s) pending.")

    def execute_sync(self) -> None:
        local_dir = self.edit_local.text().strip()
        remote_dir = self.edit_remote.text().strip()
        mode = self.combo_mode.currentData()
        items = list(self._items)

        self.btn_scan.setEnabled(False)
        self.btn_sync.setEnabled(False)
        self.progress.setValue(0)
        self.lbl_status.setText("Synchronizing...")

        self.controller.run_task(
            lambda cli: SyncEngine(cli).execute(local_dir, remote_dir, mode=mode, items=items),
            on_success=self._on_synced,
            on_error=self._on_error,
        )

    def _on_synced(self, result) -> None:
        _items, summary = result
        self.progress.setValue(100)
        self.btn_scan.setEnabled(True)
        self.lbl_status.setText(
            f"Completed: {summary.uploaded} uploaded, {summary.downloaded} downloaded, "
            f"{summary.deleted} deleted, {len(summary.errors)} error(s)."
        )
        if summary.errors:
            QMessageBox.warning(self, "Synchronization Errors", "\n".join(summary.errors[:10]))
        self.sync_completed.emit()
        self.scan()

    def _on_error(self, exc: Exception) -> None:
        self.btn_scan.setEnabled(True)
        self.lbl_status.setText(f"Error: {exc}")
        QMessageBox.warning(self, "Error", str(exc))
