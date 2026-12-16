"""Comprehensive unit & fault-recovery tests for Protocol v2 using MockDevice."""

from __future__ import annotations

import hashlib
import os
import threading
import time
import zlib

import pytest

from efm_core import (
    CapFlag,
    EfmAbortedError,
    EfmClient,
    EfmCommandError,
    ErrCode,
    InMemoryTransport,
    MockDevice,
    SyncAction,
    SyncEngine,
    SyncMode,
    compute_local_hash,
)


def _make_client(boot_noise: bytes = b"") -> tuple[MockDevice, InMemoryTransport, EfmClient]:
    dev = MockDevice()
    tr = InMemoryTransport(dev, boot_noise=boot_noise)
    cli = EfmClient(tr, default_timeout=2.0)
    cli.connect()
    return dev, tr, cli


def test_handshake_boot_noise_ping_and_diag():
    noise = b"rst:0x1 (POWERON_RESET)\r\nets Jul 29 2019\r\nREADY_NOISE\x00\xff\xef"
    dev, _tr, cli = _make_client(boot_noise=noise)
    try:
        assert cli.caps is not None
        assert cli.caps.proto_major == 2
        assert CapFlag.PSRAM in cli.caps.caps
        assert CapFlag.COMPRESSION in cli.caps.caps
        assert CapFlag.OTA in cli.caps.caps
        assert "sd0:" in cli.caps.drives
        assert "flash:" in cli.caps.drives

        assert cli.ping(b"HELLO123") == b"HELLO123"
        applied = cli.set_time(1750000000)
        assert applied == 1750000000

        drives = cli.list_drives()
        assert [d.name for d in drives] == ["sd0:", "flash:"]
        info = cli.disk_info("sd0:")
        assert info.mounted and info.fs_type == "FAT32"

        diag = cli.diag_info()
        assert diag.cores == 2
        assert diag.cpu_mhz == 240
        assert diag.psram_total > 0
        assert diag.sd_mounted
    finally:
        cli.close()


def test_special_filenames_and_directory_streaming():
    dev, _tr, cli = _make_client()
    try:
        special_names = [
            "file with spaces.txt",
            "colon:name|pipe.cfg",
            "utf8_café_naïve_test.json",
            "emoji_🚀_log.txt",
        ]
        cli.mkdir("sd0:/special dir")
        for nm in special_names:
            cli.upload_bytes(f"content:{nm}".encode("utf-8"), f"sd0:/special dir/{nm}")

        entries = cli.list_dir("sd0:/special dir")
        got = {e.name for e in entries}
        for nm in special_names:
            assert nm in got
            data = cli.download_bytes(f"sd0:/special dir/{nm}")
            assert data == f"content:{nm}".encode("utf-8")

        # Streaming LIST_DIR across multiple HAS_MORE frames (>250 entries)
        cli.mkdir("sd0:/many")
        for i in range(260):
            dev.put_file(f"sd0:/many/item_{i:04d}_long_filename_padding.txt", b"x")
        many = cli.list_dir("sd0:/many")
        assert len(many) == 260

        # Path traversal must be rejected
        with pytest.raises(EfmCommandError) as exc_info:
            cli.list_dir("sd0:/../../etc")
        assert exc_info.value.code == ErrCode.PERMISSION
    finally:
        cli.close()


def test_sliding_window_compression_and_crc_recovery(tmp_path):
    dev, tr, cli = _make_client()
    try:
        # 1. Highly compressible payload (should compress heavily over wire)
        comp_data = (b"EFM_COMPRESS_TEST_LINE_0123456789ABCDEF\n" * 4000)  # ~160 KB
        l_comp = tmp_path / "comp.txt"
        l_comp.write_bytes(comp_data)

        tr.corrupt_next_tx_crc = 1  # Inject wire CRC corruption on ACK frame
        corrupted_up = {"done": False}

        def corrupt_one_upload_data(wire: bytes) -> bytes:
            if not corrupted_up["done"] and len(wire) >= 12 and wire[3] == 0x21:
                corrupted_up["done"] = True
                arr = bytearray(wire)
                arr[-2] ^= 0xFF
                return bytes(arr)
            return wire

        tr.on_tx_hook = corrupt_one_upload_data
        tp = cli.upload_file(str(l_comp), "sd0:/comp.txt", compress=True)
        assert corrupted_up["done"]
        assert tp.total_bytes == len(comp_data)
        assert tp.compression_ratio < 0.25
        assert dev.get_file("sd0:/comp.txt") == comp_data

        # 2. Incompressible random payload (wire must fall back to raw without expansion)
        rand_data = os.urandom(96 * 1024)
        l_rand = tmp_path / "rand.bin"
        l_rand.write_bytes(rand_data)
        tp_rand = cli.upload_file(str(l_rand), "sd0:/rand.bin", compress=True)
        assert tp_rand.compression_ratio >= 0.99

        # 3. Download with injected CRC error + dropped frame inside sliding window
        dev.corrupt_next_download_chunk_once = True
        dev.drop_next_download_chunk_once = True
        out_rand = tmp_path / "rand_dl.bin"
        tp_dl = cli.download_file("sd0:/rand.bin", str(out_rand), compress=True)
        assert tp_dl.done_bytes == len(rand_data)
        assert out_rand.read_bytes() == rand_data
    finally:
        cli.close()


def test_upload_and_download_resume_and_abort(tmp_path):
    dev, _tr, cli = _make_client()
    try:
        payload = os.urandom(180 * 1024)
        src = tmp_path / "big.bin"
        src.write_bytes(payload)

        # Partial upload seeded at 64 KB -> resume rest
        dev.put_file("sd0:/big.bin", payload[:65536])
        tp = cli.upload_file(str(src), "sd0:/big.bin", resume_offset=65536)
        assert tp.done_bytes == len(payload)
        assert dev.get_file("sd0:/big.bin") == payload

        # Partial download seeded at 50 KB -> resume rest
        dst = tmp_path / "big_dl.bin"
        dst.write_bytes(payload[:50000])
        cli.download_file("sd0:/big.bin", str(dst), resume=True)
        assert dst.read_bytes() == payload

        # Mid-transfer ABORT during upload -> must raise EfmAbortedError and leave channel usable
        abort_ev = threading.Event()

        def on_prog(p):
            if p.done_bytes >= 16384:
                abort_ev.set()

        with pytest.raises(EfmAbortedError):
            cli.upload_file(str(src), "sd0:/aborted.bin", progress_cb=on_prog, abort_event=abort_ev)

        assert cli.ping(b"ALIVE") == b"ALIVE"

        # Mid-transfer ABORT during download -> must leave partial file & keep channel usable
        abort_ev.clear()
        partial_dl = tmp_path / "partial_dl.bin"

        def on_dl_prog(p):
            if p.done_bytes >= 24576:
                abort_ev.set()

        with pytest.raises(EfmAbortedError):
            cli.download_file("sd0:/big.bin", str(partial_dl), progress_cb=on_dl_prog, abort_event=abort_ev)

        assert partial_dl.stat().st_size >= 24576
        # Now finish via resume!
        cli.download_file("sd0:/big.bin", str(partial_dl), resume=True)
        assert partial_dl.read_bytes() == payload
    finally:
        cli.close()


def test_recursive_ops_cross_drive_search_hash_tail_ota_bench_unmount(tmp_path):
    dev, _tr, cli = _make_client()
    try:
        cli.mkdir("sd0:/tree/sub1/sub2", recursive=True)
        sample = b"Log line 1\nLog line 2\n"
        cli.upload_bytes(sample, "sd0:/tree/sub1/app.log")
        cli.upload_bytes(b"cfg=1", "sd0:/tree/sub1/sub2/config.ini")

        # Recursive copy on same drive
        c_bytes, c_items = cli.copy("sd0:/tree", "sd0:/tree_copy")
        assert c_bytes == len(sample) + 5
        assert c_items >= 4

        # Cross-drive move sd0: -> flash:
        cli.rename_move("sd0:/tree_copy", "flash:/moved_tree")
        assert not dev.exists("sd0:/tree_copy")
        assert dev.get_file("flash:/moved_tree/sub1/sub2/config.ini") == b"cfg=1"

        # Search
        matches, trunc = cli.search("flash:/", name_substr="config", ext_filter=".ini")
        assert not trunc
        assert len(matches) == 1
        assert matches[0].path == "flash:/moved_tree/sub1/sub2/config.ini"

        # Hash (CRC32 + SHA256)
        local_f = tmp_path / "app.log"
        local_f.write_bytes(sample)
        assert cli.hash_file("sd0:/tree/sub1/app.log", "crc32").digest_hex == compute_local_hash(str(local_f), "crc32").digest_hex
        assert cli.hash_file("sd0:/tree/sub1/app.log", "sha256").digest_hex == hashlib.sha256(sample).hexdigest()

        # Live tail + truncation detection
        t1 = cli.read_tail("sd0:/tree/sub1/app.log", offset=0)
        assert t1.data == sample and not t1.truncated
        dev.put_file("sd0:/tree/sub1/app.log", sample + b"Log line 3\n")
        t2 = cli.read_tail("sd0:/tree/sub1/app.log", offset=t1.file_size)
        assert t2.data == b"Log line 3\n" and not t2.truncated
        dev.put_file("sd0:/tree/sub1/app.log", b"ROTATED\n")
        t3 = cli.read_tail("sd0:/tree/sub1/app.log", offset=t2.file_size)
        assert t3.truncated and t3.actual_offset == 0 and t3.data == b"ROTATED\n"

        # Recursive delete
        deleted = cli.delete("sd0:/tree", recursive=True)
        assert deleted >= 4
        assert not dev.exists("sd0:/tree")

        # OTA check (reject invalid image, accept valid 0xE9 image)
        cli.upload_bytes(b"BAD!", "sd0:/bad.bin")
        with pytest.raises(EfmCommandError) as exc_info:
            cli.ota_flash("sd0:/bad.bin", reboot=False)
        assert exc_info.value.code == ErrCode.OTA_FAILED

        cli.upload_bytes(b"\xE9" + b"\xAA" * 1024, "sd0:/firmware.bin")
        flashed, rebooting = cli.ota_flash("sd0:/firmware.bin", reboot=True)
        assert flashed == 1025 and rebooting and dev.ota_reboot_count == 1

        # Unmount / Remount
        cli.unmount("sd0:")
        with pytest.raises(EfmCommandError) as exc_info:
            cli.list_dir("sd0:/")
        assert exc_info.value.code == ErrCode.NOT_MOUNTED
        mounted, ctype = cli.remount("sd0:")
        assert mounted and ctype == "SDHC"
        assert cli.list_dir("sd0:/") is not None
    finally:
        cli.close()


def test_sync_engine_push_pull_and_mirror(tmp_path):
    dev, _tr, cli = _make_client()
    try:
        local_dir = tmp_path / "local_sync"
        local_dir.mkdir()
        (local_dir / "a.txt").write_bytes(b"hello a")
        (local_dir / "sub").mkdir()
        (local_dir / "sub" / "b.txt").write_bytes(b"hello b")

        engine = SyncEngine(cli)

        # 1. Push
        items, summary = engine.execute(str(local_dir), "sd0:/sync_dir", mode=SyncMode.PUSH)
        assert summary.uploaded == 2 and not summary.errors
        assert dev.get_file("sd0:/sync_dir/sub/b.txt") == b"hello b"

        # 2. Second scan -> identical
        items2 = engine.scan(str(local_dir), "sd0:/sync_dir", mode=SyncMode.PUSH, verify_hash=True)
        assert all(i.action == SyncAction.IDENTICAL for i in items2)

        # 3. Modify local + add remote extra -> Mirror Push deletes remote extra
        (local_dir / "a.txt").write_bytes(b"hello a_v2!")
        cli.upload_bytes(b"stale remote", "sd0:/sync_dir/extra.txt")
        items3, summary3 = engine.execute(str(local_dir), "sd0:/sync_dir", mode=SyncMode.MIRROR_PUSH, verify_hash=True)
        assert summary3.uploaded == 1 and summary3.deleted == 1
        assert not dev.exists("sd0:/sync_dir/extra.txt")
        assert dev.get_file("sd0:/sync_dir/a.txt") == b"hello a_v2!"

        # 4. Pull into fresh local folder
        pull_dir = tmp_path / "pulled"
        _, summary4 = engine.execute(str(pull_dir), "sd0:/sync_dir", mode=SyncMode.PULL)
        assert summary4.downloaded == 2
        assert (pull_dir / "a.txt").read_bytes() == b"hello a_v2!"
        assert (pull_dir / "sub" / "b.txt").read_bytes() == b"hello b"
    finally:
        cli.close()
