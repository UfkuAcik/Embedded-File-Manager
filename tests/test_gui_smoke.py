"""Offscreen PyQt6 GUI smoke tests covering MainWindow, all 11 core tools, graceful optional deps, and COM5 check."""

from __future__ import annotations

import http.client
import io
import os
import subprocess
import sys
import time
from dataclasses import replace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PIL import Image
from PyQt6.QtCore import QPoint
from PyQt6.QtWidgets import QApplication, QMessageBox

from efm_core import CapFlag, MockDevice, list_serial_ports
from efm_gui.main_window import MainWindow
from efm_gui.theme import DARK_QSS
from efm_gui.worker import ConnectionSpec


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyleSheet(DARK_QSS)
    yield app


def _pump_until(app: QApplication, predicate, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("Timed out waiting for Qt UI condition")


def test_gui_full_mock_workflow_and_all_tools(qapp: QApplication, tmp_path):
    dev = MockDevice()
    dev.put_file("sd0:/logs/app.log", b"BOOT OK\nREADY\n")
    dev.put_file("sd0:/config.json", b'{"baud": 921600}')
    dev.put_file("sd0:/firmware.bin", b"\xE9" + b"\x55" * 1024)
    buf = io.BytesIO()
    Image.new("RGB", (16, 12), color=(255, 64, 32)).save(buf, format="PNG")
    dev.put_file("sd0:/preview.png", buf.getvalue())

    win = MainWindow(mock_device=dev)
    win.show()
    try:
        assert win.windowTitle() == "Embedded File Manager"
        _pump_until(qapp, lambda: win.controller.is_connected and win.remote_pane.tree_list.topLevelItemCount() >= 4)

        # Ensure pruned toolbars/menus are completely gone
        for removed_attr in (
            "act_nvs", "act_part", "act_imager", "act_crash", "act_security",
            "act_fleet", "act_rpc", "act_bus", "act_rtos", "act_blackbox",
            "act_factory", "act_plotter",
        ):
            assert not hasattr(win, removed_attr)

        # Connection bar only has USB Serial, Wi-Fi TCP, Bluetooth
        assert win.conn_bar.combo_kind.count() == 3

        # Dual/Single pane toggle
        assert win.local_pane.isVisible()
        win.set_dual_pane(False)
        assert not win.local_pane.isVisible()
        win.set_dual_pane(True)
        assert win.local_pane.isVisible()

        # Instant filter + both List & Icon views populate cleanly
        win.remote_pane.combo_view.setCurrentIndex(1)  # Icon view
        assert win.remote_pane.file_list.count() >= 4
        win.remote_pane.breadcrumb.show_filter()
        win.remote_pane.breadcrumb._filter_edit.setText("config")
        assert win.remote_pane.file_list.count() == 1
        win.remote_pane.breadcrumb.hide_filter()
        win.remote_pane.combo_view.setCurrentIndex(0)  # Details view

        # Context menu coordinate mapping helper does not raise for either view
        assert win.remote_pane.tree_list.viewport().mapToGlobal(QPoint(5, 5)) is not None
        assert win.remote_pane.file_list.viewport().mapToGlobal(QPoint(5, 5)) is not None

        # Transfer queue upload + clear
        up_file = tmp_path / "queued.txt"
        up_file.write_bytes(b"EFM_QUEUE_DATA_" * 500)
        job = win.controller.enqueue_upload(str(up_file), "sd0:/queued.txt")
        _pump_until(qapp, lambda: win.controller.jobs[job.job_id].status == "Completed")
        assert dev.get_file("sd0:/queued.txt") == up_file.read_bytes()
        win.transfer_dock.clear_finished()
        assert win.transfer_dock.table.rowCount() == 0

        # 1. Text Editor
        ed = win.open_text_editor("sd0:/config.json")
        _pump_until(qapp, lambda: "921600" in ed.editor.toPlainText())
        ed.editor.setPlainText('{"baud": 921600, "v": 2}')
        ed.save_file()
        _pump_until(qapp, lambda: b'"v": 2' in dev.get_file("sd0:/config.json"))
        ed.close()

        # 2. Hex Viewer
        hx = win.open_hex_viewer("sd0:/firmware.bin", file_size=1025)
        _pump_until(qapp, lambda: "E9 55 55" in hx.view.toPlainText())
        hx.close()

        # 3. Image Preview
        img_dlg = win.open_image_preview("sd0:/preview.png")
        _pump_until(qapp, lambda: img_dlg._pixmap is not None)
        assert img_dlg._pixmap.width() == 16 and img_dlg._pixmap.height() == 12
        img_dlg.close()

        # 4. Log Viewer
        log_dlg = win.open_log_viewer("sd0:/logs/app.log")
        _pump_until(qapp, lambda: "BOOT OK" in log_dlg.console.toPlainText())
        log_dlg.close()

        # 5. Search Dialog
        srch = win.open_search_dialog()
        assert srch is not None
        srch.edit_ext.setText(".log")
        srch.start_search()
        _pump_until(qapp, lambda: srch.table.rowCount() == 1)
        srch.close()

        # 6. Diff & Sync Dialog
        sync_loc = tmp_path / "sync_gui"
        sync_loc.mkdir()
        (sync_loc / "new_gui.txt").write_bytes(b"sync_ok")
        ds = win.open_diff_sync_dialog()
        assert ds is not None
        ds.edit_local.setText(str(sync_loc))
        ds.edit_remote.setText("sd0:/synced_gui")
        ds.scan()
        _pump_until(qapp, lambda: ds.btn_sync.isEnabled())
        ds.execute_sync()
        _pump_until(qapp, lambda: dev.exists("sd0:/synced_gui/new_gui.txt"))
        ds.close()

        # 7. Hash Dialog
        hd = win.open_hash_dialog("sd0:/queued.txt")
        _pump_until(qapp, lambda: len(hd._remote_hex) > 0)
        hd.edit_local_path.setText(str(up_file))
        hd._compare_local()
        assert "PASS" in hd.lbl_verdict.text()
        hd.close()

        # 8. Hardware Diagnostics Dialog (benchmark-free)
        dd = win.open_diag_dialog()
        assert dd is not None
        assert not hasattr(dd, "spin_kb") and not hasattr(dd, "btn_bench")
        _pump_until(qapp, lambda: "ESP32" in dd.lbl_mcu.text())
        dd.close()

        # 9. OTA Dialog
        ota = win.open_ota_dialog("sd0:/firmware.bin")
        assert not ota.btn_flash.isEnabled()
        ota.chk_confirm.setChecked(True)
        assert ota.btn_flash.isEnabled()
        ota.close()

        # 10. Serial Monitor Dock (live log capture + level filter + CMD_CONSOLE_IN)
        assert not hasattr(win.serial_monitor_dock, "crash_banner")
        dev.emit_log("BOOT_TRACE_ITEM", level=2, channel=0)
        dev.emit_log("LOW_LEVEL_DBG", level=1, channel=0)
        _pump_until(qapp, lambda: "BOOT_TRACE_ITEM" in win.serial_monitor_dock.console.toPlainText())
        win.serial_monitor_dock.cmd_input.setText("status")
        win.serial_monitor_dock._submit_input()
        _pump_until(qapp, lambda: "[CONSOLE] status ok" in win.serial_monitor_dock.console.toPlainText())
        win.serial_monitor_dock.combo_level.setCurrentText("INFO")
        assert "BOOT_TRACE_ITEM" in win.serial_monitor_dock.console.toPlainText()
        assert "LOW_LEVEL_DBG" not in win.serial_monitor_dock.console.toPlainText()
        win.serial_monitor_dock.combo_level.setCurrentText("All")

        # 11. Mount Dialog (WebDAV virtual drive start/OPTIONS/stop)
        mnt_dlg = win.open_mount_dialog()
        assert mnt_dlg is not None
        mnt_dlg.spin_port.setValue(0)
        mnt_dlg.toggle_mount()
        assert win.controller.mount_server is not None and win.controller.mount_server.is_running
        conn = http.client.HTTPConnection("127.0.0.1", win.controller.mount_server.port, timeout=3.0)
        conn.request("OPTIONS", "/")
        resp = conn.getresponse()
        resp.read()
        conn.close()
        assert resp.status == 200
        mnt_dlg.toggle_mount()
        assert win.controller.mount_server is None
        mnt_dlg.close()

        # 12. Watch Dialog
        wdir = tmp_path / "gui_watch"
        wdir.mkdir()
        wdlg = win.open_watch_dialog()
        assert wdlg is not None
        wdlg.edit_local.setText(str(wdir))
        wdlg.edit_remote.setText("sd0:/gui_watched")
        wdlg.spin_debounce.setValue(80)
        wdlg.toggle_watch()
        assert win.controller.folder_watcher is not None and win.controller.folder_watcher.is_running
        (wdir / "hot.txt").write_bytes(b"HOT_RELOAD_GUI")
        _pump_until(
            qapp,
            lambda: dev.exists("sd0:/gui_watched/hot.txt") and dev.get_file("sd0:/gui_watched/hot.txt") == b"HOT_RELOAD_GUI",
            timeout_s=4.0,
        )
        wdlg.toggle_watch()
        assert win.controller.folder_watcher is None
        wdlg.close()

        # Disconnect clears BOTH tree_list AND file_list
        win.remote_pane.combo_view.setCurrentIndex(1)
        assert win.remote_pane.file_list.count() > 0
        win.controller.disconnect_device()
        _pump_until(qapp, lambda: not win.controller.is_connected)
        assert win.remote_pane.tree_list.topLevelItemCount() == 0
        assert win.remote_pane.file_list.count() == 0
    finally:
        win.close()


def test_gui_edge_cases_disconnected_caps_and_shutdown(qapp: QApplication, monkeypatch):
    alerts: list[str] = []
    monkeypatch.setattr(QMessageBox, "information", lambda _p, title, text, *_a: alerts.append(f"INFO:{title}") or QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "warning", lambda _p, title, text, *_a: alerts.append(f"WARN:{title}") or QMessageBox.StandardButton.Ok)

    win = MainWindow(mock_device=None)
    win.show()
    try:
        for act in (
            win.act_new_folder,
            win.act_upload_files,
            win.act_upload_dir,
            win.act_search,
            win.act_sync,
            win.act_diag,
            win.act_mount,
            win.act_watch,
        ):
            assert not act.isEnabled(), f"{act.text()} should be disabled while disconnected"

        assert win.open_text_editor("sd0:/a.txt") is None
        assert win.open_hex_viewer("sd0:/a.bin", 10) is None
        assert win.open_image_preview("sd0:/a.png") is None
        assert win.open_log_viewer("sd0:/a.log") is None
        assert win.open_hash_dialog("sd0:/a.bin") is None
        assert win.open_ota_dialog("sd0:/fw.bin") is None
        assert win.open_search_dialog() is None
        assert win.open_diff_sync_dialog() is None
        assert win.open_diag_dialog() is None
        assert win.open_mount_dialog() is None
        assert win.open_watch_dialog() is None
        assert len(alerts) == 11
    finally:
        win.close()

    # Low-capability connected device gating (e.g. RP2040/RP2350 without CAP_OTA)
    dev = MockDevice()
    win2 = MainWindow(mock_device=dev)
    win2.show()
    try:
        _pump_until(qapp, lambda: win2.controller.is_connected and win2.controller.capabilities is not None)
        win2.controller.send_console_input("ping")

        low_caps = replace(win2.controller.capabilities, caps=int(CapFlag.COMPRESSION))
        win2.controller._caps = low_caps
        win2._on_connected(low_caps)
        qapp.processEvents()

        assert win2.act_new_folder.isEnabled()
        assert win2.act_diag.isEnabled()

        alerts.clear()
        assert win2.open_ota_dialog("sd0:/fw.bin") is None
        assert any(a.startswith("WARN:") for a in alerts)
    finally:
        win2.close()


def test_missing_optional_dependencies_graceful(tmp_path):
    """Verify core, CLI, virtual drive, watcher, and GUI work without zeroconf, bleak, wsgidav, refuse, or watchdog."""
    script = """
import importlib, sys
BLOCKED = {"zeroconf", "bleak", "wsgidav", "cheroot", "refuse", "fuse", "fusepy", "watchdog"}
class Blocker:
    def find_spec(self, fullname, path, target=None):
        if fullname.split(".")[0] in BLOCKED:
            raise ImportError(f"Simulated missing optional dep: {fullname}")
        return None
sys.meta_path.insert(0, Blocker())

import efm_core
from efm_core import MockDevice, InMemoryTransport, EfmClient, WebDavServer, FolderWatcher, discover_mdns_devices, discover_ble_devices, is_fuse_available
assert discover_mdns_devices(timeout=0.1) == []
assert discover_ble_devices(timeout=0.1) == []
assert is_fuse_available() is False

dev = MockDevice()
cli = EfmClient(InMemoryTransport(dev))
cli.connect()
srv = WebDavServer(cli, drive="sd0:", port=0, prefer_wsgidav=True)
srv.start()
assert srv.backend_name == "builtin-webdav"
srv.stop()
cli.close()

w = FolderWatcher(None, local_dir=".", remote_dir="sd0:/w")
assert w.backend_name == "polling"

cli_mod = importlib.import_module("efm_cli.main")
p = cli_mod.build_parser()
assert p is not None

from PyQt6.QtWidgets import QApplication
from efm_gui.main_window import MainWindow
app = QApplication([])
win = MainWindow(mock_device=MockDevice())
win.show()
app.processEvents()
win.close()
print("OPTIONAL_DEPS_GRACEFUL_OK")
"""
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    repo_py = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "python"))
    env["PYTHONPATH"] = repo_py + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=20)
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert "OPTIONAL_DEPS_GRACEFUL_OK" in proc.stdout


def test_gui_live_readonly_hardware_smoke(qapp: QApplication, monkeypatch):
    port = os.environ.get("EFM_TEST_PORT")
    if not port:
        candidates = [p for p in list_serial_ports() if p.likely_efm]
        port = candidates[0].device if candidates else None
    if not port:
        pytest.skip("No live EFM serial port detected")

    win = MainWindow()
    win.show()
    try:
        win.conn_bar.refresh_ports()
        win.controller.connect_device(ConnectionSpec(kind="serial", port=port, baudrate=921600))
        _pump_until(qapp, lambda: win.controller.is_connected and win.conn_bar.btn_connect.text() == "Disconnect", timeout_s=8.0)

        dd = win.open_diag_dialog()
        assert dd is not None
        _pump_until(qapp, lambda: any(k in dd.lbl_mcu.text() for k in ("ESP32", "RP2350", "RP2040")), timeout_s=5.0)
        dd.close()

        if win.controller.capabilities is not None and not (win.controller.capabilities.caps & CapFlag.OTA):
            ota_notices = []
            monkeypatch.setattr(
                QMessageBox,
                "information",
                lambda _p, title, text, *_a, **_kw: (ota_notices.append((title, text)), QMessageBox.StandardButton.Ok)[1],
            )
            monkeypatch.setattr(
                QMessageBox,
                "warning",
                lambda _p, title, text, *_a, **_kw: (ota_notices.append((title, text)), QMessageBox.StandardButton.Ok)[1],
            )
            dlg = win.open_ota_dialog("sd0:/missing_fw.bin")
            if dlg is not None:
                dlg.close()
            assert ota_notices, "Expected non-crashing unsupported notice when CAP_OTA=0"

        win.controller.disconnect_device()
        _pump_until(qapp, lambda: not win.controller.is_connected, timeout_s=5.0)
        assert win.remote_pane.tree_list.topLevelItemCount() == 0
        assert win.remote_pane.file_list.count() == 0
    finally:
        win.close()
