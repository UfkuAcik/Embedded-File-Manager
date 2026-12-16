"""Live Log Tail (`tail -f`) console with auto-scroll, pause, search, truncation detection, and export."""

from __future__ import annotations

from typing import Optional

from PyQt6.QtCore import QTimer
from PyQt6.QtGui import QFont, QTextCursor
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..theme import format_size
from ..worker import DeviceController


class LogViewerDialog(QDialog):
    def __init__(self, controller: DeviceController, remote_path: str, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.controller = controller
        self.remote_path = remote_path
        self._offset = 0
        self._paused = False
        self._in_flight = False
        self._raw_buffer = ""

        self.setWindowTitle(f"Live Log Viewer (tail -f) — {remote_path}")
        self.resize(840, 560)

        layout = QVBoxLayout(self)

        top = QHBoxLayout()
        self.lbl_info = QLabel(f"<b>{remote_path}</b> | 0 B")
        self.chk_autoscroll = QCheckBox("Auto-Scroll")
        self.chk_autoscroll.setChecked(True)
        self.btn_pause = QPushButton("⏸ Pause")
        self.btn_pause.clicked.connect(self._toggle_pause)
        self.btn_clear = QPushButton("Clear")
        self.btn_clear.clicked.connect(self._clear_view)
        self.btn_save = QPushButton("Save...")
        self.btn_save.clicked.connect(self._save_snapshot)

        top.addWidget(self.lbl_info, 1)
        top.addWidget(self.chk_autoscroll)
        top.addWidget(self.btn_pause)
        top.addWidget(self.btn_clear)
        top.addWidget(self.btn_save)
        layout.addLayout(top)

        search_row = QHBoxLayout()
        search_row.addWidget(QLabel("Search / Filter:"))
        self.edit_search = QLineEdit()
        self.edit_search.setPlaceholderText("Line filter...")
        self.edit_search.textChanged.connect(self._apply_filter)
        search_row.addWidget(self.edit_search, 1)
        layout.addLayout(search_row)

        self.console = QPlainTextEdit()
        self.console.setReadOnly(True)
        font = QFont("Consolas", 10)
        font.setStyleHint(QFont.StyleHint.Monospace)
        self.console.setFont(font)
        layout.addWidget(self.console, 1)

        self._timer = QTimer(self)
        self._timer.setInterval(500)
        self._timer.timeout.connect(self._poll_tail)
        self._timer.start()
        self._poll_tail()

    def _toggle_pause(self) -> None:
        self._paused = not self._paused
        self.btn_pause.setText("▶ Resume" if self._paused else "⏸ Pause")

    def _clear_view(self) -> None:
        self._raw_buffer = ""
        self.console.clear()

    def _save_snapshot(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Save Log Output", "device.log")
        if path:
            with open(path, "w", encoding="utf-8") as f:
                f.write(self.console.toPlainText())

    def _poll_tail(self) -> None:
        if self._paused or self._in_flight or not self.controller.is_connected:
            return
        self._in_flight = True
        off = self._offset
        self.controller.run_task(
            lambda cli: cli.read_tail(self.remote_path, offset=off),
            on_success=self._on_tail_data,
            on_error=self._on_tail_error,
        )

    def _on_tail_data(self, tc) -> None:
        self._in_flight = False
        if tc.truncated:
            self._raw_buffer += "\n--- [File truncated / rotated — reading from start] ---\n"
        if tc.data:
            text = tc.data.decode("utf-8", errors="replace")
            self._raw_buffer += text
            self._offset = tc.actual_offset + len(tc.data)
            self._apply_filter()
        else:
            self._offset = tc.file_size
        self.lbl_info.setText(f"<b>{self.remote_path}</b> | {format_size(tc.file_size)}")

    def _on_tail_error(self, exc: Exception) -> None:
        self._in_flight = False
        self.lbl_info.setText(f"<b>{self.remote_path}</b> | Error: {exc}")

    def _apply_filter(self) -> None:
        flt = self.edit_search.text().strip().lower()
        if not flt:
            shown = self._raw_buffer
        else:
            shown = "\n".join(line for line in self._raw_buffer.splitlines() if flt in line.lower())
        self.console.setPlainText(shown)
        if self.chk_autoscroll.isChecked():
            self.console.moveCursor(QTextCursor.MoveOperation.End)

    def closeEvent(self, event) -> None:
        self._timer.stop()
        super().closeEvent(event)
