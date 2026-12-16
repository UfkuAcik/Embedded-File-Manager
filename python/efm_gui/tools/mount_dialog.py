"""Mount as Drive dialog (WebDAV virtual drive + Windows net use + optional FUSE)."""

from __future__ import annotations

import sys
from typing import Optional

from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
)

from efm_core import FuseDriveServer, WebDavServer, is_fuse_available

from ..worker import DeviceController


class MountDialog(QDialog):
    """Mount sd0: or flash: as a local WebDAV (or FUSE) virtual drive."""

    def __init__(self, controller: DeviceController, default_drive: str = "sd0:", parent=None):
        super().__init__(parent)
        self.controller = controller
        self.setWindowTitle("Mount as Drive (Virtual Disk)")
        self.resize(560, 360)

        root = QVBoxLayout(self)
        form = QFormLayout()

        self.combo_drive = QComboBox()
        drives = (controller.capabilities.drives if controller.capabilities and controller.capabilities.drives else ["sd0:", "flash:"])
        self.combo_drive.addItems(drives)
        idx = self.combo_drive.findText(default_drive)
        if idx >= 0:
            self.combo_drive.setCurrentIndex(idx)

        self.combo_backend = QComboBox()
        self.combo_backend.addItem("WebDAV (Recommended - No Extra Driver Required)", "webdav")
        fuse_label = "FUSE / WinFsp (Installed)" if is_fuse_available() else "FUSE / WinFsp (Not Installed)"
        self.combo_backend.addItem(fuse_label, "fuse")

        self.spin_port = QSpinBox()
        self.spin_port.setRange(0, 65535)
        self.spin_port.setValue(8088)

        self.spin_ttl = QDoubleSpinBox()
        self.spin_ttl.setRange(0.0, 120.0)
        self.spin_ttl.setValue(5.0)
        self.spin_ttl.setSuffix(" s")

        self.edit_mount_point = QLineEdit("Z:" if sys.platform == "win32" else "/mnt/efm")

        form.addRow("Drive:", self.combo_drive)
        form.addRow("Backend:", self.combo_backend)
        form.addRow("WebDAV Port:", self.spin_port)
        form.addRow("Cache TTL:", self.spin_ttl)
        form.addRow("Mount Point:", self.edit_mount_point)
        root.addLayout(form)

        self.lbl_status = QLabel("Status: Stopped")
        self.lbl_status.setObjectName("statusBadge")
        root.addWidget(self.lbl_status)

        btns = QHBoxLayout()
        self.btn_toggle = QPushButton("Start Virtual Drive")
        self.btn_toggle.clicked.connect(self.toggle_mount)
        self.btn_win_mount = QPushButton("Map Windows Drive (net use)")
        self.btn_win_mount.setVisible(sys.platform == "win32")
        self.btn_win_mount.clicked.connect(self.mount_windows_letter)
        self.btn_close = QPushButton("Close")
        self.btn_close.clicked.connect(self.accept)
        btns.addWidget(self.btn_toggle)
        btns.addWidget(self.btn_win_mount)
        btns.addStretch(1)
        btns.addWidget(self.btn_close)
        root.addLayout(btns)

        self.txt_info = QPlainTextEdit()
        self.txt_info.setReadOnly(True)
        self.txt_info.setPlaceholderText("OS mount commands will appear here once the server starts.")
        root.addWidget(self.txt_info, 1)

        self._sync_ui_from_controller()

    def _sync_ui_from_controller(self) -> None:
        srv = self.controller.mount_server
        running = bool(srv and srv.is_running)
        self.combo_drive.setEnabled(not running)
        self.combo_backend.setEnabled(not running)
        self.spin_port.setEnabled(not running)
        self.spin_ttl.setEnabled(not running)
        self.btn_win_mount.setEnabled(running and isinstance(srv, WebDavServer))
        if running:
            self.btn_toggle.setText("Stop Virtual Drive")
            if isinstance(srv, WebDavServer):
                self.lbl_status.setText(f"Status: Active ({srv.drive} -> {srv.url})")
                self.txt_info.setPlainText(srv.mount_instructions(self.edit_mount_point.text().strip() or None))
            else:
                self.lbl_status.setText(f"Status: FUSE Active ({srv.mount_point})")
                self.txt_info.setPlainText(f"FUSE mount active at {srv.mount_point}")
        else:
            self.btn_toggle.setText("Start Virtual Drive")
            self.lbl_status.setText("Status: Stopped")

    def toggle_mount(self) -> None:
        if self.controller.mount_server and self.controller.mount_server.is_running:
            self.controller.stop_mount()
            self._sync_ui_from_controller()
            return

        cli = self.controller.client()
        if cli is None or not cli.is_connected:
            QMessageBox.warning(self, "Connection Required", "Connect to a device first to mount a virtual drive.")
            return

        drv = self.combo_drive.currentText()
        backend = self.combo_backend.currentData()
        ttl = self.spin_ttl.value()
        mp = self.edit_mount_point.text().strip()

        if backend == "fuse":
            if not is_fuse_available():
                QMessageBox.information(
                    self,
                    "FUSE Not Installed",
                    "'refuse'/'fusepy' (and WinFsp on Windows) is not installed. "
                    "Starting the driverless WebDAV backend automatically instead.",
                )
            else:
                try:
                    fsrv = FuseDriveServer(cli, drive=drv, mount_point=mp or "Z:", cache_ttl=ttl)
                    fsrv.start()
                    self.controller.mount_server = fsrv
                    self.controller.mount_state_changed.emit(True, f"{drv} @ {mp}")
                    self._sync_ui_from_controller()
                    return
                except Exception as exc:
                    QMessageBox.warning(self, "FUSE Error", str(exc))
                    return

        srv = WebDavServer(
            cli,
            drive=drv,
            host="127.0.0.1",
            port=self.spin_port.value(),
            cache_ttl=ttl,
        )
        try:
            url = srv.start()
        except Exception as exc:
            QMessageBox.critical(self, "WebDAV Error", str(exc))
            return

        self.controller.mount_server = srv
        self.controller.mount_state_changed.emit(True, f"{drv} @ {url}")
        self._sync_ui_from_controller()

    def mount_windows_letter(self) -> None:
        srv = self.controller.mount_server
        if not isinstance(srv, WebDavServer):
            return
        letter = self.edit_mount_point.text().strip() or "Z:"
        ok, msg = srv.mount_windows(letter)
        if ok:
            self.controller.mount_windows_letter = letter
            self.txt_info.appendPlainText(f"\n[OK] {msg}")
        else:
            QMessageBox.warning(self, "Windows Mount Warning", msg)
