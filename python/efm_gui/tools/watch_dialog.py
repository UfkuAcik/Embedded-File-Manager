"""Watch & Auto-Sync control dialog using FolderWatcher."""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFileDialog,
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

from efm_core import FolderWatcher, WatchEvent

from ..worker import DeviceController


class WatchDialog(QDialog):
    """Live local->device folder watcher with debounce, .efmignore, and atomic sync."""

    _event_signal = pyqtSignal(object)

    def __init__(self, controller: DeviceController, default_local: str, default_remote: str, parent=None):
        super().__init__(parent)
        self.controller = controller
        self.setWindowTitle("Watch & Auto-Sync (Live Folder Watcher)")
        self.resize(620, 420)

        root = QVBoxLayout(self)
        form = QFormLayout()

        lrow = QHBoxLayout()
        self.edit_local = QLineEdit(default_local)
        self.btn_browse = QPushButton("Browse...")
        self.btn_browse.clicked.connect(self._browse_local)
        lrow.addWidget(self.edit_local, 1)
        lrow.addWidget(self.btn_browse)

        self.edit_remote = QLineEdit(default_remote)
        self.spin_debounce = QSpinBox()
        self.spin_debounce.setRange(50, 10000)
        self.spin_debounce.setValue(300)
        self.spin_debounce.setSuffix(" ms")

        opts = QHBoxLayout()
        self.chk_initial = QCheckBox("Sync at Startup (--initial-sync)")
        self.chk_delete = QCheckBox("Propagate Deletes (--delete)")
        self.chk_compress = QCheckBox("Compress")
        self.chk_compress.setChecked(True)
        opts.addWidget(self.chk_initial)
        opts.addWidget(self.chk_delete)
        opts.addWidget(self.chk_compress)
        opts.addStretch(1)

        form.addRow("Local Folder:", lrow)
        form.addRow("Remote Folder:", self.edit_remote)
        form.addRow("Debounce:", self.spin_debounce)
        form.addRow("Options:", opts)
        root.addLayout(form)

        self.lbl_status = QLabel("Status: Stopped (.efmignore applied automatically)")
        root.addWidget(self.lbl_status)

        btns = QHBoxLayout()
        self.btn_toggle = QPushButton("Start Watching")
        self.btn_toggle.clicked.connect(self.toggle_watch)
        self.btn_clear = QPushButton("Clear Log")
        self.btn_clear.clicked.connect(lambda: self.event_log.clear())
        self.btn_close = QPushButton("Close")
        self.btn_close.clicked.connect(self.accept)
        btns.addWidget(self.btn_toggle)
        btns.addWidget(self.btn_clear)
        btns.addStretch(1)
        btns.addWidget(self.btn_close)
        root.addLayout(btns)

        self.event_log = QPlainTextEdit()
        self.event_log.setReadOnly(True)
        self.event_log.setMaximumBlockCount(2000)
        root.addWidget(self.event_log, 1)

        self._event_signal.connect(self._on_watch_event)
        self._sync_ui_from_controller()

    def _browse_local(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Select Local Folder to Watch", self.edit_local.text())
        if d:
            self.edit_local.setText(d)

    def _sync_ui_from_controller(self) -> None:
        w = self.controller.folder_watcher
        running = bool(w and w.is_running)
        self.edit_local.setEnabled(not running)
        self.btn_browse.setEnabled(not running)
        self.edit_remote.setEnabled(not running)
        self.spin_debounce.setEnabled(not running)
        self.chk_initial.setEnabled(not running)
        self.chk_delete.setEnabled(not running)
        self.chk_compress.setEnabled(not running)
        if running and w is not None:
            self.btn_toggle.setText("Stop Watching")
            self.lbl_status.setText(
                f"Active ({w.backend_name}): ↑{w.stats['uploads']} | ✕{w.stats['deletes']} | Errors:{w.stats['errors']}"
            )
        else:
            self.btn_toggle.setText("Start Watching")
            self.lbl_status.setText("Status: Stopped (.efmignore applied automatically)")

    def _on_watch_event(self, evt: WatchEvent) -> None:
        ts = datetime.fromtimestamp(evt.timestamp).strftime("%H:%M:%S")
        self.event_log.appendPlainText(f"[{ts}] {evt.action.upper()} | {evt.remote_path} ({evt.detail})")
        self._sync_ui_from_controller()

    def toggle_watch(self) -> None:
        if self.controller.folder_watcher and self.controller.folder_watcher.is_running:
            self.controller.stop_watch()
            self._sync_ui_from_controller()
            return

        cli = self.controller.client()
        if cli is None or not cli.is_connected:
            QMessageBox.warning(self, "Connection Required", "Connect to a device first before starting live watch.")
            return

        local_dir = self.edit_local.text().strip()
        remote_dir = self.edit_remote.text().strip()
        if not local_dir or not remote_dir:
            QMessageBox.warning(self, "Missing Input", "Enter both local and remote folder paths.")
            return

        watcher = FolderWatcher(
            client=cli,
            local_dir=local_dir,
            remote_dir=remote_dir,
            debounce_ms=self.spin_debounce.value(),
            delete_remote=self.chk_delete.isChecked(),
            compress=self.chk_compress.isChecked(),
            initial_sync=self.chk_initial.isChecked(),
            on_event=lambda evt: self._event_signal.emit(evt),
        )
        try:
            watcher.start()
        except Exception as exc:
            QMessageBox.critical(self, "Failed to Start Watcher", str(exc))
            return

        self.controller.folder_watcher = watcher
        self.controller.watch_state_changed.emit(True, f"{local_dir} -> {remote_dir}")
        self.event_log.appendPlainText(f"Watching started ({watcher.backend_name}): {local_dir} -> {remote_dir}")
        self._sync_ui_from_controller()
