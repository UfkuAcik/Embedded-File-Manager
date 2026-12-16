"""In-app Text / Config / Code Editor with syntax highlighting and Ctrl+S save to device."""

from __future__ import annotations

import re
from typing import Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QKeySequence, QShortcut, QSyntaxHighlighter, QTextCharFormat
from PyQt6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..worker import DeviceController


class _SimpleCodeHighlighter(QSyntaxHighlighter):
    def __init__(self, doc):
        super().__init__(doc)
        self._rules = []

        fmt_kw = QTextCharFormat()
        fmt_kw.setForeground(QColor("#cc7832"))
        fmt_kw.setFontWeight(QFont.Weight.Bold)
        keywords = (
            r"\b(?:true|false|null|None|True|False|def|class|return|import|from|if|else|elif|for|while|"
            r"void|int|uint8_t|uint16_t|uint32_t|uint64_t|bool|const|struct|include|define)\b"
        )
        self._rules.append((re.compile(keywords), fmt_kw))

        fmt_key = QTextCharFormat()
        fmt_key.setForeground(QColor("#9876aa"))
        self._rules.append((re.compile(r'"[^"\n]*"\s*(?=:)'), fmt_key))
        self._rules.append((re.compile(r"^\s*\[[^\]]+\]"), fmt_key))

        fmt_str = QTextCharFormat()
        fmt_str.setForeground(QColor("#6a8759"))
        self._rules.append((re.compile(r'"[^"\n]*"|\'[^\'\n]*\''), fmt_str))

        fmt_num = QTextCharFormat()
        fmt_num.setForeground(QColor("#6897bb"))
        self._rules.append((re.compile(r"\b\d+(?:\.\d+)?\b"), fmt_num))

        fmt_cmt = QTextCharFormat()
        fmt_cmt.setForeground(QColor("#808080"))
        self._rules.append((re.compile(r"(?://|#).*$"), fmt_cmt))

    def highlightBlock(self, text: str) -> None:
        for regex, fmt in self._rules:
            for m in regex.finditer(text):
                self.setFormat(m.start(), m.end() - m.start(), fmt)


class TextEditorDialog(QDialog):
    saved_signal = pyqtSignal(str)

    def __init__(self, controller: DeviceController, remote_path: str, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.controller = controller
        self.remote_path = remote_path
        self._dirty = False

        self.setWindowTitle(f"Editor — {remote_path}")
        self.resize(820, 600)

        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        self.lbl_info = QLabel(f"<b>{remote_path}</b> — Loading...")
        self.btn_reload = QPushButton("↻ Reload")
        self.btn_reload.clicked.connect(self.load_file)
        self.btn_save = QPushButton("💾 Save to Device (Ctrl+S)")
        self.btn_save.setObjectName("PrimaryBtn")
        self.btn_save.clicked.connect(self.save_file)
        top.addWidget(self.lbl_info, 1)
        top.addWidget(self.btn_reload)
        top.addWidget(self.btn_save)
        layout.addLayout(top)

        self.editor = QPlainTextEdit()
        font = QFont("Consolas", 10)
        font.setStyleHint(QFont.StyleHint.Monospace)
        self.editor.setFont(font)
        self.editor.setTabStopDistance(28)
        self.highlighter = _SimpleCodeHighlighter(self.editor.document())
        self.editor.textChanged.connect(self._on_text_changed)
        self.editor.cursorPositionChanged.connect(self._update_cursor)
        layout.addWidget(self.editor, 1)

        self.lbl_status = QLabel("Line 1, Col 1")
        layout.addWidget(self.lbl_status)

        self.sc_save = QShortcut(QKeySequence("Ctrl+S"), self)
        self.sc_save.activated.connect(self.save_file)

        self.load_file()

    def _on_text_changed(self) -> None:
        if not self._dirty:
            self._dirty = True
            self.setWindowTitle(f"* Editor — {self.remote_path}")

    def _update_cursor(self) -> None:
        c = self.editor.textCursor()
        self.lbl_status.setText(f"Line {c.blockNumber() + 1}, Col {c.columnNumber() + 1}")

    def load_file(self) -> None:
        self.btn_save.setEnabled(False)
        self.lbl_info.setText(f"<b>{self.remote_path}</b> — Downloading...")
        self.controller.run_task(
            lambda cli: cli.download_bytes(self.remote_path),
            on_success=self._on_loaded,
            on_error=self._on_load_error,
        )

    def _on_loaded(self, data: bytes) -> None:
        self.editor.blockSignals(True)
        self.editor.setPlainText(data.decode("utf-8", errors="replace"))
        self.editor.blockSignals(False)
        self._dirty = False
        self.setWindowTitle(f"Editor — {self.remote_path}")
        self.lbl_info.setText(f"<b>{self.remote_path}</b> ({len(data)} B)")
        self.btn_save.setEnabled(True)

    def _on_load_error(self, exc: Exception) -> None:
        self.lbl_info.setText(f"Error: {exc}")
        QMessageBox.warning(self, "Failed to Open File", str(exc))

    def save_file(self) -> None:
        raw = self.editor.toPlainText().encode("utf-8")
        self.btn_save.setEnabled(False)
        self.lbl_info.setText(f"<b>{self.remote_path}</b> — Saving...")
        self.controller.run_task(
            lambda cli: cli.upload_bytes(raw, self.remote_path),
            on_success=lambda _tp: self._on_saved(len(raw)),
            on_error=self._on_save_error,
        )

    def _on_saved(self, size_b: int) -> None:
        self._dirty = False
        self.setWindowTitle(f"Editor — {self.remote_path}")
        self.lbl_info.setText(f"<b>{self.remote_path}</b> — Saved ({size_b} B)")
        self.btn_save.setEnabled(True)
        self.saved_signal.emit(self.remote_path)

    def _on_save_error(self, exc: Exception) -> None:
        self.btn_save.setEnabled(True)
        QMessageBox.warning(self, "Save Error", str(exc))
