"""Paginated Binary Hex + ASCII Viewer using remote READ_TAIL chunk paging."""

from __future__ import annotations

from typing import Optional

from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..theme import format_size
from ..worker import DeviceController


def format_hex_dump(data: bytes, base_offset: int = 0) -> str:
    lines = []
    for off in range(0, len(data), 16):
        chunk = data[off : off + 16]
        hex_left = " ".join(f"{b:02X}" for b in chunk[:8])
        hex_right = " ".join(f"{b:02X}" for b in chunk[8:])
        hex_col = f"{hex_left:<23s}  {hex_right:<23s}"
        ascii_col = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        lines.append(f"{base_offset + off:08X}  {hex_col}  |{ascii_col}|")
    return "\n".join(lines)


class HexViewerDialog(QDialog):
    PAGE_SIZE = 4096

    def __init__(
        self,
        controller: DeviceController,
        remote_path: str,
        file_size: int = 0,
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.controller = controller
        self.remote_path = remote_path
        self.file_size = file_size
        self.current_offset = 0
        self._last_page_bytes = b""

        self.setWindowTitle(f"Hex Viewer — {remote_path}")
        self.resize(840, 580)

        layout = QVBoxLayout(self)

        self.lbl_info = QLabel(f"<b>{remote_path}</b>")
        layout.addWidget(self.lbl_info)

        bar = QHBoxLayout()
        self.btn_prev = QPushButton("◀ Prev 4 KB")
        self.btn_prev.clicked.connect(self.prev_page)
        self.btn_next = QPushButton("Next 4 KB ▶")
        self.btn_next.clicked.connect(self.next_page)
        self.edit_offset = QLineEdit("0x0")
        self.edit_offset.setFixedWidth(110)
        self.btn_jump = QPushButton("Jump")
        self.btn_jump.clicked.connect(self.jump_offset)
        self.btn_export = QPushButton("Save Page...")
        self.btn_export.clicked.connect(self.export_page)

        bar.addWidget(QLabel("Offset:"))
        bar.addWidget(self.edit_offset)
        bar.addWidget(self.btn_jump)
        bar.addWidget(self.btn_prev)
        bar.addWidget(self.btn_next)
        bar.addStretch(1)
        bar.addWidget(self.btn_export)
        layout.addLayout(bar)

        self.view = QPlainTextEdit()
        self.view.setReadOnly(True)
        font = QFont("Consolas", 10)
        font.setStyleHint(QFont.StyleHint.Monospace)
        self.view.setFont(font)
        layout.addWidget(self.view, 1)

        self.load_page(0)

    def load_page(self, offset: int) -> None:
        self.current_offset = max(0, offset)
        self.edit_offset.setText(f"0x{self.current_offset:X}")
        self.lbl_info.setText(f"<b>{self.remote_path}</b> — Reading...")
        self.controller.run_task(
            lambda cli: cli.read_tail(self.remote_path, offset=self.current_offset, max_bytes=self.PAGE_SIZE),
            on_success=self._on_page_loaded,
            on_error=lambda exc: QMessageBox.warning(self, "Hex Read Error", str(exc)),
        )

    def _on_page_loaded(self, chunk) -> None:
        self.file_size = chunk.file_size
        self.current_offset = chunk.actual_offset
        self._last_page_bytes = chunk.data
        self.view.setPlainText(format_hex_dump(chunk.data, self.current_offset) or "(Empty page)")
        end_off = self.current_offset + len(chunk.data)
        self.lbl_info.setText(
            f"<b>{self.remote_path}</b> | Total: {format_size(self.file_size)} | "
            f"Showing: 0x{self.current_offset:X}–0x{end_off:X}"
        )
        self.btn_prev.setEnabled(self.current_offset > 0)
        self.btn_next.setEnabled(end_off < self.file_size)

    def prev_page(self) -> None:
        self.load_page(max(0, self.current_offset - self.PAGE_SIZE))

    def next_page(self) -> None:
        if self.current_offset + self.PAGE_SIZE < self.file_size:
            self.load_page(self.current_offset + self.PAGE_SIZE)

    def jump_offset(self) -> None:
        txt = self.edit_offset.text().strip()
        try:
            off = int(txt, 16) if txt.lower().startswith("0x") else int(txt, 10)
        except ValueError:
            QMessageBox.warning(self, "Invalid Offset", "Enter a decimal or 0x... hexadecimal value.")
            return
        self.load_page(off)

    def export_page(self) -> None:
        if not self._last_page_bytes:
            return
        path, _ = QFileDialog.getSaveFileName(self, "Save Hex Page", "page.bin")
        if path:
            with open(path, "wb") as f:
                f.write(self._last_page_bytes)
