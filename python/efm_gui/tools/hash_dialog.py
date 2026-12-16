"""CRC32 / SHA-256 Integrity Verification Dialog."""

from __future__ import annotations

from typing import Optional

from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from efm_core import CapFlag, compute_local_hash
from ..theme import format_size
from ..worker import DeviceController


class HashDialog(QDialog):
    def __init__(self, controller: DeviceController, remote_path: str, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.controller = controller
        self.remote_path = remote_path
        self._remote_hex = ""

        self.setWindowTitle(f"Integrity Verification (Hash) — {remote_path}")
        self.resize(640, 260)

        layout = QVBoxLayout(self)

        row_top = QHBoxLayout()
        row_top.addWidget(QLabel(f"<b>Device File:</b> {remote_path}"))
        row_top.addStretch(1)
        self.combo_algo = QComboBox()
        self.combo_algo.addItem("CRC32", "crc32")
        caps = controller.capabilities
        if caps and (caps.caps & CapFlag.SHA256):
            self.combo_algo.addItem("SHA-256", "sha256")
        self.btn_calc = QPushButton("Calculate")
        self.btn_calc.setObjectName("PrimaryBtn")
        self.btn_calc.clicked.connect(self.compute_remote)
        row_top.addWidget(QLabel("Algorithm:"))
        row_top.addWidget(self.combo_algo)
        row_top.addWidget(self.btn_calc)
        layout.addLayout(row_top)

        self.edit_remote_hash = QLineEdit()
        self.edit_remote_hash.setReadOnly(True)
        self.edit_remote_hash.setPlaceholderText("Device hash will appear here...")
        layout.addWidget(QLabel("Device Hash:"))
        layout.addWidget(self.edit_remote_hash)

        row_loc = QHBoxLayout()
        self.edit_local_path = QLineEdit()
        self.edit_local_path.setPlaceholderText("Local file to compare (optional)...")
        btn_pick = QPushButton("Choose Local File...")
        btn_pick.clicked.connect(self._pick_local)
        row_loc.addWidget(self.edit_local_path, 1)
        row_loc.addWidget(btn_pick)
        layout.addLayout(row_loc)

        self.edit_local_hash = QLineEdit()
        self.edit_local_hash.setReadOnly(True)
        self.edit_local_hash.setPlaceholderText("Local file hash...")
        layout.addWidget(self.edit_local_hash)

        self.lbl_verdict = QLabel("Status: Waiting")
        self.lbl_verdict.setStyleSheet("font-size: 15px; font-weight: bold;")
        layout.addWidget(self.lbl_verdict)

        self.compute_remote()

    def _pick_local(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Choose Local File to Compare")
        if path:
            self.edit_local_path.setText(path)
            self._compare_local()

    def compute_remote(self) -> None:
        algo = self.combo_algo.currentData()
        self.btn_calc.setEnabled(False)
        self.lbl_verdict.setText("Status: Computing on device...")
        self.lbl_verdict.setStyleSheet("font-size: 15px; font-weight: bold; color: #dfe1e5;")
        self.controller.run_task(
            lambda cli: cli.hash_file(self.remote_path, algo=algo),
            on_success=self._on_remote_done,
            on_error=self._on_error,
        )

    def _on_remote_done(self, res) -> None:
        self.btn_calc.setEnabled(True)
        self._remote_hex = res.digest_hex
        self.edit_remote_hash.setText(f"{res.digest_hex}  ({format_size(res.file_size)})")
        if self.edit_local_path.text().strip():
            self._compare_local()
        else:
            self.lbl_verdict.setText("Status: Device hash computed")

    def _compare_local(self) -> None:
        lpath = self.edit_local_path.text().strip()
        if not lpath or not self._remote_hex:
            return
        algo = self.combo_algo.currentData()
        try:
            lres = compute_local_hash(lpath, algo=algo)
        except Exception as exc:
            QMessageBox.warning(self, "Local File Error", str(exc))
            return
        self.edit_local_hash.setText(f"{lres.digest_hex}  ({format_size(lres.file_size)})")
        if lres.digest_hex.lower() == self._remote_hex.lower():
            self.lbl_verdict.setText("✅ VERIFIED: PASS (Files match identically)")
            self.lbl_verdict.setStyleSheet("font-size: 15px; font-weight: bold; color: #3fb950;")
        else:
            self.lbl_verdict.setText("❌ VERIFIED: FAIL (Hashes do not match!)")
            self.lbl_verdict.setStyleSheet("font-size: 15px; font-weight: bold; color: #f85149;")

    def _on_error(self, exc: Exception) -> None:
        self.btn_calc.setEnabled(True)
        self.lbl_verdict.setText(f"Error: {exc}")
        self.lbl_verdict.setStyleSheet("font-size: 14px; font-weight: bold; color: #f85149;")
