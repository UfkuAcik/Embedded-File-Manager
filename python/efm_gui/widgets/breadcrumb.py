"""Clickable Breadcrumb navigation bar and inline Ctrl+F filter bar."""

from __future__ import annotations

from typing import Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)


class BreadcrumbBar(QWidget):
    path_clicked = pyqtSignal(str)
    filter_changed = pyqtSignal(str)

    def __init__(self, initial_path: str = "/", is_local: bool = False, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._is_local = is_local
        self._current_path = initial_path

        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(4)

        # Breadcrumb strip
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFixedHeight(32)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)

        self._strip = QWidget()
        self._strip_layout = QHBoxLayout(self._strip)
        self._strip_layout.setContentsMargins(2, 2, 2, 2)
        self._strip_layout.setSpacing(2)
        scroll.setWidget(self._strip)
        root_layout.addWidget(scroll)

        # Collapsible instant filter row (Ctrl+F)
        self._filter_row = QWidget()
        fl = QHBoxLayout(self._filter_row)
        fl.setContentsMargins(0, 0, 0, 0)
        fl.setSpacing(4)
        self._filter_edit = QLineEdit()
        self._filter_edit.setPlaceholderText("Instant filename filter (Esc to close)...")
        self._filter_edit.textChanged.connect(self.filter_changed)
        btn_clear = QPushButton("✕")
        btn_clear.setProperty("iconBtn", True)
        btn_clear.setFixedSize(28, 24)
        btn_clear.clicked.connect(self.hide_filter)
        fl.addWidget(QLabel("🔍"))
        fl.addWidget(self._filter_edit, 1)
        fl.addWidget(btn_clear)
        self._filter_row.hide()
        root_layout.addWidget(self._filter_row)

        self.set_path(initial_path)

    def set_path(self, path: str) -> None:
        self._current_path = path
        while self._strip_layout.count():
            item = self._strip_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

        if self._is_local:
            norm = path.replace("\\", "/")
            # Handle Windows drive e.g. C:/Users -> ["C:/", "Users"]
            if len(norm) >= 2 and norm[1] == ":":
                drive = norm[:2] + "/"
                rest = norm[3:] if len(norm) > 2 else ""
                segments = [(drive, drive)]
                acc = drive.rstrip("/")
                for seg in [s for s in rest.split("/") if s]:
                    acc = f"{acc}/{seg}"
                    segments.append((seg, acc))
            else:
                segments = [("/", "/")]
                acc = ""
                for seg in [s for s in norm.split("/") if s]:
                    acc += "/" + seg
                    segments.append((seg, acc))
        else:
            # Remote e.g. sd0:/dir/sub
            drv = "sd0:"
            rel = path
            if path.lower().startswith("sd0:"):
                drv = "sd0:"
                rel = path[4:]
            elif path.lower().startswith("flash:"):
                drv = "flash:"
                rel = path[6:]
            rel = "/" + rel.lstrip("/")
            segments = [(drv, f"{drv}/")]
            acc = ""
            for seg in [s for s in rel.split("/") if s]:
                acc += "/" + seg
                segments.append((seg, f"{drv}{acc}"))

        for idx, (label, target) in enumerate(segments):
            if idx > 0:
                sep = QLabel("›")
                sep.setStyleSheet("color: #7d828c; padding: 0 2px;")
                self._strip_layout.addWidget(sep)
            btn = QPushButton(label)
            btn.setFlat(True)
            btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            btn.setStyleSheet(
                "QPushButton { padding: 2px 6px; border: none; background: transparent; color: #dfe1e5; }"
                "QPushButton:hover { background: #35373c; border-radius: 3px; }"
            )
            btn.clicked.connect(lambda _=False, t=target: self.path_clicked.emit(t))
            self._strip_layout.addWidget(btn)

        self._strip_layout.addStretch(1)

    def show_filter(self) -> None:
        self._filter_row.show()
        self._filter_edit.setFocus()
        self._filter_edit.selectAll()

    def hide_filter(self) -> None:
        self._filter_edit.clear()
        self._filter_row.hide()

    def toggle_filter(self) -> None:
        if self._filter_row.isVisible():
            self.hide_filter()
        else:
            self.show_filter()

    def filter_text(self) -> str:
        return self._filter_edit.text().strip()
