"""Unified Hardware-in-the-Loop (HIL) end-to-end tests on connected Olimex ESP32-SBC-FabGL.

CRITICAL SAFETY:
- NEVER formats the SD card.
- Snapshots `sd0:/` root directory before and after tests and asserts user files remain untouched.
- Executes ALL write/delete/copy/sync/mount/watch/soak operations strictly inside `sd0:/__efm_test__`
  and `flash:/__efm_test__`, removing ONLY `__efm_test__` in `finally`.
"""

from __future__ import annotations

import hashlib
import http.client
import os
import threading
import time

import pytest

from efm_core import (
    CapFlag,
    EfmAbortedError,
    EfmClient,
    EfmCommandError,
    ErrCode,
    FolderWatcher,
    LogMessage,
    SerialTransport,
    SyncEngine,
    SyncMode,
    WebDavServer,
    compute_local_hash,
    list_serial_ports,
)

TEST_DIR_SD = "sd0:/__efm_test__"
TEST_DIR_FLASH = "flash:/__efm_test__"


def _detect_esp32_port() -> str | None:
    env_port = os.environ.get("EFM_TEST_PORT")
    if env_port:
        return env_port
    for p in list_serial_ports():
        if p.likely_efm:
            return p.device
    return None


@pytest.fixture(scope="module")
def hw_client():
    port = _detect_esp32_port()
    if not port:
        pytest.skip("No physical ESP32 hardware serial port detected (set EFM_TEST_PORT to override)")

    tr = SerialTransport(port, baudrate=921600, native_usb=False, reset_on_connect=False, timeout=5.0)
    cli = EfmClient(tr, default_timeout=5.0)
    cli.connect()

    # Snapshot existing root entries before ANY test runs
    root_before = {e.name: (e.is_dir, e.size) for e in cli.list_dir("sd0:/") if e.name != "__efm_test__"}

    # Clean any stale previous test dir, create fresh isolated sandbox
    for d in (TEST_DIR_SD, TEST_DIR_FLASH):
        try:
            cli.delete(d, recursive=True)
        except EfmCommandError:
            pass
        cli.mkdir(d, recursive=True)

    try:
        yield cli
    finally:
        # Remove ONLY our isolated test folders
        for d in (TEST_DIR_SD, TEST_DIR_FLASH):
            try:
                cli.delete(d, recursive=True)
            except Exception:
                pass
        root_after = {e.name: (e.is_dir, e.size) for e in cli.list_dir("sd0:/")}
        cli.close()
        assert "__efm_test__" not in root_after
        assert root_before == root_after, "User root files on SD card were altered!"


def test_hil_handshake_diag_and_drives(hw_client: EfmClient):
    caps = hw_client.caps
    assert caps is not None
    assert caps.proto_major == 2 and caps.proto_minor == 6
    assert "Olimex" in caps.board_name
    for req_cap in (
        CapFlag.PSRAM,
        CapFlag.DUAL_CORE,
        CapFlag.COMPRESSION,
        CapFlag.LITTLEFS,
        CapFlag.OTA,
        CapFlag.SHA256,
        CapFlag.STREAM_MUX,
        CapFlag.ATOMIC_UPLOAD,
        CapFlag.DELTA_SYNC,
    ):
        assert req_cap in caps.caps

    assert "sd0:" in caps.drives and "flash:" in caps.drives
    assert hw_client.ping(b"HIL_PING") == b"HIL_PING"

    diag = hw_client.diag_info()
    print(f"\n[HIL DIAG] {diag}")
    assert diag.arch == "ESP32"
    assert diag.cores == 2
    assert diag.psram_total > 1_000_000
    assert diag.sd_mounted
    assert diag.sd_fs_type == "FAT32"
    assert diag.flash_fs_type == "LittleFS"

    drives = hw_client.list_drives()
    assert len(drives) == 2
    assert drives[0].name == "sd0:" and drives[0].mounted
    assert drives[1].name == "flash:" and drives[1].mounted


def test_hil_edge_filenames_empty_deep_and_recursive_ops(hw_client: EfmClient, tmp_path):
    # 1. Special characters & UTF-8 on FAT32 SD (avoiding FAT-illegal ':' and '|')
    sd_name = "a b c d t\u00fcrk\u00e7e (1).txt"
    payload = "EFM UTF-8 SD test — \u00e7\u011f\u0131\u00f6\u015f\u00fc!".encode("utf-8")
    hw_client.upload_bytes(payload, f"{TEST_DIR_SD}/{sd_name}")
    assert hw_client.download_bytes(f"{TEST_DIR_SD}/{sd_name}") == payload
    assert any(e.name == sd_name for e in hw_client.list_dir(TEST_DIR_SD))

    # 2. Colons, pipes, spaces, and UTF-8 on LittleFS flash:
    flash_name = "a b:c|d t\u00fcrk\u00e7e (1).txt"
    hw_client.upload_bytes(b"littlefs_special_ok\n", f"{TEST_DIR_FLASH}/{flash_name}")
    assert hw_client.download_bytes(f"{TEST_DIR_FLASH}/{flash_name}") == b"littlefs_special_ok\n"

    # 3. 0-byte empty file on both sd0: and flash:
    hw_client.upload_bytes(b"", f"{TEST_DIR_SD}/zero_byte.bin")
    hw_client.upload_bytes(b"", f"{TEST_DIR_FLASH}/zero_byte.bin")
    assert hw_client.download_bytes(f"{TEST_DIR_SD}/zero_byte.bin") == b""
    assert hw_client.download_bytes(f"{TEST_DIR_FLASH}/zero_byte.bin") == b""

    # 4. Deep nested folders (a/b/c/d/e/leaf.txt), recursive copy, cross-drive copy, search, tail, delete
    deep_dir = f"{TEST_DIR_SD}/a/b/c/d/e"
    hw_client.mkdir(deep_dir, recursive=True)
    leaf_data = b"DEEP_LEAF_LINE_1\n"
    hw_client.upload_bytes(leaf_data, f"{deep_dir}/leaf.txt")
    c_bytes, c_items = hw_client.copy(f"{TEST_DIR_SD}/a", f"{TEST_DIR_SD}/a_copy")
    assert c_bytes == len(leaf_data) and c_items >= 5

    hw_client.copy(f"{deep_dir}/leaf.txt", f"{TEST_DIR_FLASH}/leaf_from_sd.txt")
    assert hw_client.download_bytes(f"{TEST_DIR_FLASH}/leaf_from_sd.txt") == leaf_data

    matches, _ = hw_client.search(TEST_DIR_SD, name_substr="leaf", ext_filter=".txt")
    assert any(m.path.endswith("/a/b/c/d/e/leaf.txt") for m in matches)

    t1 = hw_client.read_tail(f"{deep_dir}/leaf.txt", offset=0)
    assert t1.data == leaf_data
    hw_client.upload_bytes(leaf_data + b"DEEP_LEAF_LINE_2\n", f"{deep_dir}/leaf.txt")
    t2 = hw_client.read_tail(f"{deep_dir}/leaf.txt", offset=t1.file_size)
    assert t2.data == b"DEEP_LEAF_LINE_2\n"

    # SyncEngine directory push
    sync_loc = tmp_path / "hil_sync"
    sync_loc.mkdir()
    (sync_loc / "alpha.txt").write_bytes(b"alpha_ok")
    engine = SyncEngine(hw_client)
    _, s_res = engine.execute(str(sync_loc), f"{TEST_DIR_SD}/synced", mode=SyncMode.PUSH)
    assert s_res.uploaded == 1 and not s_res.errors

    hw_client.delete(f"{TEST_DIR_SD}/a_copy", recursive=True)


def test_hil_512kb_abort_resume_atomic_delta_sha256_and_unmount(hw_client: EfmClient, tmp_path):
    # 1. Atomic upload abort leaves prior file untouched & removes .efm.tmp
    original = b"KEEP_ORIGINAL_PRODUCTION_CFG" * 16
    atomic_path = f"{TEST_DIR_SD}/atomic_cfg.bin"
    hw_client.upload_bytes(original, atomic_path, atomic=True)

    abort_up = threading.Event()
    big_tmp = tmp_path / "big_512k.bin"
    big_bytes = os.urandom(512 * 1024)
    big_tmp.write_bytes(big_bytes)

    def _stop_early(tp):
        if tp.done_bytes >= 32768:
            abort_up.set()

    with pytest.raises(EfmAbortedError):
        hw_client.upload_file(str(big_tmp), atomic_path, compress=False, progress_cb=_stop_early, abort_event=abort_up, atomic=True)

    assert hw_client.download_bytes(atomic_path) == original
    assert not any(e.name.endswith(".efm.tmp") for e in hw_client.list_dir(TEST_DIR_SD))

    # 2. Seed partial 128 KB upload, then RESUME to full 512 KB and verify SHA-256
    resume_up_path = f"{TEST_DIR_SD}/big_512k.bin"
    hw_client.upload_bytes(big_bytes[: 128 * 1024], resume_up_path, compress=False, atomic=False)
    tp_res = hw_client.upload_file(str(big_tmp), resume_up_path, resume_offset=128 * 1024, compress=False, atomic=False)
    assert tp_res.done_bytes == len(big_bytes)
    expected_sha = hashlib.sha256(big_bytes).hexdigest()
    assert hw_client.hash_file(resume_up_path, "sha256").digest_hex == expected_sha
    assert hw_client.hash_file(resume_up_path, "crc32").digest_hex == compute_local_hash(str(big_tmp), "crc32").digest_hex

    # 3. 512 KB download ABORT -> RESUME -> SHA-256 check
    abort_dl = threading.Event()
    dl_tmp = tmp_path / "big_512k_dl.bin"

    def _stop_dl(tp):
        if tp.done_bytes >= 98304:
            abort_dl.set()

    with pytest.raises(EfmAbortedError):
        hw_client.download_file(resume_up_path, str(dl_tmp), compress=False, progress_cb=_stop_dl, abort_event=abort_dl)
    assert 98304 <= dl_tmp.stat().st_size < len(big_bytes)
    tp_dl = hw_client.download_file(resume_up_path, str(dl_tmp), resume=True, compress=False)
    print(f"\n[HIL RESUME 512KB DL] remaining speed={tp_dl.speed_bps/1024:.1f} KB/s")
    assert dl_tmp.read_bytes() == big_bytes

    # 4. 128 KB Block Delta Sync (mutate 2 of 32 x 4KB blocks)
    base_128k = bytearray((os.urandom(128 * 1024)))
    delta_remote = f"{TEST_DIR_SD}/delta_128k.bin"
    hw_client.upload_bytes(bytes(base_128k), delta_remote, compress=False, atomic=True)
    mod_128k = bytearray(base_128k)
    mod_128k[2 * 4096 : 3 * 4096] = b"\x3C" * 4096
    mod_128k[19 * 4096 : 20 * 4096] = b"\xA5" * 4096
    delta_loc = tmp_path / "delta_128k.bin"
    delta_loc.write_bytes(mod_128k)
    st = hw_client.delta_push(str(delta_loc), delta_remote, block_size=4096, compress=True)
    print(f"[HIL DELTA 128KB] reused={st.blocks_reused}/{st.blocks_total}, savings={st.savings_ratio*100:.1f}%")
    assert st.blocks_reused == 30 and st.savings_ratio > 0.60
    assert hw_client.hash_file(delta_remote, "sha256").digest_hex == hashlib.sha256(mod_128k).hexdigest()

    # 5. OTA safety check (invalid binary must fail cleanly)
    hw_client.upload_bytes(b"NOT_AN_ESP32_BIN", f"{TEST_DIR_SD}/invalid_ota.bin")
    with pytest.raises(EfmCommandError) as exc_info:
        hw_client.ota_flash(f"{TEST_DIR_SD}/invalid_ota.bin", reboot=False)
    assert exc_info.value.code == ErrCode.OTA_FAILED

    # 6. Safe UNMOUNT & REMOUNT
    hw_client.unmount("sd0:")
    with pytest.raises(EfmCommandError) as exc_info:
        hw_client.list_dir(TEST_DIR_SD)
    assert exc_info.value.code == ErrCode.NOT_MOUNTED
    mounted, card_type = hw_client.remount("sd0:")
    assert mounted and card_type != "NONE"
    assert hw_client.list_dir(TEST_DIR_SD) is not None


def test_hil_concurrent_mux_logs_console_and_transfers(hw_client: EfmClient):
    logs: list[LogMessage] = []
    ev = threading.Event()

    def _on_log(m: LogMessage) -> None:
        logs.append(m)
        if "[CONSOLE] status ok" in m.text:
            ev.set()

    hw_client.add_log_listener(_on_log)
    try:
        # Send interactive console command while concurrently writing SD & Flash files
        hw_client.send_console_input("status", wait_ack=True)
        sd_blob = (b"MUX_STRESS_SD_" * 2048)[:24576]
        fl_blob = b"MUX_STRESS_FLASH_" * 256
        hw_client.upload_bytes(sd_blob, f"{TEST_DIR_SD}/mux_test.bin", compress=True, atomic=True)
        hw_client.upload_bytes(fl_blob, f"{TEST_DIR_FLASH}/mux_test.bin", compress=True, atomic=True)
        assert hw_client.download_bytes(f"{TEST_DIR_SD}/mux_test.bin") == sd_blob
        assert hw_client.download_bytes(f"{TEST_DIR_FLASH}/mux_test.bin") == fl_blob

        deadline = time.monotonic() + 4.0
        while not ev.is_set() and time.monotonic() < deadline:
            time.sleep(0.05)

        joined = "\n".join(m.text for m in logs)
        assert "[CONSOLE] status ok" in joined
        assert "[HOT-RELOAD] File changed:" in joined
    finally:
        hw_client.remove_log_listener(_on_log)


def test_hil_webdav_mount_and_folder_watcher(hw_client: EfmClient, tmp_path):
    # 1. WebDAV mount inside /__efm_test__
    srv = WebDavServer(hw_client, drive="sd0:", host="127.0.0.1", port=0, cache_ttl=3.0)
    srv.start()
    try:
        c = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=6.0)
        c.request("PROPFIND", "/__efm_test__/", headers={"Depth": "1"})
        r_prop = c.getresponse()
        r_prop.read()
        assert r_prop.status in (200, 207)

        payload = b"WEBDAV_HIL_LIVE_BODY\n"
        c.request("PUT", "/__efm_test__/dav_live.txt", body=payload)
        r_put = c.getresponse()
        r_put.read()
        assert r_put.status in (200, 201, 204)

        c.request("GET", "/__efm_test__/dav_live.txt")
        r_get = c.getresponse()
        body = r_get.read()
        assert r_get.status == 200 and body == payload

        c.request("DELETE", "/__efm_test__/dav_live.txt")
        r_del = c.getresponse()
        r_del.read()
        assert r_del.status in (200, 204)
        c.close()
    finally:
        srv.stop()

    # 2. FolderWatcher atomic upload to /__efm_test__/watched
    wdir = tmp_path / "hil_watch"
    wdir.mkdir()
    hw_client.mkdir(f"{TEST_DIR_SD}/watched", recursive=True)
    watcher = FolderWatcher(
        hw_client,
        local_dir=str(wdir),
        remote_dir=f"{TEST_DIR_SD}/watched",
        debounce_ms=120,
        compress=True,
        poll_interval_s=0.08,
    )
    watcher.start()
    try:
        expected = b"WATCHER_LIVE_HIL_OK=true\n"
        (wdir / "live_cfg.ini").write_bytes(expected)
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            try:
                if hw_client.download_bytes(f"{TEST_DIR_SD}/watched/live_cfg.ini") == expected:
                    break
            except Exception:
                pass
            time.sleep(0.15)
        else:
            raise AssertionError("Watcher did not sync live_cfg.ini to hardware within 6s")
    finally:
        watcher.stop()


def test_hil_15_cycle_soak_zero_leak(hw_client: EfmClient):
    hw_client.mkdir(f"{TEST_DIR_SD}/soak", recursive=True)
    warm = b"SOAK_WARMUP_" * 1024
    hw_client.upload_bytes(warm, f"{TEST_DIR_SD}/soak/warm.bin", compress=False, atomic=True)
    hw_client.download_bytes(f"{TEST_DIR_SD}/soak/warm.bin")
    hw_client.delete(f"{TEST_DIR_SD}/soak/warm.bin")

    d0 = hw_client.diag_info()
    for i in range(15):
        blob = os.urandom(32 * 1024)
        rpath = f"{TEST_DIR_SD}/soak/c_{i % 3}.bin"
        hw_client.upload_bytes(blob, rpath, compress=False, atomic=True)
        got = hw_client.download_bytes(rpath, compress=False)
        assert got == blob
        hw_client.delete(rpath)
    d1 = hw_client.diag_info()

    heap_drop = d0.heap_free - d1.heap_free
    psram_drop = d0.psram_free - d1.psram_free
    print(
        f"\n[HIL 15-CYCLE SOAK] heap: {d0.heap_free} -> {d1.heap_free} (drop={heap_drop} B) | "
        f"psram: {d0.psram_free} -> {d1.psram_free} (drop={psram_drop} B)"
    )
    assert heap_drop <= 4096, f"Heap leaked {heap_drop} B over 15 cycles"
    assert psram_drop <= 4096, f"PSRAM leaked {psram_drop} B over 15 cycles"
