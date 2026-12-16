"""OTA Firmware Update Dialog (available when CAP_OTA is advertised)."""

from __future__ import annotations

from typing import Optional

from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..theme import format_size
from ..worker import DeviceController


class OtaDialog(QDialog):
    def __init__(self, controller: DeviceController, remote_bin_path: str, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.controller = controller
        self.remote_bin_path = remote_bin_path

        self.setWindowTitle("Flash Firmware (OTA)")
        self.resize(520, 230)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(f"<b>Target Firmware File:</b> {remote_bin_path}"))
        layout.addWidget(
            QLabel(
                "This operation writes an ESP32 firmware binary directly to the device's OTA partition.\n"
                "If verification succeeds, the device reboots and the Hot-Plug Watchdog reconnects automatically."
            )
        )

        self.chk_reboot = QCheckBox("Automatically reboot device after flashing")
        self.chk_reboot.setChecked(True)
        layout.addWidget(self.chk_reboot)

        self.chk_confirm = QCheckBox("I confirm this is a valid ESP32 .bin firmware image compatible with this board")
        self.chk_confirm.toggled.connect(lambda c: self.btn_flash.setEnabled(c))
        layout.addWidget(self.chk_confirm)

        self.progress = QProgressBar()
        self.progress.setValue(0)
        layout.addWidget(self.progress)

        self.lbl_status = QLabel("Ready")
        layout.addWidget(self.lbl_status)

        btns = QHBoxLayout()
        self.btn_flash = QPushButton("⚡ Start OTA")
        self.btn_flash.setObjectName("DangerBtn")
        self.btn_flash.setEnabled(False)
        self.btn_flash.clicked.connect(self.start_ota)
        self.btn_abort = QPushButton("Cancel")
        self.btn_abort.clicked.connect(self._on_cancel)
        btns.addStretch(1)
        btns.addWidget(self.btn_flash)
        btns.addWidget(self.btn_abort)
        layout.addLayout(btns)

    def start_ota(self) -> None:
        self.btn_flash.setEnabled(False)
        self.chk_confirm.setEnabled(False)
        self.progress.setRange(0, 0)
        self.lbl_status.setText("Writing and verifying OTA...")
        reboot = self.chk_reboot.isChecked()
        self.controller.run_task(
            lambda cli: cli.ota_flash(self.remote_bin_path, reboot=reboot),
            on_success=self._on_done,
            on_error=self._on_error,
        )

    def _on_done(self, result) -> None:
        flashed, rebooting = result
        self.progress.setRange(0, 100)
        self.progress.setValue(100)
        msg = f"OTA Succeeded ({format_size(flashed)} written)." + (" Device is rebooting..." if rebooting else "")
        self.lbl_status.setText(msg)
        QMessageBox.information(self, "OTA Completed", msg)
        self.accept()

    def _on_error(self, exc: Exception) -> None:
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.btn_flash.setEnabled(self.chk_confirm.isChecked())
        self.chk_confirm.setEnabled(True)
        self.lbl_status.setText(f"Error: {exc}")
        QMessageBox.critical(self, "OTA Error", str(exc))

    def _on_cancel(self) -> None:
        self.controller.request_abort_active()
        self.reject()
