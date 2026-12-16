"""Fast in-app Image Previewer for PNG/JPG/BMP/GIF/WEBP files stored on the device."""

from __future__ import annotations

from typing import Optional

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QImage, QPixmap
from PyQt6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..theme import format_size
from ..worker import DeviceController


class ImagePreviewDialog(QDialog):
    def __init__(self, controller: DeviceController, remote_path: str, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.controller = controller
        self.remote_path = remote_path
        self._pixmap: Optional[QPixmap] = None
        self._zoom = 1.0
        self._fit_mode = True

        self.setWindowTitle(f"Image Preview — {remote_path}")
        self.resize(760, 560)

        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        self.lbl_meta = QLabel(f"<b>{remote_path}</b> — Loading...")
        self.btn_zoom_out = QPushButton("−")
        self.btn_zoom_out.setProperty("iconBtn", True)
        self.btn_zoom_out.setFixedSize(30, 26)
        self.btn_zoom_out.clicked.connect(lambda: self._set_zoom(self._zoom * 0.8))
        self.btn_zoom_in = QPushButton("+")
        self.btn_zoom_in.setProperty("iconBtn", True)
        self.btn_zoom_in.setFixedSize(30, 26)
        self.btn_zoom_in.clicked.connect(lambda: self._set_zoom(self._zoom * 1.25))
        self.btn_actual = QPushButton("1:1")
        self.btn_actual.clicked.connect(lambda: self._set_zoom(1.0))
        self.btn_fit = QPushButton("Fit")
        self.btn_fit.clicked.connect(self._enable_fit)

        top.addWidget(self.lbl_meta, 1)
        top.addWidget(self.btn_zoom_out)
        top.addWidget(self.btn_zoom_in)
        top.addWidget(self.btn_actual)
        top.addWidget(self.btn_fit)
        layout.addLayout(top)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.lbl_image = QLabel("Loading...")
        self.lbl_image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.scroll.setWidget(self.lbl_image)
        layout.addWidget(self.scroll, 1)

        self.controller.run_task(
            lambda cli: cli.download_bytes(self.remote_path),
            on_success=self._on_loaded,
            on_error=lambda exc: QMessageBox.warning(self, "Preview Error", str(exc)),
        )

    def _on_loaded(self, raw: bytes) -> None:
        pm = QPixmap()
        if not pm.loadFromData(raw):
            # Pillow fallback (e.g. WebP/exotic formats)
            try:
                import io
                from PIL import Image

                img = Image.open(io.BytesIO(raw)).convert("RGBA")
                qimg = QImage(img.tobytes("raw", "RGBA"), img.width, img.height, QImage.Format.Format_RGBA8888)
                pm = QPixmap.fromImage(qimg)
            except Exception as exc:
                self.lbl_image.setText(f"Failed to decode image: {exc}")
                return

        self._pixmap = pm
        self.lbl_meta.setText(
            f"<b>{self.remote_path}</b> | {pm.width()}×{pm.height()} px | {format_size(len(raw))}"
        )
        self._render()

    def _set_zoom(self, z: float) -> None:
        self._fit_mode = False
        self._zoom = max(0.1, min(8.0, z))
        self._render()

    def _enable_fit(self) -> None:
        self._fit_mode = True
        self._render()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self._fit_mode and self._pixmap is not None:
            self._render()

    def _render(self) -> None:
        if self._pixmap is None:
            return
        if self._fit_mode:
            target = self.scroll.viewport().size()
            scaled = self._pixmap.scaled(
                max(64, target.width() - 12),
                max(64, target.height() - 12),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self.lbl_image.setPixmap(scaled)
        else:
            w = max(1, int(self._pixmap.width() * self._zoom))
            h = max(1, int(self._pixmap.height() * self._zoom))
            scaled = self._pixmap.scaled(
                w, h, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
            )
            self.lbl_image.setPixmap(scaled)
