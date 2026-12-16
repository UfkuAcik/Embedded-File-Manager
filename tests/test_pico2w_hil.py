"""Hardware-in-the-Loop (HIL) suite for Olimex PICO-PC + Raspberry Pi Pico 2 W (RP2350 + SD).

CRITICAL SD & FLASH SAFETY RULE:
- Never formats sd0: or flash:.
- Snapshots existing root entries of both sd0:/ and flash:/ before every test.
- Performs all mutations strictly inside /__efm_test__ and cleans up in finally:.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import tempfile
import threading
import time
import urllib.parse
import zlib
from contextlib import contextmanager
from typing import Iterator

import pytest

from efm_core import (
    CapFlag,
    EfmAbortedError,
    EfmClient,
    EfmCommandError,
    ErrCode,
    FolderWatcher,
    SerialTransport,
    WebDavServer,
    list_serial_ports,
)
from efm_core.protocol import crc32_ieee
from efm_cli.main import main as efm_cli_main


def _resolve_pico_port() -> str | None:
    env_port = os.environ.get("EFM_PICO_PORT") or os.environ.get("EFM_TEST_PORT")
    if env_port:
        return env_port
    candidates = [p for p in list_serial_ports() if p.is_native_usb and p.likely_efm]
    return candidates[0].device if candidates else None


def _root_snapshot(client: EfmClient, drive: str) -> list[tuple[str, bool, int]]:
    return sorted((e.name, e.is_dir, e.size) for e in client.list_dir(f"{drive}/") if e.name != "__efm_test__")


def _cleanup_test_dirs(client: EfmClient) -> None:
    for drv in ("sd0:", "flash:"):
        try:
            entries = [e.name for e in client.list_dir(f"{drv}/")]
            if "__efm_test__" in entries:
                client.delete(f"{drv}/__efm_test__", recursive=True)
        except Exception:
            pass


@contextmanager
def _open_pico(port: str, timeout: float = 6.0) -> Iterator[EfmClient]:
    transport = SerialTransport(
        port,
        baudrate=921600,
        native_usb=True,
        reset_on_connect=False,
        timeout=timeout,
    )
    with EfmClient(transport, default_timeout=timeout) as client:
        yield client


@pytest.fixture(scope="module")
def pico_port() -> str:
    port = _resolve_pico_port()
    if not port:
        pytest.skip("Olimex PICO-PC / Raspberry Pi Pico 2 W Native USB port not detected")
    with _open_pico(port) as c:
        if c.caps is None or "RP2350" not in c.diag_info().arch:
            pytest.skip(f"Port {port} is not running RP2350 Pico 2 W firmware")
    return port


@pytest.fixture
def pico_client(pico_port: str) -> Iterator[EfmClient]:
    with _open_pico(pico_port) as client:
        _cleanup_test_dirs(client)
        sd_before = _root_snapshot(client, "sd0:")
        flash_before = _root_snapshot(client, "flash:")
        client.mkdir("sd0:/__efm_test__", recursive=True)
        client.mkdir("flash:/__efm_test__", recursive=True)
        try:
            yield client
        finally:
            _cleanup_test_dirs(client)
            assert _root_snapshot(client, "sd0:") == sd_before, "sd0: root files changed unexpectedly!"
            assert _root_snapshot(client, "flash:") == flash_before, "flash: root files changed unexpectedly!"


def test_pico2w_native_usb_handshake_and_reconnect_3x(pico_port: str):
    sample = b"\x00\x01\x02EFM-RP2350-CRC32-BIT-EXACT!\xff\xfe\r\n" * 17
    assert crc32_ieee(b"") == (zlib.crc32(b"") & 0xFFFFFFFF)
    assert crc32_ieee(sample) == (zlib.crc32(sample) & 0xFFFFFFFF)

    for cycle in range(3):
        with _open_pico(pico_port) as c:
            caps = c.caps
            assert caps is not None
            assert (caps.proto_major, caps.proto_minor) == (2, 6)
            assert caps.max_payload == 8200
            assert caps.window_size == 4
            assert "RP2350" in c.diag_info().arch or "Pico 2 W" in caps.board_name
            assert caps.drives == ["sd0:", "flash:"]

            # ESP32-only flags must be 0 on Pico 2 W
            for absent in (CapFlag.PSRAM, CapFlag.OTA, CapFlag.DUAL_CORE, CapFlag.SD_MMC, CapFlag.EXFAT):
                assert not (caps.caps & absent), f"Unexpected cap flag set on RP2350: {absent!r}"

            # Core RP2350 capabilities must be advertised
            for expected in (
                CapFlag.LITTLEFS,
                CapFlag.DELTA_SYNC,
                CapFlag.COMPRESSION,
                CapFlag.SHA256,
                CapFlag.NATIVE_USB,
                CapFlag.STREAM_MUX,
                CapFlag.ATOMIC_UPLOAD,
                CapFlag.RTC,
            ):
                assert caps.caps & expected, f"Missing expected cap flag on RP2350: {expected!r}"

            diag = c.diag_info()
            assert diag.arch == "RP2350"
            assert diag.psram_total == 0
            assert diag.psram_free == 0
            assert diag.sd_mounted is True
            assert diag.sd_spi_hz == 20_000_000
            assert diag.flash_fs_type == "LittleFS"

            nonce = f"CYCLE_{cycle}".encode("ascii")
            assert c.ping(nonce) == nonce


def test_pico2w_dual_drive_files_recursive_hash_time_unmount(pico_client: EfmClient):
    c = pico_client

    # 1. SET_TIME synchronization
    now_ts = int(time.time())
    dev_ts = c.set_time(now_ts)
    assert abs(dev_ts - now_ts) <= 5

    # 2. Special filenames + 0-byte files + compression on BOTH sd0: and flash:
    sd_special = "sd0:/__efm_test__/a b c d t\u00fcrk\u00e7e (1).txt"
    flash_special = "flash:/__efm_test__/a b:c|d t\u00fcrk\u00e7e (1).txt"
    payload = ("Olimex PICO-PC RP2350 Dual-Drive Verification\n" * 600).encode("utf-8")

    c.upload_bytes(payload, sd_special, compress=True, atomic=True)
    assert c.download_bytes(sd_special, compress=True) == payload

    c.upload_bytes(payload, flash_special, compress=True, atomic=True)
    assert c.download_bytes(flash_special, compress=True) == payload

    for drv in ("sd0:", "flash:"):
        empty_path = f"{drv}/__efm_test__/empty_zero.bin"
        c.upload_bytes(b"", empty_path, compress=False, atomic=False)
        assert c.download_bytes(empty_path) == b""

    # 3. Device-side CRC32 and SHA-256 verification
    expected_crc = f"{zlib.crc32(payload) & 0xFFFFFFFF:08x}"
    expected_sha = hashlib.sha256(payload).hexdigest()
    for p in (sd_special, flash_special):
        assert c.hash_file(p, algo="crc32").digest_hex == expected_crc
        assert c.hash_file(p, algo="sha256").digest_hex == expected_sha

    # 4. Deep recursive directory upload_dir, copy, search, delete
    with tempfile.TemporaryDirectory() as td:
        deep_dir = os.path.join(td, "a", "b", "c", "d", "e")
        os.makedirs(deep_dir, exist_ok=True)
        with open(os.path.join(deep_dir, "leaf.txt"), "wb") as f:
            f.write(b"deep-leaf-pico2w")

        c.upload_dir(os.path.join(td, "a"), "sd0:/__efm_test__/deep_a", compress=True, atomic=True)
        c.copy("sd0:/__efm_test__/deep_a", "sd0:/__efm_test__/deep_copy")

        matches, truncated = c.search("sd0:/__efm_test__/deep_copy", name_substr="leaf", ext_filter=".txt")
        assert not truncated
        assert any(m.path.endswith("/b/c/d/e/leaf.txt") for m in matches)
        assert c.download_bytes("sd0:/__efm_test__/deep_copy/b/c/d/e/leaf.txt") == b"deep-leaf-pico2w"

        deleted = c.delete("sd0:/__efm_test__/deep_copy", recursive=True)
        assert deleted >= 5

    # 5. Cross-drive copy sd0: <-> flash:
    cross_blob = os.urandom(24 * 1024)
    c.upload_bytes(cross_blob, "sd0:/__efm_test__/cross.bin", compress=False, atomic=False)
    copied_b, copied_cnt = c.copy("sd0:/__efm_test__/cross.bin", "flash:/__efm_test__/cross_flash.bin")
    assert copied_cnt >= 1 and copied_b == len(cross_blob)
    c.copy("flash:/__efm_test__/cross_flash.bin", "sd0:/__efm_test__/cross_back.bin")
    assert c.download_bytes("sd0:/__efm_test__/cross_back.bin") == cross_blob

    # 6. UNMOUNT / REMOUNT sd0: safety check
    c.unmount("sd0:")
    mounted, card_type = c.remount("sd0:")
    assert mounted is True
    assert card_type in ("SDSC", "SDHC", "SDXC", "SD", "MMC")
    assert c.download_bytes("sd0:/__efm_test__/cross_back.bin") == cross_blob


def test_pico2w_abort_resume_atomic_and_delta_sync(pico_client: EfmClient):
    c = pico_client

    with tempfile.TemporaryDirectory() as td:
        # 1. 512 KB upload ABORT mid-flight -> RESUME -> SHA-256 verification
        big_data = os.urandom(512 * 1024)
        big_local = os.path.join(td, "resume512k.bin")
        with open(big_local, "wb") as f:
            f.write(big_data)

        remote_big = "sd0:/__efm_test__/resume512k.bin"
        abort_evt = threading.Event()

        def _abort_on_progress(tp):
            if tp.done_bytes >= 128 * 1024:
                abort_evt.set()

        with pytest.raises(EfmAbortedError):
            c.upload_file(big_local, remote_big, compress=False, progress_cb=_abort_on_progress, abort_event=abort_evt, atomic=False)

        partial_entries = [e for e in c.list_dir("sd0:/__efm_test__") if e.name == "resume512k.bin"]
        assert partial_entries, "Partial uploaded file missing after ABORT"
        partial_sz = partial_entries[0].size
        assert 0 < partial_sz < len(big_data)

        c.upload_file(big_local, remote_big, resume_offset=partial_sz, compress=False, atomic=False)
        assert c.hash_file(remote_big, algo="sha256").digest_hex == hashlib.sha256(big_data).hexdigest()

        # 2. Atomic write protection on ABORT
        remote_atom = "sd0:/__efm_test__/atomic_guard.txt"
        c.upload_bytes(b"ORIGINAL_SAFE_V1", remote_atom, compress=False, atomic=True)
        bad_local = os.path.join(td, "bad_new.bin")
        with open(bad_local, "wb") as f:
            f.write(os.urandom(192 * 1024))

        abort_atom = threading.Event()

        def _abort_atom_cb(tp):
            if tp.done_bytes >= 32 * 1024:
                abort_atom.set()

        with pytest.raises(EfmAbortedError):
            c.upload_file(bad_local, remote_atom, compress=False, progress_cb=_abort_atom_cb, abort_event=abort_atom, atomic=True)

        assert c.download_bytes(remote_atom) == b"ORIGINAL_SAFE_V1"
        names_now = [e.name for e in c.list_dir("sd0:/__efm_test__")]
        assert not any(n.endswith(".efm.tmp") for n in names_now), f"Dangling tmp file found: {names_now}"

        # 3. 128 KB Block-Based Delta Sync
        delta_base = bytearray(os.urandom(128 * 1024))
        remote_delta = "sd0:/__efm_test__/delta128k.bin"
        c.upload_bytes(bytes(delta_base), remote_delta, compress=False, atomic=True)

        delta_base[8192:12288] = b"D" * 4096
        delta_base[-4096:] = b"Z" * 4096
        delta_local = os.path.join(td, "delta128k_v2.bin")
        with open(delta_local, "wb") as f:
            f.write(delta_base)

        stats = c.delta_push(delta_local, remote_delta, block_size=4096, compress=True)
        print(
            f"\n[PICO2W DELTA 128KB] reused={stats.blocks_reused}/{stats.blocks_total}, "
            f"literal={stats.literal_bytes} B, savings={stats.savings_ratio * 100:.1f}%"
        )
        assert stats.blocks_total == 32
        assert stats.blocks_reused >= 28
        assert stats.savings_ratio > 0.60
        assert c.hash_file(remote_delta, algo="sha256").digest_hex == hashlib.sha256(delta_base).hexdigest()


def test_pico2w_stream_mux_tail_mount_and_watch(pico_client: EfmClient):
    c = pico_client
    received_logs: list[str] = []

    def _on_log(msg):
        received_logs.append(f"{msg.level_name}:{msg.text}")

    c.add_log_listener(_on_log)
    try:
        # 1. Multiplexed live logs + console command during file upload
        c.send_console_input("status")
        mux_data = b"MUX_LOG_STRESS_LINE_" * 6400  # ~128 KB
        c.upload_bytes(mux_data, "sd0:/__efm_test__/mux.bin", compress=False, atomic=True)
        time.sleep(1.3)
        assert c.download_bytes("sd0:/__efm_test__/mux.bin") == mux_data
        assert any("[CONSOLE] status ok" in line for line in received_logs), f"Missing console status in {received_logs}"
        assert any("[APP] tick=" in line for line in received_logs), f"Missing 1Hz tick log in {received_logs}"
        assert any("[HOT-RELOAD]" in line and "mux.bin" in line for line in received_logs), f"Missing hot-reload log in {received_logs}"
    finally:
        c.remove_log_listener(_on_log)

    # 2. read_tail check
    tail_path = "sd0:/__efm_test__/live.log"
    part1 = b"line1\nline2\n"
    part2 = part1 + b"line3\nline4\n"
    c.upload_bytes(part1, tail_path, compress=False, atomic=False)
    t1 = c.read_tail(tail_path, offset=0)
    assert t1.data == part1
    c.upload_bytes(part2, tail_path, compress=False, atomic=False)
    t2 = c.read_tail(tail_path, offset=len(part1))
    assert t2.data == b"line3\nline4\n"

    # 3. WebDAV virtual drive mount CRUD check
    dav = WebDavServer(c, drive="sd0:", host="127.0.0.1", port=0, cache_ttl=2.0)
    dav.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", dav.port, timeout=10.0)
        try:
            conn.request("MKCOL", urllib.parse.quote("/__efm_test__/dav"))
            r_mk = conn.getresponse()
            r_mk.read()
            assert r_mk.status in (200, 201, 204, 405)

            dav_payload = b"Pico 2 W WebDAV Roundtrip Payload\n" * 32
            conn.request("PUT", urllib.parse.quote("/__efm_test__/dav/hello.txt"), body=dav_payload)
            r_put = conn.getresponse()
            r_put.read()
            assert r_put.status in (200, 201, 204)

            conn.request("PROPFIND", urllib.parse.quote("/__efm_test__/dav/"), headers={"Depth": "1"})
            r_prop = conn.getresponse()
            prop_xml = r_prop.read()
            assert r_prop.status == 207
            assert b"hello.txt" in prop_xml

            conn.request("GET", urllib.parse.quote("/__efm_test__/dav/hello.txt"))
            r_get = conn.getresponse()
            assert r_get.status == 200
            assert r_get.read() == dav_payload

            conn.request("DELETE", urllib.parse.quote("/__efm_test__/dav/hello.txt"))
            r_del = conn.getresponse()
            r_del.read()
            assert r_del.status in (200, 204)
        finally:
            conn.close()
    finally:
        dav.stop()

    # 4. FolderWatcher auto-sync check
    with tempfile.TemporaryDirectory() as td:
        w = FolderWatcher(
            c,
            local_dir=td,
            remote_dir="sd0:/__efm_test__/watch_out",
            debounce_ms=100,
            compress=True,
            poll_interval_s=0.06,
        )
        w.start()
        try:
            local_cfg = os.path.join(td, "sensor_cfg.json")
            with open(local_cfg, "wb") as f:
                f.write(b'{"board":"pico2w","rate_hz":100}')

            deadline = time.monotonic() + 8.0
            synced = False
            while time.monotonic() < deadline:
                if w.stats["uploads"] >= 1:
                    try:
                        if c.download_bytes("sd0:/__efm_test__/watch_out/sensor_cfg.json") == b'{"board":"pico2w","rate_hz":100}':
                            synced = True
                            break
                    except EfmCommandError:
                        pass
                time.sleep(0.1)
            assert synced, f"FolderWatcher did not sync file cleanly (stats={w.stats})"
        finally:
            w.stop()


def test_pico2w_graceful_ota_degradation(pico_port: str, monkeypatch, capsys):
    # 1. Direct client RPC returns ERR_UNSUPPORTED without crash
    with _open_pico(pico_port) as c:
        assert c.caps is not None and not (c.caps.caps & CapFlag.OTA)
        with pytest.raises(EfmCommandError) as exc_info:
            c.ota_flash("sd0:/missing_fw.bin", reboot=False)
        assert exc_info.value.code == ErrCode.UNSUPPORTED

    # 2. Standalone CLI ota subcommand fails cleanly with JSON error and exit code 1
    rc = efm_cli_main(["--port", pico_port, "--native-usb", "--json", "ota", "sd0:/missing_fw.bin"])
    out = capsys.readouterr().out.strip()
    assert rc == 1
    err_obj = json.loads(out)
    assert "error" in err_obj
    assert "UNSUPPORTED" in err_obj["error"] or "OTA" in err_obj["error"]

    # 3. PyQt6 MainWindow graceful degradation on CAP_OTA == 0
    pytest.importorskip("PyQt6")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication, QMessageBox
    from efm_gui.main_window import MainWindow
    from efm_gui.worker import ConnectionSpec

    app = QApplication.instance() or QApplication([])
    win = MainWindow()
    win.show()
    try:
        win.controller.connect_device(ConnectionSpec(kind="serial", port=pico_port, baudrate=921600, native_usb=True))
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and not (
            win.controller.is_connected and win.conn_bar.btn_connect.text() == "Disconnect"
        ):
            app.processEvents()
            time.sleep(0.02)
        assert win.controller.is_connected
        assert win.controller.capabilities is not None and not (win.controller.capabilities.caps & CapFlag.OTA)

        notices: list[tuple[str, str]] = []
        monkeypatch.setattr(
            QMessageBox,
            "information",
            lambda _p, title, text, *_a, **_kw: (notices.append((title, text)), QMessageBox.StandardButton.Ok)[1],
        )
        monkeypatch.setattr(
            QMessageBox,
            "warning",
            lambda _p, title, text, *_a, **_kw: (notices.append((title, text)), QMessageBox.StandardButton.Ok)[1],
        )
        dlg = win.open_ota_dialog("sd0:/missing_fw.bin")
        if dlg is not None:
            dlg.close()
        assert notices, "GUI should display a clean unsupported message for CAP_OTA=0"

        win.controller.disconnect_device()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and win.controller.is_connected:
            app.processEvents()
            time.sleep(0.02)
        assert not win.controller.is_connected
    finally:
        win.close()
        app.processEvents()


def test_pico2w_throughput_and_15cycle_soak(pico_client: EfmClient):
    c = pico_client

    with tempfile.TemporaryDirectory() as td:
        # 1. Throughput benchmark: sd0: (256 KB) & flash: LittleFS (64 KB)
        suites = [
            ("sd0:", "sd_comp_256k.bin", b"EFM_RP2350_BENCH_" * (256 * 1024 // 17)),
            ("sd0:", "sd_rand_256k.bin", os.urandom(256 * 1024)),
            ("flash:", "lfs_comp_64k.bin", b"EFM_LFS_BENCH_" * (64 * 1024 // 14)),
            ("flash:", "lfs_rand_64k.bin", os.urandom(64 * 1024)),
        ]
        print("")
        for drv, fname, data in suites:
            lp = os.path.join(td, fname)
            dp = os.path.join(td, "dl_" + fname)
            with open(lp, "wb") as f:
                f.write(data)
            rpath = f"{drv}/__efm_test__/{fname}"
            up = c.upload_file(lp, rpath, compress=True, atomic=False)
            dn = c.download_file(rpath, dp, compress=True)
            with open(dp, "rb") as f:
                assert f.read() == data, f"Data mismatch on {rpath}"
            print(
                f"[PICO2W SPEED] {drv} {fname} ({len(data)//1024} KB): "
                f"up={up.speed_bps/1024.0:.1f} KB/s | dn={dn.speed_bps/1024.0:.1f} KB/s"
            )

        # 2. 15-cycle SRAM leak soak check
        d_start = c.diag_info()
        soak_lp = os.path.join(td, "soak.bin")
        soak_dl = os.path.join(td, "soak_dl.bin")
        for i in range(15):
            blob = (f"SOAK_{i:02d}_".encode("ascii") * 1024) + os.urandom(24 * 1024)
            with open(soak_lp, "wb") as f:
                f.write(blob)
            rp = f"sd0:/__efm_test__/soak_{i}.bin"
            c.upload_file(soak_lp, rp, compress=True, atomic=True)
            assert c.hash_file(rp, algo="sha256").digest_hex == hashlib.sha256(blob).hexdigest()
            c.download_file(rp, soak_dl, compress=True)
            with open(soak_dl, "rb") as f:
                assert f.read() == blob
            c.delete(rp, recursive=False)
        d_end = c.diag_info()

        heap_drop = d_start.heap_free - d_end.heap_free
        print(
            f"[PICO2W 15-CYCLE SOAK] free_heap: {d_start.heap_free} -> {d_end.heap_free} "
            f"(drop={heap_drop} B)"
        )
        assert heap_drop <= 4096, f"Potential RP2350 SRAM leak detected: drop={heap_drop} B"
