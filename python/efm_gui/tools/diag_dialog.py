"""Hardware Diagnostics Dialog."""

from __future__ import annotations

from typing import Optional

from PyQt6.QtWidgets import (
    QDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from efm_core import CapFlag
from ..theme import format_size
from ..worker import DeviceController


class DiagDialog(QDialog):
    def __init__(self, controller: DeviceController, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.controller = controller
        self.setWindowTitle("Hardware Diagnostics")
        self.resize(620, 400)

        layout = QVBoxLayout(self)

        grp_diag = QGroupBox("MCU, Memory, and Storage Diagnostics")
        form = QFormLayout(grp_diag)
        form.setContentsMargins(10, 12, 10, 10)
        form.setVerticalSpacing(8)
        form.setHorizontalSpacing(14)
        self.lbl_board = QLabel("-")
        self.lbl_mcu = QLabel("-")
        self.lbl_caps = QLabel("-")
        self.lbl_caps.setWordWrap(True)
        self.bar_heap = QProgressBar()
        self.bar_psram = QProgressBar()
        self.lbl_sd = QLabel("-")
        self.lbl_flash = QLabel("-")
        self.lbl_wifi = QLabel("-")
        self.lbl_uptime = QLabel("-")

        form.addRow("Board / FW:", self.lbl_board)
        form.addRow("Arch / Chip:", self.lbl_mcu)
        form.addRow("Capabilities:", self.lbl_caps)
        form.addRow("Free / Total Heap:", self.bar_heap)
        form.addRow("Free / Total PSRAM:", self.bar_psram)
        form.addRow("SD Card:", self.lbl_sd)
        form.addRow("Internal Flash:", self.lbl_flash)
        form.addRow("Wi-Fi:", self.lbl_wifi)
        form.addRow("Uptime:", self.lbl_uptime)
        layout.addWidget(grp_diag)

        btn_row = QHBoxLayout()
        self.btn_refresh = QPushButton("↻ Refresh Diagnostics")
        self.btn_refresh.clicked.connect(self.refresh_diag)
        btn_row.addStretch(1)
        btn_row.addWidget(self.btn_refresh)
        layout.addLayout(btn_row)

        self.refresh_diag()

    def refresh_diag(self) -> None:
        self.btn_refresh.setEnabled(False)
        self.controller.run_task(
            lambda cli: cli.diag_info(),
            on_success=self._on_diag,
            on_error=lambda exc: (
                self.btn_refresh.setEnabled(True),
                QMessageBox.warning(self, "Diagnostics Error", str(exc)),
            ),
        )

    def _on_diag(self, d) -> None:
        self.btn_refresh.setEnabled(True)
        caps = self.controller.capabilities
        if caps:
            self.lbl_board.setText(f"{caps.board_name} (FW {caps.firmware_version})")
            self.lbl_caps.setText(", ".join(f.name for f in CapFlag if caps.caps & f))
        self.lbl_mcu.setText(f"{d.chip_model} ({d.arch}, {d.cpu_mhz} MHz, {d.cores} cores)")

        if d.heap_total > 0:
            used_h = d.heap_total - d.heap_free
            self.bar_heap.setRange(0, d.heap_total)
            self.bar_heap.setValue(used_h)
            self.bar_heap.setFormat(f"Free: {format_size(d.heap_free)} / {format_size(d.heap_total)}")
        else:
            self.bar_heap.setRange(0, 1)
            self.bar_heap.setValue(0)
            self.bar_heap.setFormat("Unknown")

        if d.psram_total > 0:
            used_p = d.psram_total - d.psram_free
            self.bar_psram.setRange(0, d.psram_total)
            self.bar_psram.setValue(used_p)
            self.bar_psram.setFormat(f"Free: {format_size(d.psram_free)} / {format_size(d.psram_total)}")
        else:
            self.bar_psram.setRange(0, 1)
            self.bar_psram.setValue(0)
            self.bar_psram.setFormat("None")

        sd_state = "Mounted" if d.sd_mounted else "Absent / Unmounted"
        self.lbl_sd.setText(f"{sd_state} | Type: {d.sd_card_type} | FS: {d.sd_fs_type} | SPI: {d.sd_spi_hz/1e6:.1f} MHz")
        self.lbl_flash.setText(d.flash_fs_type)
        self.lbl_wifi.setText(f"Connected ({d.wifi_ip})" if d.wifi_connected else "Disconnected")
        self.lbl_uptime.setText(f"{d.uptime_ms / 1000.0:.1f} s")
