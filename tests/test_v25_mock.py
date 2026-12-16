"""Comprehensive unit tests for v2.5 capabilities (Stream Mux, Atomic Uploads, WebDAV Virtual Drive, Folder Watcher, CLI) on MockDevice."""

from __future__ import annotations

import http.client
import io
import os
import sys
import threading
import time

import pytest

from efm_cli.main import build_parser, main as cli_main
from efm_core import (
    CapFlag,
    EfmAbortedError,
    EfmClient,
    FolderWatcher,
    InMemoryTransport,
    LogMessage,
    MockDevice,
    WatchEvent,
    WebDavServer,
    compute_local_hash,
)


def test_concurrent_log_storm_and_console_input_during_transfer(tmp_path):
    dev = MockDevice()
    tr = InMemoryTransport(dev, timeout=3.0)
    client = EfmClient(tr, default_timeout=3.0)
    logs: list[LogMessage] = []
    log_lock = threading.Lock()
    client.add_log_listener(lambda m: (log_lock.acquire(), logs.append(m), log_lock.release()))

    caps = client.connect()
    try:
        assert caps.proto_major == 2 and caps.proto_minor >= 5
        assert caps.caps & CapFlag.STREAM_MUX
        assert caps.caps & CapFlag.ATOMIC_UPLOAD

        payload = (os.urandom(2048) + b"LOG_STORM_PATTERN_" * 128) * 30  # ~130 KB
        up_path = tmp_path / "storm.bin"
        dl_path = tmp_path / "storm_back.bin"
        up_path.write_bytes(payload)

        stop_storm = threading.Event()

        def _storm_logs() -> None:
            for i in range(150):
                if stop_storm.is_set():
                    break
                dev.emit_log(f"LOG_LINE_{i:04d} sensor={i % 7}", level=2, channel=0)
                if i == 25:
                    client.send_console_input("status")
                elif i == 75:
                    client.send_console_input("echo mid-transfer")
                time.sleep(0.002)

        t = threading.Thread(target=_storm_logs, daemon=True)
        t.start()
        try:
            client.upload_file(str(up_path), "sd0:/storm.bin", compress=True, atomic=True)
            client.download_file("sd0:/storm.bin", str(dl_path), compress=True)
        finally:
            t.join(timeout=3.0)
            stop_storm.set()

        # Drain brief trailing multiplexed logs
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            with log_lock:
                got_lines = {m.text for m in logs}
            if len([s for s in got_lines if s.startswith("LOG_LINE_")]) >= 150 and any(
                "[CONSOLE] echo: mid-transfer" in s for s in got_lines
            ):
                break
            time.sleep(0.02)

        assert dl_path.read_bytes() == payload
        assert compute_local_hash(str(up_path), "sha256").digest_hex == client.hash_file("sd0:/storm.bin", "sha256").digest_hex

        with log_lock:
            texts = [m.text for m in logs]
        for i in range(150):
            assert any(t.startswith(f"LOG_LINE_{i:04d} ") for t in texts), f"Missing multiplexed log {i}"
        assert any("[CONSOLE] status ok" in t for t in texts)
        assert any("[CONSOLE] echo: mid-transfer" in t for t in texts)
    finally:
        client.close()


def test_atomic_upload_commit_and_abort_rollback(tmp_path):
    dev = MockDevice()
    dev.put_file("sd0:/important.cfg", b"ORIGINAL_V1")
    events: list[tuple[str, int]] = []
    dev.on_file_changed = lambda p, ev: events.append((p, ev))

    tr = InMemoryTransport(dev, timeout=2.0)
    with EfmClient(tr, default_timeout=2.0) as client:
        big_file = tmp_path / "new_big.cfg"
        big_file.write_bytes(os.urandom(96 * 1024))
        abort_ev = threading.Event()

        def _abort_mid(_tp):
            abort_ev.set()

        with pytest.raises(EfmAbortedError):
            client.upload_file(
                str(big_file),
                "sd0:/important.cfg",
                compress=False,
                progress_cb=_abort_mid,
                abort_event=abort_ev,
                atomic=True,
            )

        assert dev.get_file("sd0:/important.cfg") == b"ORIGINAL_V1"
        assert not dev.exists("sd0:/.important.cfg.efm.tmp")
        assert events == []

        # Full atomic commit replaces target cleanly and fires event=2
        client.upload_bytes(b"UPDATED_V2", "sd0:/important.cfg", compress=True, atomic=True)
        assert dev.get_file("sd0:/important.cfg") == b"UPDATED_V2"
        assert not dev.exists("sd0:/.important.cfg.efm.tmp")
        assert ("sd0:/important.cfg", 2) in events


def test_webdav_virtual_drive_operations_and_cache_invalidation():
    dev = MockDevice()
    tr = InMemoryTransport(dev, timeout=2.0)
    with EfmClient(tr, default_timeout=2.0) as client:
        srv = WebDavServer(client, drive="sd0:", host="127.0.0.1", port=0, cache_ttl=10.0, prefer_wsgidav=False)
        srv.start()
        try:
            def _req(method: str, path: str, body: bytes | None = None, headers: dict | None = None):
                conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5.0)
                try:
                    conn.request(method, path, body=body, headers=headers or {})
                    resp = conn.getresponse()
                    data = resp.read()
                    return resp.status, dict(resp.getheaders()), data
                finally:
                    conn.close()

            st, hdrs, _ = _req("OPTIONS", "/")
            assert st == 200
            assert "1" in hdrs.get("DAV", "")

            st, _, _ = _req("MKCOL", "/davtest")
            assert st == 201
            assert dev.exists("sd0:/davtest")

            payload = b"0123456789ABCDEF"
            st, _, _ = _req("PUT", "/davtest/hello.txt", body=payload)
            assert st == 201
            assert dev.get_file("sd0:/davtest/hello.txt") == payload

            st, _, xml_body = _req("PROPFIND", "/davtest", headers={"Depth": "1"})
            assert st == 207
            assert b"hello.txt" in xml_body

            # Second PROPFIND within TTL hits cache without querying device
            hits_before = srv.cache.dir_hits
            st, _, xml_body2 = _req("PROPFIND", "/davtest", headers={"Depth": "1"})
            assert st == 207 and b"hello.txt" in xml_body2
            assert srv.cache.dir_hits > hits_before

            st, hdrs, body = _req("HEAD", "/davtest/hello.txt")
            assert st == 200 and body == b""
            assert hdrs.get("Content-Length") == str(len(payload))

            st, _, body = _req("GET", "/davtest/hello.txt")
            assert st == 200 and body == payload
            fhits = srv.cache.file_hits
            st, _, body2 = _req("GET", "/davtest/hello.txt")
            assert st == 200 and body2 == payload
            assert srv.cache.file_hits > fhits

            st, _, part = _req("GET", "/davtest/hello.txt", headers={"Range": "bytes=4-9"})
            assert st == 206 and part == b"456789"

            # MOVE invalidates old cache and renames remotely
            st, _, _ = _req("MOVE", "/davtest/hello.txt", headers={"Destination": f"{srv.url}/davtest/moved.txt"})
            assert st == 201
            assert not dev.exists("sd0:/davtest/hello.txt")
            assert dev.get_file("sd0:/davtest/moved.txt") == payload
            st, _, _ = _req("GET", "/davtest/hello.txt")
            assert st == 404

            # COPY & LOCK/UNLOCK
            st, _, _ = _req("COPY", "/davtest/moved.txt", headers={"Destination": f"{srv.url}/davtest/copied.txt"})
            assert st == 201
            st, hdrs, _ = _req("LOCK", "/davtest/copied.txt")
            assert st == 200 and "Lock-Token" in hdrs
            st, _, _ = _req("UNLOCK", "/davtest/copied.txt", headers={"Lock-Token": hdrs["Lock-Token"]})
            assert st == 204

            # DELETE collection recursively
            st, _, _ = _req("DELETE", "/davtest")
            assert st == 204
            assert not dev.exists("sd0:/davtest")
        finally:
            srv.stop()


def test_folder_watcher_debounce_efmignore_and_delete(tmp_path):
    watch_dir = tmp_path / "proj"
    watch_dir.mkdir()
    (watch_dir / ".efmignore").write_text("*.ign\nignored_dir/\n", encoding="utf-8")
    (watch_dir / "ignored_dir").mkdir()
    (watch_dir / "ignored_dir" / "skip.txt").write_bytes(b"ignore me")
    (watch_dir / "secret.ign").write_bytes(b"secret")

    dev = MockDevice()
    tr = InMemoryTransport(dev, timeout=2.0)
    events: list[WatchEvent] = []
    evt_lock = threading.Lock()

    def _on_evt(e: WatchEvent) -> None:
        with evt_lock:
            events.append(e)

    with EfmClient(tr, default_timeout=2.0) as client:
        watcher = FolderWatcher(
            client,
            str(watch_dir),
            "sd0:/watched",
            debounce_ms=150,
            delete_remote=True,
            compress=True,
            initial_sync=False,
            on_event=_on_evt,
            poll_interval_s=0.05,
        )
        watcher.start()
        try:
            app_file = watch_dir / "app.py"
            for i in range(1, 6):
                app_file.write_bytes(f"version={i}".encode("utf-8"))
                time.sleep(0.015)

            (watch_dir / "ignored_dir" / "new_skip.txt").write_bytes(b"nope")
            (watch_dir / "temp.tmp").write_bytes(b"tmp")

            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                with evt_lock:
                    saw_upload = any(e.action == "upload" and e.remote_path.endswith("/app.py") for e in events)
                if (
                    saw_upload
                    and dev.exists("sd0:/watched/app.py")
                    and dev.get_file("sd0:/watched/app.py") == b"version=5"
                ):
                    break
                time.sleep(0.03)

            assert dev.get_file("sd0:/watched/app.py") == b"version=5"
            assert not dev.exists("sd0:/watched/secret.ign")
            assert not dev.exists("sd0:/watched/ignored_dir/skip.txt")
            assert not dev.exists("sd0:/watched/ignored_dir/new_skip.txt")
            assert not dev.exists("sd0:/watched/temp.tmp")

            # Debounce coalesced rapid edits into 1 upload
            with evt_lock:
                up_count = sum(1 for e in events if e.action == "upload" and e.remote_path.endswith("/app.py"))
            assert up_count == 1

            # Test delete_remote
            app_file.unlink()
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if not dev.exists("sd0:/watched/app.py"):
                    break
                time.sleep(0.03)
            assert not dev.exists("sd0:/watched/app.py")
        finally:
            watcher.stop()


def test_cli_v25_commands_smoke(tmp_path, monkeypatch, capsys):
    f = tmp_path / "cli_up.txt"
    f.write_bytes(b"CLI_ATOMIC_OK")
    rc = cli_main(["--mock", "push", "--atomic", str(f), "sd0:/cli.txt"])
    assert rc == 0

    monkeypatch.setattr(sys, "stdin", io.StringIO("status\nping\n"))
    rc2 = cli_main(["--mock", "monitor", "--no-timestamps"])
    assert rc2 == 0
    captured = capsys.readouterr().out
    assert "[CONSOLE] status ok" in captured
    assert "[CONSOLE] pong" in captured

    parser = build_parser()
    ns = parser.parse_args(["--mock", "mount", "--drive", "flash:", "--port", "8099", "--cache-ttl", "3.0"])
    assert ns.command == "mount" and ns.drive == "flash:" and ns.port_bind == 8099 and ns.cache_ttl == 3.0
