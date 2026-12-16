"""`efm` CLI entry point for automation, Makefiles, CI/CD, and interactive terminal control."""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from datetime import datetime
from typing import Any, Optional

from efm_core import (
    BluetoothTransport,
    CapFlag,
    EfmClient,
    EfmCommandError,
    EfmError,
    ErrCode,
    FolderWatcher,
    FuseDriveServer,
    InMemoryTransport,
    LOG_CHAN_ESP_IDF,
    LOG_CHAN_RAW_UART,
    LogMessage,
    MockDevice,
    SerialTransport,
    SyncEngine,
    SyncMode,
    TCPTransport,
    TransferProgress,
    WatchEvent,
    WebDavServer,
    compute_local_hash,
    discover_ble_devices,
    discover_mdns_devices,
    is_fuse_available,
    list_serial_ports,
)


def _fmt_size(n: int) -> str:
    val = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0:
            return f"{int(val)} B" if unit == "B" else f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{val:.2f} PB"


def _resolve_path(path: str, default_drive: str) -> str:
    p = path.strip()
    if p.lower().startswith("sd0:") or p.lower().startswith("flash:"):
        return p
    drv = default_drive if default_drive.endswith(":") else f"{default_drive}:"
    if not p.startswith("/"):
        p = "/" + p
    return f"{drv}{p}"


def _make_progress_printer(label: str, json_mode: bool):
    if json_mode:
        return None
    last_print = [0.0]
    finished = [False]

    def _cb(tp: TransferProgress) -> None:
        if finished[0]:
            return
        now = time.monotonic()
        done = tp.done_bytes
        tot = max(1, tp.total_bytes)
        if done < tot and now - last_print[0] < 0.1:
            return
        last_print[0] = now
        pct = min(100.0, (done / tot) * 100.0)
        bar_w = 24
        filled = int((pct / 100.0) * bar_w)
        bar = "#" * filled + "-" * (bar_w - filled)
        spd = _fmt_size(int(tp.speed_bps)) + "/s"
        ratio_s = f" ratio={tp.compression_ratio:.2f}" if tp.raw_bytes > 0 and tp.compression_ratio < 0.99 else ""
        sys.stderr.write(f"\r{label}: [{bar}] {pct:5.1f}% ({_fmt_size(done)}/{_fmt_size(tp.total_bytes)}) {spd}{ratio_s}")
        if done >= tot:
            finished[0] = True
            sys.stderr.write("\n")
        sys.stderr.flush()

    return _cb


def _build_client(args: argparse.Namespace) -> EfmClient:
    if args.mock:
        dev = MockDevice()
        tr = InMemoryTransport(dev, timeout=args.timeout)
    elif args.host:
        tr = TCPTransport(args.host, port=args.tcp_port, timeout=args.timeout)
    elif args.bt:
        tr = BluetoothTransport(port=args.bt, timeout=args.timeout)
    elif args.ble:
        tr = BluetoothTransport(ble_address=args.ble, timeout=args.timeout)
    else:
        port = args.port
        if not port:
            candidates = [p for p in list_serial_ports() if p.likely_efm]
            if not candidates:
                raise EfmError("No serial device found; pass --port, --host, --bt, --ble, or --mock")
            port = candidates[0].device
        tr = SerialTransport(
            port,
            baudrate=args.baud,
            native_usb=args.native_usb,
            reset_on_connect=False,
            timeout=args.timeout,
        )
    cli = EfmClient(tr, default_timeout=args.timeout)
    cli.connect()
    return cli


def _out_json(obj: Any) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def cmd_discover(args: argparse.Namespace) -> int:
    serials = list_serial_ports()
    mdns = discover_mdns_devices(timeout=1.2)
    ble = discover_ble_devices(timeout=2.0)

    if args.json:
        _out_json(
            {
                "serial": [p.__dict__ for p in serials],
                "mdns": [d.__dict__ for d in mdns],
                "ble": [b.__dict__ for b in ble],
            }
        )
        return 0

    print("=== Serial Ports ===")
    if not serials:
        print("  (none)")
    for p in serials:
        tags = []
        if p.likely_efm:
            tags.append("EFM-candidate")
        if p.is_native_usb:
            tags.append("NativeUSB")
        if p.is_bluetooth:
            tags.append("Bluetooth")
        tag_s = f" [{', '.join(tags)}]" if tags else ""
        print(f"  {p.device:8s} - {p.description}{tag_s}")

    print("\n=== Wi-Fi TCP (mDNS _efm._tcp) ===")
    if not mdns:
        print("  (none)")
    for d in mdns:
        print(f"  {d.name} -> {d.host}:{d.port} (board={d.board}, drives={d.drives})")

    print("\n=== Bluetooth LE (NUS) ===")
    if not ble:
        print("  (none or bleak not installed)")
    for b in ble:
        print(f"  {b.name} [{b.address}] RSSI={b.rssi}")
    return 0


def cmd_info(client: EfmClient, args: argparse.Namespace) -> int:
    caps = client.caps
    diag = client.diag_info()
    drives = client.list_drives()
    if args.json:
        _out_json(
            {
                "board": caps.board_name if caps else "",
                "firmware": caps.firmware_version if caps else "",
                "max_payload": caps.max_payload if caps else 0,
                "window_size": caps.window_size if caps else 0,
                "capabilities": [f.name for f in CapFlag if caps and (caps.caps & f)],
                "diag": diag.__dict__,
                "drives": [d.__dict__ for d in drives],
            }
        )
        return 0

    assert caps is not None
    cap_names = [f.name for f in CapFlag if caps.caps & f]
    print(f"Board:       {caps.board_name} (FW {caps.firmware_version}, Proto {caps.proto_major}.{caps.proto_minor})")
    print(f"Chip / Arch: {diag.chip_model} ({diag.arch}, {diag.cpu_mhz} MHz, {diag.cores} cores)")
    print(f"Memory:      Heap {diag.heap_free}/{diag.heap_total} B | PSRAM {diag.psram_free}/{diag.psram_total} B")
    print(f"Negotiated:  max_payload={caps.max_payload} B, window_size={caps.window_size}")
    print(f"Capabilities:{', '.join(cap_names)}")
    print(f"SD Card:     mounted={diag.sd_mounted}, type={diag.sd_card_type}, fs={diag.sd_fs_type}, SPI={diag.sd_spi_hz/1e6:.1f} MHz")
    print(f"Flash FS:    {diag.flash_fs_type}")
    print(f"Wi-Fi:       connected={diag.wifi_connected}, ip={diag.wifi_ip}")
    print("Drives:")
    for d in drives:
        st = "mounted" if d.mounted else "unmounted"
        print(f"  {d.name:7s} [{d.fs_type:8s}] ({st}) {_fmt_size(d.used_bytes)} / {_fmt_size(d.total_bytes)}")
    return 0


def cmd_ls(client: EfmClient, args: argparse.Namespace) -> int:
    rpath = _resolve_path(args.path, args.drive)
    entries = client.list_dir(rpath)
    entries.sort(key=lambda e: (not e.is_dir, e.name.lower()))
    if args.json:
        _out_json([e.__dict__ for e in entries])
        return 0
    for e in entries:
        dt = datetime.fromtimestamp(e.mtime).strftime("%Y-%m-%d %H:%M") if e.mtime > 0 else "----"
        kind = "<DIR>" if e.is_dir else _fmt_size(e.size)
        print(f"{dt:16s}  {kind:>10s}  {e.name}{'/' if e.is_dir else ''}")
    return 0


def cmd_push(client: EfmClient, args: argparse.Namespace) -> int:
    local = args.local
    remote = _resolve_path(args.remote, args.drive)
    compress = not args.no_compress
    if os.path.isdir(local):
        if not args.recursive:
            raise EfmError(f"'{local}' is a directory; pass -r / --recursive")
        if args.delta:
            raise EfmError("--delta applies to single files; use 'efm sync' for directories")
        files, total_b = client.upload_dir(
            local,
            remote,
            compress=compress,
            progress_cb=(lambda rp, tp: _make_progress_printer(os.path.basename(rp), args.json)(tp))
            if not args.json
            else None,
            atomic=args.atomic,
        )
        if args.json:
            _out_json({"files": files, "bytes": total_b, "remote": remote, "atomic": args.atomic})
        else:
            print(f"Pushed {files} files ({_fmt_size(total_b)}) -> {remote}")
        return 0

    if not os.path.isfile(local):
        raise FileNotFoundError(local)

    if args.delta:
        stats = client.delta_push(
            local,
            remote,
            block_size=args.block_size,
            compress=compress,
            progress_cb=_make_progress_printer(os.path.basename(local), args.json),
        )
        if args.json:
            _out_json(
                {
                    "local": local,
                    "remote": remote,
                    "total_bytes": stats.total_bytes,
                    "copied_bytes": stats.copied_bytes,
                    "literal_bytes": stats.literal_bytes,
                    "wire_bytes": stats.wire_bytes,
                    "blocks_reused": stats.blocks_reused,
                    "blocks_total": stats.blocks_total,
                    "savings_percent": round(stats.savings_ratio * 100.0, 2),
                }
            )
        else:
            print(
                f"Delta Push {local} -> {remote}: reused {stats.blocks_reused}/{stats.blocks_total} blocks "
                f"({stats.copied_bytes} B reused, {stats.literal_bytes} B literal, "
                f"{stats.wire_bytes} B wire, {stats.savings_ratio * 100.0:.1f}% saved)"
            )
        return 0

    resume_off = 0
    if args.resume:
        try:
            parent = remote.rsplit("/", 1)[0] or f"{args.drive}/"
            bname = remote.rsplit("/", 1)[-1]
            for e in client.list_dir(parent):
                if e.name == bname and not e.is_dir:
                    resume_off = min(e.size, os.path.getsize(local))
                    break
        except Exception:
            resume_off = 0

    tp = client.upload_file(
        local,
        remote,
        resume_offset=resume_off,
        compress=compress,
        progress_cb=_make_progress_printer(os.path.basename(local), args.json),
        atomic=args.atomic and resume_off == 0,
    )
    if args.json:
        _out_json({"remote": remote, "bytes": tp.total_bytes, "speed_bps": tp.speed_bps, "ratio": tp.compression_ratio})
    return 0


def cmd_pull(client: EfmClient, args: argparse.Namespace) -> int:
    remote = _resolve_path(args.remote, args.drive)
    local = args.local
    compress = not args.no_compress
    if args.recursive:
        files, total_b = client.download_dir(
            remote,
            local,
            compress=compress,
            progress_cb=(lambda rp, tp: _make_progress_printer(os.path.basename(rp), args.json)(tp))
            if not args.json
            else None,
        )
        if args.json:
            _out_json({"files": files, "bytes": total_b, "local": local})
        else:
            print(f"Pulled {files} files ({_fmt_size(total_b)}) -> {local}")
        return 0

    if os.path.isdir(local):
        local = os.path.join(local, remote.rsplit("/", 1)[-1])

    tp = client.download_file(
        remote,
        local,
        resume=args.resume,
        compress=compress,
        progress_cb=_make_progress_printer(os.path.basename(local), args.json),
    )
    if args.json:
        _out_json({"local": local, "bytes": tp.total_bytes, "speed_bps": tp.speed_bps, "ratio": tp.compression_ratio})
    return 0


def cmd_sync(client: EfmClient, args: argparse.Namespace) -> int:
    remote = _resolve_path(args.remote, args.drive)
    mode_map = {
        "push": SyncMode.PUSH,
        "pull": SyncMode.PULL,
        "mirror": SyncMode.MIRROR_PUSH,
        "mirror_push": SyncMode.MIRROR_PUSH,
        "mirror_pull": SyncMode.MIRROR_PULL,
    }
    mode = mode_map[args.mode]
    engine = SyncEngine(client)
    items, summary = engine.execute(
        args.local,
        remote,
        mode=mode,
        verify_hash=args.verify_hash,
        dry_run=args.dry_run,
    )
    if args.json:
        _out_json(
            {
                "dry_run": args.dry_run,
                "items": [{"rel": i.rel_path, "action": i.action.value, "reason": i.reason} for i in items],
                "summary": summary.__dict__,
            }
        )
        return 0

    for it in items:
        print(f"  [{it.action.value:17s}] {it.rel_path} ({it.reason})")
    print(
        f"Sync ({'DRY-RUN' if args.dry_run else mode.value}): "
        f"uploaded={summary.uploaded}, downloaded={summary.downloaded}, "
        f"deleted={summary.deleted}, skipped={summary.skipped}, errors={len(summary.errors)}"
    )
    return 1 if summary.errors else 0


def cmd_rm(client: EfmClient, args: argparse.Namespace) -> int:
    rpath = _resolve_path(args.path, args.drive)
    deleted = client.delete(rpath, recursive=args.recursive)
    if args.json:
        _out_json({"deleted": deleted, "path": rpath})
    else:
        print(f"Deleted {deleted} item(s): {rpath}")
    return 0


def cmd_mkdir(client: EfmClient, args: argparse.Namespace) -> int:
    rpath = _resolve_path(args.path, args.drive)
    client.mkdir(rpath, recursive=not args.no_parents)
    if args.json:
        _out_json({"created": rpath})
    else:
        print(f"Created directory: {rpath}")
    return 0


def cmd_mv(client: EfmClient, args: argparse.Namespace) -> int:
    src = _resolve_path(args.src, args.drive)
    dst = _resolve_path(args.dst, args.drive)
    client.rename_move(src, dst)
    if args.json:
        _out_json({"moved": [src, dst]})
    else:
        print(f"Moved {src} -> {dst}")
    return 0


def cmd_cp(client: EfmClient, args: argparse.Namespace) -> int:
    src = _resolve_path(args.src, args.drive)
    dst = _resolve_path(args.dst, args.drive)
    copied_b, copied_items = client.copy(src, dst)
    if args.json:
        _out_json({"bytes": copied_b, "items": copied_items})
    else:
        print(f"Copied {copied_items} item(s) ({_fmt_size(copied_b)}): {src} -> {dst}")
    return 0


def cmd_search(client: EfmClient, args: argparse.Namespace) -> int:
    root = _resolve_path(args.root, args.drive)
    matches, truncated = client.search(
        root,
        name_substr=args.name or "",
        ext_filter=args.ext or "",
        min_size=args.min_size,
        max_size=args.max_size,
        max_results=args.max_results,
    )
    if args.json:
        _out_json({"truncated": truncated, "matches": [m.__dict__ for m in matches]})
        return 0
    for m in matches:
        kind = "<DIR>" if m.is_dir else _fmt_size(m.size)
        print(f"{kind:>10s}  {m.path}")
    if truncated:
        print("(results truncated)")
    return 0


def cmd_hash(client: EfmClient, args: argparse.Namespace) -> int:
    rpath = _resolve_path(args.path, args.drive)
    res = client.hash_file(rpath, algo=args.algo)
    passed: Optional[bool] = None
    local_hex: Optional[str] = None
    if args.compare:
        local_res = compute_local_hash(args.compare, algo=args.algo)
        local_hex = local_res.digest_hex
        passed = (local_res.digest_hex.lower() == res.digest_hex.lower())

    if args.json:
        _out_json(
            {
                "path": rpath,
                "algo": res.algo,
                "digest": res.digest_hex,
                "size": res.file_size,
                "local_digest": local_hex,
                "match": passed,
            }
        )
    else:
        print(f"{res.algo.upper()} ({rpath}, {_fmt_size(res.file_size)}): {res.digest_hex}")
        if args.compare:
            print(f"LOCAL  ({args.compare}): {local_hex} -> {'PASS' if passed else 'FAIL'}")

    if passed is False:
        return 2
    return 0


def cmd_tail(client: EfmClient, args: argparse.Namespace) -> int:
    rpath = _resolve_path(args.path, args.drive)
    off = args.offset
    try:
        while True:
            tc = client.read_tail(rpath, offset=off)
            if tc.truncated:
                sys.stderr.write("\n[file truncated/rotated — reading from offset 0]\n")
            if tc.data:
                sys.stdout.write(tc.data.decode("utf-8", errors="replace"))
                sys.stdout.flush()
                off = tc.actual_offset + len(tc.data)
            else:
                off = tc.file_size
            if not args.follow:
                break
            time.sleep(args.interval)
    except KeyboardInterrupt:
        pass
    return 0


def cmd_ota(client: EfmClient, args: argparse.Namespace) -> int:
    caps = client.caps
    if caps is not None and not (caps.caps & CapFlag.OTA):
        raise EfmCommandError(
            ErrCode.UNSUPPORTED,
            f"OTA firmware update is not supported on {caps.board_name} (CAP_OTA=0)",
        )
    rpath = _resolve_path(args.path, args.drive)
    last_pct = [-1]

    def _prog(done: int, tot: int) -> None:
        if args.json or tot <= 0:
            return
        pct = int((done / tot) * 100)
        if pct != last_pct[0]:
            last_pct[0] = pct
            sys.stderr.write(f"\rOTA Flashing: {pct:3d}% ({_fmt_size(done)}/{_fmt_size(tot)})")
            if done >= tot:
                sys.stderr.write("\n")
            sys.stderr.flush()

    flashed, rebooting = client.ota_flash(rpath, reboot=not args.no_reboot, progress_cb=_prog)
    if args.json:
        _out_json({"flashed_bytes": flashed, "rebooting": rebooting})
    else:
        print(f"OTA flashed {_fmt_size(flashed)} from {rpath} (rebooting={rebooting})")
    return 0


def cmd_unmount(client: EfmClient, args: argparse.Namespace) -> int:
    drv = args.drive if args.drive.endswith(":") else f"{args.drive}:"
    client.unmount(drv)
    if args.json:
        _out_json({"unmounted": drv})
    else:
        print(f"Unmounted {drv} safely.")
    return 0


def cmd_remount(client: EfmClient, args: argparse.Namespace) -> int:
    drv = args.drive if args.drive.endswith(":") else f"{args.drive}:"
    mounted, card_type = client.remount(drv)
    if args.json:
        _out_json({"drive": drv, "mounted": mounted, "card_type": card_type})
    else:
        print(f"Remounted {drv}: mounted={mounted}, card_type={card_type}")
    return 0


def cmd_monitor(client: EfmClient, args: argparse.Namespace) -> int:
    print_lock = threading.Lock()
    log_fh = open(args.log_file, "a", encoding="utf-8") if args.log_file else None
    stop_evt = threading.Event()

    def _chan_tag(ch: int) -> str:
        if ch == LOG_CHAN_ESP_IDF:
            return "IDF"
        if ch == LOG_CHAN_RAW_UART:
            return "RAW"
        return "APP"

    def _on_log(msg: LogMessage) -> None:
        if args.json:
            line_out = json.dumps(
                {"ts": msg.timestamp, "level": msg.level_name, "channel": _chan_tag(msg.channel), "text": msg.text},
                ensure_ascii=False,
            )
        else:
            ts_s = "" if args.no_timestamps else f"[{datetime.fromtimestamp(msg.timestamp).strftime('%H:%M:%S.%f')[:-3]}] "
            line_out = f"{ts_s}[{_chan_tag(msg.channel)}/{msg.level_name}] {msg.text}"
        with print_lock:
            print(line_out, flush=True)
            if log_fh is not None:
                log_fh.write(line_out + "\n")
                log_fh.flush()

    client.add_log_listener(_on_log)
    if not args.json and client.caps:
        print(f"Monitoring {client.caps.board_name} (type command + Enter, Ctrl+C to stop)...", flush=True)

    stdin_eof = threading.Event()

    def _stdin_worker() -> None:
        try:
            while not stop_evt.is_set():
                line = sys.stdin.readline()
                if line == "":
                    stdin_eof.set()
                    break
                cmd_s = line.rstrip("\r\n")
                if cmd_s:
                    client.send_console_input(cmd_s, wait_ack=False)
        except Exception:
            stdin_eof.set()

    in_thread = threading.Thread(target=_stdin_worker, name="EfmMonitorStdin", daemon=True)
    in_thread.start()

    try:
        is_tty = sys.stdin.isatty()
        while not stop_evt.is_set():
            if not is_tty and stdin_eof.is_set():
                time.sleep(0.35)
                break
            time.sleep(0.1)
    except KeyboardInterrupt:
        pass
    finally:
        stop_evt.set()
        client.remove_log_listener(_on_log)
        if log_fh is not None:
            log_fh.close()
    return 0


def cmd_mount(client: EfmClient, args: argparse.Namespace) -> int:
    drv = args.drive if args.drive.endswith(":") else f"{args.drive}:"
    srv: Any = None
    windows_mounted = False

    if args.backend == "fuse":
        if is_fuse_available():
            if not args.mount_point:
                raise EfmError("--mount-point is required for FUSE backend (e.g. Z: or /mnt/efm)")
            srv = FuseDriveServer(client, drive=drv, mount_point=args.mount_point, cache_ttl=args.cache_ttl)
            mp = srv.start()
            if args.json:
                _out_json({"backend": "fuse", "drive": drv, "mount_point": mp})
            else:
                print(f"FUSE drive mounted for {drv} at {mp} (Ctrl+C to unmount)...")
        else:
            sys.stderr.write(
                "Warning: 'refuse'/'fusepy' (or WinFsp on Windows) is not installed. "
                "Redirecting to built-in WebDAV backend.\n"
            )

    if srv is None:
        srv = WebDavServer(
            client,
            drive=drv,
            host=args.host_bind,
            port=args.port_bind,
            cache_ttl=args.cache_ttl,
        )
        url = srv.start()
        if args.mount_point and sys.platform == "win32":
            ok, msg = srv.mount_windows(args.mount_point)
            windows_mounted = ok
            if not args.json:
                print(msg)
        if args.json:
            _out_json({"backend": srv.backend_name, "drive": drv, "url": url, "windows_mounted": windows_mounted})
        else:
            print(srv.mount_instructions(args.mount_point))
            print("Press Ctrl+C to stop virtual drive server...", flush=True)

    try:
        while True:
            time.sleep(0.25)
    except KeyboardInterrupt:
        pass
    finally:
        if windows_mounted and isinstance(srv, WebDavServer) and args.mount_point:
            srv.unmount_windows(args.mount_point)
        srv.stop()
    return 0


def cmd_watch(client: EfmClient, args: argparse.Namespace) -> int:
    remote_root = _resolve_path(args.remote, args.drive)
    lock = threading.Lock()

    def _on_evt(evt: WatchEvent) -> None:
        with lock:
            if args.json:
                _out_json(
                    {
                        "ts": evt.timestamp,
                        "action": evt.action,
                        "local_path": evt.local_path,
                        "remote_path": evt.remote_path,
                        "detail": evt.detail,
                    }
                )
            else:
                ts_s = datetime.fromtimestamp(evt.timestamp).strftime("%H:%M:%S")
                print(f"[{ts_s}] {evt.action.upper():7s} {evt.local_path} -> {evt.remote_path} ({evt.detail})", flush=True)

    watcher = FolderWatcher(
        client=client,
        local_dir=args.local,
        remote_dir=remote_root,
        debounce_ms=args.debounce,
        delete_remote=args.delete,
        compress=not args.no_compress,
        initial_sync=args.initial_sync,
        on_event=_on_evt,
    )
    watcher.start()
    if not args.json:
        print(
            f"Watching '{os.path.abspath(args.local)}' -> '{remote_root}' "
            f"(backend={watcher.backend_name}, debounce={args.debounce}ms, Ctrl+C to stop)...",
            flush=True,
        )
    try:
        while True:
            time.sleep(0.25)
    except KeyboardInterrupt:
        pass
    finally:
        watcher.stop()
    return 0


def build_parser() -> argparse.ArgumentParser:
    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Machine-readable JSON output")

    p = argparse.ArgumentParser(prog="efm", description="Embedded File Manager CLI")
    p.add_argument("--port", help="Serial COM/tty port")
    p.add_argument("--baud", type=int, default=921600, help="Serial baud rate (default: 921600)")
    p.add_argument("--native-usb", action="store_true", help="Native USB CDC mode (skip DTR/RTS pulse)")
    p.add_argument("--host", help="Wi-Fi TCP hostname or IP address")
    p.add_argument("--tcp-port", type=int, default=8080, help="Wi-Fi TCP port (default: 8080)")
    p.add_argument("--bt", help="Bluetooth SPP serial port")
    p.add_argument("--ble", help="BLE NUS device MAC/UUID address")
    p.add_argument("--mock", action="store_true", help="Use in-memory MockDevice for testing")
    p.add_argument("--drive", default="sd0:", help="Default virtual drive (sd0: or flash:)")
    p.add_argument("--timeout", type=float, default=4.0, help="Protocol timeout seconds")
    p.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("discover", parents=[sub_common], help="Scan Serial, Wi-Fi mDNS, and BLE devices")
    sub.add_parser("info", parents=[sub_common], help="Show capabilities, drives, and hardware diagnostics")

    s_ls = sub.add_parser("ls", parents=[sub_common], help="List directory contents")
    s_ls.add_argument("path", nargs="?", default="/")

    s_push = sub.add_parser("push", parents=[sub_common], help="Upload local file or directory")
    s_push.add_argument("local")
    s_push.add_argument("remote")
    s_push.add_argument("-r", "--recursive", action="store_true")
    s_push.add_argument("--resume", action="store_true")
    s_push.add_argument("--no-compress", action="store_true")
    s_push.add_argument("--atomic", action="store_true", help="Upload to temporary staging file and commit atomically")
    s_push.add_argument("--delta", action="store_true", help="Use block-based delta transfer against existing remote file")
    s_push.add_argument("--block-size", type=int, default=4096, help="Delta block size in bytes (default: 4096)")

    s_pull = sub.add_parser("pull", parents=[sub_common], help="Download remote file or directory")
    s_pull.add_argument("remote")
    s_pull.add_argument("local")
    s_pull.add_argument("-r", "--recursive", action="store_true")
    s_pull.add_argument("--resume", action="store_true")
    s_pull.add_argument("--no-compress", action="store_true")

    s_sync = sub.add_parser("sync", parents=[sub_common], help="Diff & synchronize local and remote directories")
    s_sync.add_argument("local")
    s_sync.add_argument("remote")
    s_sync.add_argument("--mode", choices=["push", "pull", "mirror", "mirror_push", "mirror_pull"], default="push")
    s_sync.add_argument("--verify-hash", action="store_true")
    s_sync.add_argument("--dry-run", action="store_true")

    s_rm = sub.add_parser("rm", parents=[sub_common], help="Delete file or directory")
    s_rm.add_argument("path")
    s_rm.add_argument("-r", "--recursive", action="store_true")

    s_mk = sub.add_parser("mkdir", parents=[sub_common], help="Create directory")
    s_mk.add_argument("path")
    s_mk.add_argument("--no-parents", action="store_true")

    s_mv = sub.add_parser("mv", parents=[sub_common], help="Rename or move file/directory")
    s_mv.add_argument("src")
    s_mv.add_argument("dst")

    s_cp = sub.add_parser("cp", parents=[sub_common], help="Copy file or directory on device (including cross-drive)")
    s_cp.add_argument("src")
    s_cp.add_argument("dst")

    s_srch = sub.add_parser("search", parents=[sub_common], help="Recursive search on device")
    s_srch.add_argument("root", nargs="?", default="/")
    s_srch.add_argument("--name", default="")
    s_srch.add_argument("--ext", default="")
    s_srch.add_argument("--min-size", type=int, default=0)
    s_srch.add_argument("--max-size", type=int, default=0xFFFFFFFFFFFFFFFF)
    s_srch.add_argument("--max-results", type=int, default=0)

    s_hash = sub.add_parser("hash", parents=[sub_common], help="Compute CRC32/SHA-256 on device and optionally compare local file")
    s_hash.add_argument("path")
    s_hash.add_argument("--algo", choices=["crc32", "sha256"], default="crc32")
    s_hash.add_argument("--compare", help="Local file path to compare digest against")

    s_tail = sub.add_parser("tail", parents=[sub_common], help="Read or stream (-f) remote log file")
    s_tail.add_argument("path")
    s_tail.add_argument("-f", "--follow", action="store_true")
    s_tail.add_argument("--offset", type=int, default=0)
    s_tail.add_argument("--interval", type=float, default=0.5)

    s_ota = sub.add_parser("ota", parents=[sub_common], help="Flash firmware .bin from device storage")
    s_ota.add_argument("path")
    s_ota.add_argument("--no-reboot", action="store_true")

    sub.add_parser("unmount", parents=[sub_common], help="Safely unmount SD card")
    sub.add_parser("remount", parents=[sub_common], help="Remount SD card")

    s_mon = sub.add_parser("monitor", parents=[sub_common], help="Interactive multiplexed Serial Monitor + log streamer")
    s_mon.add_argument("--log-file", help="Append received log output to a file")
    s_mon.add_argument("--no-timestamps", action="store_true")

    s_mnt = sub.add_parser("mount", parents=[sub_common], help="Mount device drive as a local WebDAV or FUSE virtual disk")
    s_mnt.add_argument("--drive", default=argparse.SUPPRESS, help="Target drive to mount (e.g. sd0: or flash:)")
    s_mnt.add_argument("--backend", choices=["webdav", "fuse"], default="webdav")
    s_mnt.add_argument("--host", dest="host_bind", default="127.0.0.1", help="WebDAV bind host (default: 127.0.0.1)")
    s_mnt.add_argument("--port", dest="port_bind", type=int, default=8088, help="WebDAV bind port (default: 8088)")
    s_mnt.add_argument("--mount-point", help="Optional OS drive letter / path (e.g. Z: on Windows)")
    s_mnt.add_argument("--cache-ttl", type=float, default=5.0, help="Directory metadata TTL cache seconds")

    s_w = sub.add_parser("watch", parents=[sub_common], help="Watch local directory and atomically auto-sync changes")
    s_w.add_argument("local")
    s_w.add_argument("remote")
    s_w.add_argument("--initial-sync", action="store_true")
    s_w.add_argument("--delete", action="store_true", help="Delete remote files when removed locally")
    s_w.add_argument("--debounce", type=int, default=300, help="Debounce window in milliseconds (default: 300)")
    s_w.add_argument("--no-compress", action="store_true")

    return p


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "discover":
        return cmd_discover(args)

    handlers = {
        "info": cmd_info,
        "ls": cmd_ls,
        "push": cmd_push,
        "pull": cmd_pull,
        "sync": cmd_sync,
        "rm": cmd_rm,
        "mkdir": cmd_mkdir,
        "mv": cmd_mv,
        "cp": cmd_cp,
        "search": cmd_search,
        "hash": cmd_hash,
        "tail": cmd_tail,
        "ota": cmd_ota,
        "unmount": cmd_unmount,
        "remount": cmd_remount,
        "monitor": cmd_monitor,
        "mount": cmd_mount,
        "watch": cmd_watch,
    }

    try:
        with _build_client(args) as client:
            return handlers[args.command](client, args)
    except Exception as exc:
        if args.json:
            _out_json({"error": str(exc)})
        else:
            sys.stderr.write(f"Error: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
