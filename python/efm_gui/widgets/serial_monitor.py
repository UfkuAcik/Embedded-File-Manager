"""Interactive multiplexed Serial Monitor dock widget."""

from __future__ import annotations

import collections
from datetime import datetime
from typing import Deque, List, Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QTextCharFormat, QTextCursor
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDockWidget,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from efm_core import LOG_CHAN_ESP_IDF, LOG_CHAN_RAW_UART, LogMessage


_LEVEL_COLORS = {
    0: "#9aa5b1",  # RAW
    1: "#7f8c9b",  # DEBUG
    2: "#e2e8f0",  # INFO
    3: "#f6ad55",  # WARN
    4: "#fc8181",  # ERROR
    5: "#63b3ed",  # SYSTEM
}


class _HistoryLineEdit(QLineEdit):
    """QLineEdit supporting Up/Down command history navigation."""

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._history: List[str] = []
        self._idx = 0

    def push_history(self, cmd: str) -> None:
        if cmd and (not self._history or self._history[-1] != cmd):
            self._history.append(cmd)
        self._idx = len(self._history)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Up and self._history:
            self._idx = max(0, self._idx - 1)
            self.setText(self._history[self._idx])
            return
        if event.key() == Qt.Key.Key_Down and self._history:
            self._idx = min(len(self._history), self._idx + 1)
            self.setText(self._history[self._idx] if self._idx < len(self._history) else "")
            return
        super().keyPressEvent(event)


class SerialMonitorDock(QDockWidget):
    """Multiplexed live Serial Monitor with filtering, export, and CMD_CONSOLE_IN input."""

    console_input_submitted = pyqtSignal(str)

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__("Serial Monitor", parent)
        self.setAllowedAreas(Qt.DockWidgetArea.BottomDockWidgetArea | Qt.DockWidgetArea.TopDockWidgetArea)
        self._history: Deque[LogMessage] = collections.deque(maxlen=5000)

        root = QWidget(self)
        layout = QVBoxLayout(root)
        layout.setContentsMargins(6, 4, 6, 4)
        layout.setSpacing(4)

        # Toolbar row
        top = QHBoxLayout()
        top.setSpacing(8)
        self.chk_timestamps = QCheckBox("Timestamps")
        self.chk_timestamps.setChecked(True)
        self.chk_timestamps.toggled.connect(self._rerender)

        self.chk_autoscroll = QCheckBox("Auto-Scroll")
        self.chk_autoscroll.setChecked(True)

        top.addWidget(self.chk_timestamps)
        top.addWidget(self.chk_autoscroll)
        top.addWidget(QLabel("Level:"))
        self.combo_level = QComboBox()
        self.combo_level.addItems(["All", "RAW", "DEBUG", "INFO", "WARN", "ERROR", "SYSTEM"])
        self.combo_level.currentIndexChanged.connect(self._rerender)
        top.addWidget(self.combo_level)

        self.edit_filter = QLineEdit()
        self.edit_filter.setPlaceholderText("Filter logs...")
        self.edit_filter.textChanged.connect(self._rerender)
        top.addWidget(self.edit_filter, 1)

        self.btn_clear = QPushButton("Clear")
        self.btn_clear.clicked.connect(self.clear_logs)
        self.btn_export = QPushButton("Export...")
        self.btn_export.clicked.connect(self.export_logs)
        top.addWidget(self.btn_clear)
        top.addWidget(self.btn_export)
        layout.addLayout(top)

        # Monospace console output
        self.console = QPlainTextEdit()
        self.console.setReadOnly(True)
        self.console.setMaximumBlockCount(5000)
        font = QFont("Consolas", 9)
        font.setStyleHint(QFont.StyleHint.Monospace)
        self.console.setFont(font)
        layout.addWidget(self.console, 1)

        # Interactive console command input bar
        bottom = QHBoxLayout()
        self.cmd_input = _HistoryLineEdit()
        self.cmd_input.setPlaceholderText("Send command to device (e.g. status, ping, help)...")
        self.cmd_input.returnPressed.connect(self._submit_input)
        self.btn_send = QPushButton("Send")
        self.btn_send.clicked.connect(self._submit_input)
        bottom.addWidget(QLabel(">"))
        bottom.addWidget(self.cmd_input, 1)
        bottom.addWidget(self.btn_send)
        layout.addLayout(bottom)

        self.set_connected(False)
        self.setWidget(root)

    def set_connected(self, connected: bool) -> None:
        self.cmd_input.setEnabled(connected)
        self.btn_send.setEnabled(connected)

    def _chan_tag(self, channel: int) -> str:
        if channel == LOG_CHAN_ESP_IDF:
            return "IDF"
        if channel == LOG_CHAN_RAW_UART:
            return "RAW"
        return "APP"

    def _format_line(self, msg: LogMessage) -> str:
        ts_part = ""
        if self.chk_timestamps.isChecked():
            ts_part = f"[{datetime.fromtimestamp(msg.timestamp).strftime('%H:%M:%S.%f')[:-3]}] "
        return f"{ts_part}[{self._chan_tag(msg.channel)}/{msg.level_name}] {msg.text}"

    def _matches_filter(self, msg: LogMessage) -> bool:
        lvl_choice = self.combo_level.currentText()
        if lvl_choice != "All" and msg.level_name != lvl_choice:
            return False
        needle = self.edit_filter.text().strip().lower()
        if needle:
            hay = f"{msg.level_name} {self._chan_tag(msg.channel)} {msg.text}".lower()
            if needle not in hay:
                return False
        return True

    def _append_formatted(self, msg: LogMessage) -> None:
        line = self._format_line(msg)
        fmt = QTextCharFormat()
        fmt.setForeground(QColor(_LEVEL_COLORS.get(msg.level, "#e2e8f0")))
        cursor = self.console.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText(line + "\n", fmt)
        if self.chk_autoscroll.isChecked():
            self.console.setTextCursor(cursor)
            self.console.ensureCursorVisible()

    def append_log(self, msg: LogMessage) -> None:
        self._history.append(msg)
        if self._matches_filter(msg):
            self._append_formatted(msg)

    def _rerender(self) -> None:
        self.console.clear()
        for msg in self._history:
            if self._matches_filter(msg):
                self._append_formatted(msg)

    def clear_logs(self) -> None:
        self._history.clear()
        self.console.clear()

    def export_logs(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "Save Log Output", "efm_serial_log.log", "Log Files (*.log *.txt)"
        )
        if not path:
            return
        with open(path, "w", encoding="utf-8") as f:
            f.write(self.console.toPlainText())

    def _submit_input(self) -> None:
        txt = self.cmd_input.text().strip()
        if not txt:
            return
        self.cmd_input.push_history(txt)
        self.cmd_input.clear()
        self.append_log(LogMessage(text=f"> {txt}", level=5, channel=0))
        self.console_input_submitted.emit(txt)
