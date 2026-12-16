"""Recursive device search dialog with double-click navigation to result folder."""

from __future__ import annotations

from datetime import datetime
from typing import List, Optional

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from efm_core import SearchMatch
from ..theme import format_size
from ..worker import DeviceController


class SearchDialog(QDialog):
    navigate_to_result = pyqtSignal(str)  # parent remote folder path

    def __init__(self, controller: DeviceController, root_path: str = "sd0:/", parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.controller = controller
        self.setWindowTitle("Recursive File Search")
        self.resize(780, 520)

        layout = QVBoxLayout(self)

        row1 = QHBoxLayout()
        self.edit_root = QLineEdit(root_path)
        self.edit_name = QLineEdit()
        self.edit_name.setPlaceholderText("Filename (e.g. config)...")
        self.edit_ext = QLineEdit()
        self.edit_ext.setPlaceholderText("Extension (e.g. .log)")
        self.edit_ext.setFixedWidth(120)
        row1.addWidget(QLabel("Root:"))
        row1.addWidget(self.edit_root)
        row1.addWidget(QLabel("Name:"))
        row1.addWidget(self.edit_name, 1)
        row1.addWidget(QLabel("Extension:"))
        row1.addWidget(self.edit_ext)
        layout.addLayout(row1)

        row2 = QHBoxLayout()
        self.spin_min = QSpinBox()
        self.spin_min.setRange(0, 2_000_000_000)
        self.spin_max = QSpinBox()
        self.spin_max.setRange(0, 2_000_000_000)
        self.spin_max.setValue(0)
        self.spin_max.setSpecialValueText("Unlimited")
        self.btn_search = QPushButton("🔍 Search")
        self.btn_search.setObjectName("PrimaryBtn")
        self.btn_search.clicked.connect(self.start_search)
        self.btn_abort = QPushButton("Stop")
        self.btn_abort.setEnabled(False)
        self.btn_abort.clicked.connect(self.controller.request_abort_active)
        row2.addWidget(QLabel("Min Size (B):"))
        row2.addWidget(self.spin_min)
        row2.addWidget(QLabel("Max Size (B):"))
        row2.addWidget(self.spin_max)
        row2.addStretch(1)
        row2.addWidget(self.btn_search)
        row2.addWidget(self.btn_abort)
        layout.addLayout(row2)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Full Path", "Type", "Size", "Modified"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in range(1, 4):
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        self.table.itemDoubleClicked.connect(self._on_double_click)
        layout.addWidget(self.table, 1)

        self.lbl_status = QLabel("Enter search criteria and click 'Search'. Double-click a result to open its folder.")
        layout.addWidget(self.lbl_status)

    def start_search(self) -> None:
        root = self.edit_root.text().strip() or "sd0:/"
        name_q = self.edit_name.text().strip()
        ext_q = self.edit_ext.text().strip()
        min_s = self.spin_min.value()
        max_s = self.spin_max.value() if self.spin_max.value() > 0 else 0xFFFFFFFFFFFFFFFF

        self.btn_search.setEnabled(False)
        self.btn_abort.setEnabled(True)
        self.lbl_status.setText("Searching...")
        self.controller.run_task(
            lambda cli: cli.search(root, name_substr=name_q, ext_filter=ext_q, min_size=min_s, max_size=max_s, max_results=500),
            on_success=self._on_results,
            on_error=self._on_error,
        )

    def _on_results(self, result) -> None:
        matches, truncated = result
        self.btn_search.setEnabled(True)
        self.btn_abort.setEnabled(False)
        self.table.setRowCount(0)
        for row, m in enumerate(matches):
            self.table.insertRow(row)
            p_item = QTableWidgetItem(m.path)
            p_item.setData(256, m)
            self.table.setItem(row, 0, p_item)
            self.table.setItem(row, 1, QTableWidgetItem("Folder" if m.is_dir else "File"))
            self.table.setItem(row, 2, QTableWidgetItem("" if m.is_dir else format_size(m.size)))
            dt = datetime.fromtimestamp(m.mtime).strftime("%d/%m/%Y %H:%M") if m.mtime > 0 else "-"
            self.table.setItem(row, 3, QTableWidgetItem(dt))
        self.lbl_status.setText(f"Found {len(matches)} match(es)" + (" (limit reached)" if truncated else ""))

    def _on_error(self, exc: Exception) -> None:
        self.btn_search.setEnabled(True)
        self.btn_abort.setEnabled(False)
        self.lbl_status.setText(f"Error: {exc}")
        QMessageBox.warning(self, "Search Error", str(exc))

    def _on_double_click(self, item) -> None:
        row = item.row()
        first = self.table.item(row, 0)
        m: Optional[SearchMatch] = first.data(256) if first else None
        if not m:
            return
        if m.is_dir:
            target = m.path
        else:
            target = m.path.rsplit("/", 1)[0]
            if target.endswith(":"):
                target += "/"
        self.navigate_to_result.emit(target)
        self.accept()
