"""Full in-memory Protocol v2 device simulator for deterministic unit & GUI testing."""

from __future__ import annotations

import hashlib
import os
import struct
import threading
import time
import zlib
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from .protocol import (
    CapFlag,
    CmdId,
    EfmCrcError,
    ErrCode,
    FLAG_IS_ACK,
    FLAG_IS_NACK,
    FLAG_HAS_MORE,
    Frame,
    FrameStreamParser,
    UPLOAD_FLAG_ATOMIC,
    crc32_ieee,
    encode_frame,
    pack_str16,
    unpack_str16,
)


@dataclass
class _MockNode:
    is_dir: bool
    data: bytearray = field(default_factory=bytearray)
    mtime: int = field(default_factory=lambda: int(time.time()))


class MockDevice:
    """Simulates a dual-drive ESP32-WROVER-E device running EFM Firmware."""

    def __init__(
        self,
        board_name: str = "Mock ESP32-SBC-FabGL",
        max_payload: int = 8200,
        window_size: int = 4,
        sd_total_bytes: int = 16 * 1024 * 1024 * 1024,
        flash_total_bytes: int = 327680,
    ):
        self.board_name = board_name
        self.firmware_version = "5.0.0-mock"
        self.max_payload = max_payload
        self.window_size = window_size
        self.sd_total_bytes = sd_total_bytes
        self.flash_total_bytes = flash_total_bytes
        self.sd_mounted = True
        self.flash_mounted = True
        self.time_offset = 0
        self.ota_reboot_count = 0
        self.last_ota_image: Optional[bytes] = None
        self._lock = threading.RLock()
        self._pending_async: List[Tuple[int, int, bytes]] = []  # (cmd, seq, payload)
        self._log_seq = 1
        self._boot_mono = time.monotonic()
        self.console_inputs: List[str] = []
        self.on_console_input: Optional[Callable[[str], Optional[str]]] = None
        self.on_file_changed: Optional[Callable[[str, int], None]] = None

        # Delta staging
        self._delta_active = False
        self._delta_drv = "sd0:"
        self._delta_rel = "/"
        self._delta_old_data = b""
        self._delta_new_size = 0
        self._delta_crc = 0
        self._delta_stage = bytearray()

        self._drives: Dict[str, Dict[str, _MockNode]] = {
            "sd0:": {"/": _MockNode(is_dir=True)},
            "flash:": {"/": _MockNode(is_dir=True)},
        }

        self._parser = FrameStreamParser(max_payload=65535)
        self._negotiated_max = max_payload
        self._negotiated_win = window_size

        # Upload session
        self._up_active = False
        self._up_atomic = False
        self._up_temp_rel: Optional[str] = None
        self._up_drive = "sd0:"
        self._up_rel = "/"
        self._up_buf = bytearray()
        self._up_expected_off = 0
        self._up_chunk_size = max_payload - 8
        self._up_slots: Dict[int, bytes] = {}

        # Download session
        self._dl_active = False
        self._dl_data = b""
        self._dl_total = 0
        self._dl_base_off = 0
        self._dl_next_off = 0
        self._dl_chunk_size = max_payload - 8
        self._dl_win = window_size
        self._dl_next_seq = 0
        self._dl_compress = True
        self._dl_inflight: Dict[int, Tuple[int, bytes, float, bool]] = {}  # seq -> (off, data, ts, acked)
        self._dl_eof_sent = False

        # Fault-injection counters
        self.corrupt_next_download_chunk_once = False
        self.drop_next_download_chunk_once = False

    # -------------------------------------------------------------------------
    # Direct Virtual FS Manipulation Helpers (for test setup & assertions)
    # -------------------------------------------------------------------------
    def parse_path(self, raw: str) -> Tuple[str, str]:
        s = raw.replace("\\", "/").strip()
        drv = "sd0:"
        if s.lower().startswith("sd0:"):
            drv = "sd0:"
            s = s[4:]
        elif s.lower().startswith("flash:"):
            drv = "flash:"
            s = s[6:]
        if not s:
            s = "/"
        if not s.startswith("/"):
            s = "/" + s
        parts: List[str] = []
        for seg in s.split("/"):
            if not seg or seg == ".":
                continue
            if seg == "..":
                raise PermissionError("Path traversal forbidden")
            parts.append(seg)
        return drv, "/" + "/".join(parts)

    def _is_mounted(self, drv: str) -> bool:
        return self.sd_mounted if drv == "sd0:" else self.flash_mounted

    def _ensure_parents(self, drv: str, rel: str) -> None:
        fs = self._drives[drv]
        parts = [p for p in rel.split("/") if p]
        cur = ""
        for p in parts[:-1]:
            cur += "/" + p
            if cur not in fs:
                fs[cur] = _MockNode(is_dir=True)

    def put_file(self, path: str, content: bytes, mtime: Optional[int] = None) -> None:
        drv, rel = self.parse_path(path)
        self._ensure_parents(drv, rel)
        self._drives[drv][rel] = _MockNode(
            is_dir=False,
            data=bytearray(content),
            mtime=int(time.time()) if mtime is None else int(mtime),
        )

    def get_file(self, path: str) -> bytes:
        drv, rel = self.parse_path(path)
        node = self._drives[drv].get(rel)
        if not node or node.is_dir:
            raise FileNotFoundError(path)
        return bytes(node.data)

    def exists(self, path: str) -> bool:
        drv, rel = self.parse_path(path)
        return rel in self._drives[drv]

    def _used_bytes(self, drv: str) -> int:
        return sum(len(n.data) for n in self._drives[drv].values() if not n.is_dir)

    # -------------------------------------------------------------------------
    # Wire Engine
    # -------------------------------------------------------------------------
    def _nack(self, cmd: int, seq: int, code: ErrCode, msg: str = "") -> bytes:
        payload = bytes([int(code)]) + pack_str16(msg or code.name)
        wire, _, _ = encode_frame(
            cmd,
            seq,
            payload,
            flags=FLAG_IS_NACK,
            compress=False,
        )
        return wire

    def _ack(
        self,
        cmd: int,
        seq: int,
        payload: bytes = b"",
        has_more: bool = False,
        compress: bool = False,
    ) -> bytes:
        fl = FLAG_IS_ACK | (FLAG_HAS_MORE if has_more else 0)
        wire, _, _ = encode_frame(
            cmd,
            seq,
            payload,
            flags=fl,
            compress=compress,
        )
        return wire

    def emit_log(self, text: str, level: int = 2, channel: int = 0) -> None:
        """Enqueue a multiplexed CMD_LOG_TEXT frame from simulated firmware."""
        data = text.encode("utf-8", errors="replace")
        payload = bytes([level & 0xFF, channel & 0xFF]) + data
        with self._lock:
            seq = self._log_seq & 0xFFFF
            self._log_seq += 1
            self._pending_async.append((CmdId.LOG_TEXT, seq, payload))

    def _notify_changed(self, drv: str, rel: str, event: int) -> None:
        if self.on_file_changed is not None:
            try:
                self.on_file_changed(f"{drv}{rel}", event)
            except Exception:
                pass

    def feed_wire_bytes(self, data: bytes) -> List[bytes]:
        with self._lock:
            self._parser.feed(data)
            out: List[bytes] = []
            while True:
                try:
                    frame = self._parser.pop_frame()
                except EfmCrcError as exc:
                    out.append(self._nack(exc.cmd, exc.seq, ErrCode.BAD_CRC, "CRC mismatch"))
                    continue
                if frame is None:
                    break
                out.extend(self._dispatch(frame))
            out.extend(self.tick())
            return out

    def tick(self) -> List[bytes]:
        with self._lock:
            out: List[bytes] = []
            if self._pending_async:
                for acmd, aseq, apayload in self._pending_async:
                    wire, _, _ = encode_frame(
                        acmd,
                        aseq,
                        apayload,
                        flags=0,
                        compress=False,
                    )
                    out.append(wire)
                self._pending_async.clear()
            if not self._dl_active:
                return out
            now = time.monotonic()
            # Resend timed out chunks
            for seq, (off, chunk, ts, acked) in list(self._dl_inflight.items()):
                if not acked and (now - ts) > 0.6:
                    payload = struct.pack("<Q", off) + chunk
                    wire = self._ack(CmdId.DOWNLOAD_DATA, seq, payload, has_more=True, compress=self._dl_compress)
                    out.append(wire)
                    self._dl_inflight[seq] = (off, chunk, now, False)

            # Fill sliding window
            inflight_unacked = sum(1 for v in self._dl_inflight.values() if not v[3])
            while inflight_unacked < self._dl_win and self._dl_next_off < self._dl_total:
                off = self._dl_next_off
                chunk = self._dl_data[off : off + self._dl_chunk_size]
                seq = self._dl_next_seq & 0xFFFF
                self._dl_next_seq += 1
                self._dl_next_off += len(chunk)
                self._dl_inflight[seq] = (off, chunk, now, False)
                inflight_unacked += 1

                if self.drop_next_download_chunk_once:
                    self.drop_next_download_chunk_once = False
                    continue

                payload = struct.pack("<Q", off) + chunk
                wire = self._ack(CmdId.DOWNLOAD_DATA, seq, payload, has_more=True, compress=self._dl_compress)
                if self.corrupt_next_download_chunk_once:
                    self.corrupt_next_download_chunk_once = False
                    arr = bytearray(wire)
                    arr[-1] ^= 0x55
                    wire = bytes(arr)
                out.append(wire)

            if not self._dl_inflight and self._dl_next_off >= self._dl_total and not self._dl_eof_sent:
                self._dl_eof_sent = True
                self._dl_active = False
                out.append(self._ack(CmdId.DOWNLOAD_DATA, self._dl_next_seq & 0xFFFF, struct.pack("<Q", self._dl_total), has_more=False))
            return out

    def _dispatch(self, frame: Frame) -> List[bytes]:
        cmd = frame.cmd
        seq = frame.seq
        p = frame.payload

        if cmd == CmdId.ABORT:
            if self._up_active and self._up_atomic and self._up_temp_rel:
                self._drives.get(self._up_drive, {}).pop(self._up_temp_rel, None)
            self._up_active = False
            self._up_atomic = False
            self._up_temp_rel = None
            self._up_slots.clear()
            self._dl_active = False
            self._dl_inflight.clear()
            self._delta_active = False
            self._delta_stage.clear()
            return [self._ack(CmdId.ABORT, seq)]

        if cmd == CmdId.DOWNLOAD_DATA and self._dl_active:
            off = struct.unpack_from("<Q", p, 0)[0] if len(p) >= 8 else 0
            if frame.is_ack:
                if seq in self._dl_inflight:
                    e = self._dl_inflight[seq]
                    self._dl_inflight[seq] = (e[0], e[1], e[2], True)
                # Reap contiguous acked
                while True:
                    reaped = False
                    for s, (so, ch, _, acked) in list(self._dl_inflight.items()):
                        if acked and so == self._dl_base_off:
                            self._dl_base_off += len(ch)
                            del self._dl_inflight[s]
                            reaped = True
                            break
                    if not reaped:
                        break
            elif frame.is_nack:
                target = None
                for s, (so, ch, _, _) in self._dl_inflight.items():
                    if s == seq or so == off:
                        target = (s, so, ch)
                        break
                if target:
                    s, so, ch = target
                    payload = struct.pack("<Q", so) + ch
                    self._dl_inflight[s] = (so, ch, time.monotonic(), False)
                    return [self._ack(CmdId.DOWNLOAD_DATA, s, payload, has_more=True, compress=self._dl_compress)]
            return []

        try:
            if cmd == CmdId.HELLO:
                return [self._handle_hello(seq, p)]
            if cmd == CmdId.PING:
                return [self._ack(CmdId.PING, seq, p)]
            if cmd == CmdId.SET_TIME:
                ts = struct.unpack_from("<q", p, 0)[0]
                self.time_offset = ts - int(time.time())
                return [self._ack(CmdId.SET_TIME, seq, struct.pack("<q", ts))]
            if cmd == CmdId.LIST_DRIVES:
                return [self._handle_list_drives(seq)]
            if cmd == CmdId.DISK_INFO:
                return [self._handle_disk_info(seq, p)]
            if cmd == CmdId.LIST_DIR:
                return self._handle_list_dir(seq, p)
            if cmd == CmdId.MKDIR:
                return [self._handle_mkdir(seq, p)]
            if cmd == CmdId.DELETE:
                return self._handle_delete(seq, p)
            if cmd == CmdId.RENAME_MOVE:
                return [self._handle_rename_move(seq, p)]
            if cmd == CmdId.COPY:
                return self._handle_copy(seq, p)
            if cmd == CmdId.UPLOAD_START:
                return [self._handle_upload_start(seq, p)]
            if cmd == CmdId.UPLOAD_DATA:
                return [self._handle_upload_data(seq, p)]
            if cmd == CmdId.UPLOAD_FINISH:
                return [self._handle_upload_finish(seq, p)]
            if cmd == CmdId.DOWNLOAD_START:
                return self._handle_download_start(seq, p)
            if cmd == CmdId.SEARCH:
                return self._handle_search(seq, p)
            if cmd == CmdId.HASH:
                return [self._handle_hash(seq, p)]
            if cmd == CmdId.READ_TAIL:
                return [self._handle_read_tail(seq, p)]
            if cmd == CmdId.OTA_FLASH:
                return self._handle_ota(seq, p)
            if cmd == CmdId.DIAG_INFO:
                return [self._handle_diag(seq)]
            if cmd == CmdId.UNMOUNT:
                drv_s = unpack_str16(p, 0)[0] if len(p) >= 2 else "sd0:"
                if drv_s.startswith("sd0"):
                    self.sd_mounted = False
                    return [self._ack(CmdId.UNMOUNT, seq)]
                return [self._nack(CmdId.UNMOUNT, seq, ErrCode.UNSUPPORTED)]
            if cmd == CmdId.REMOUNT:
                drv_s = unpack_str16(p, 0)[0] if len(p) >= 2 else "sd0:"
                if drv_s.startswith("sd0"):
                    self.sd_mounted = True
                    return [self._ack(CmdId.REMOUNT, seq, b"\x01" + pack_str16("SDHC"))]
                return [self._nack(CmdId.REMOUNT, seq, ErrCode.UNSUPPORTED)]
            if cmd == CmdId.CONSOLE_IN:
                return [self._handle_console_in(seq, p)]
            if cmd == CmdId.DELTA_HASHES:
                return self._handle_delta_hashes(seq, p)
            if cmd == CmdId.DELTA_PATCH_START:
                return [self._handle_delta_patch_start(seq, p)]
            if cmd == CmdId.DELTA_PATCH_OP:
                return [self._handle_delta_patch_op(seq, p)]
            if cmd == CmdId.DELTA_PATCH_FINISH:
                return [self._handle_delta_patch_finish(seq)]
        except PermissionError:
            return [self._nack(cmd, seq, ErrCode.PERMISSION, "Path traversal denied")]
        except FileNotFoundError:
            return [self._nack(cmd, seq, ErrCode.NOT_FOUND, "Not found")]
        except NotADirectoryError:
            return [self._nack(cmd, seq, ErrCode.NOT_DIR, "Not a directory")]
        except IsADirectoryError:
            return [self._nack(cmd, seq, ErrCode.IS_DIR, "Is a directory")]
        except Exception as exc:
            return [self._nack(cmd, seq, ErrCode.INVALID_ARGS, str(exc))]

        return [self._nack(cmd, seq, ErrCode.UNKNOWN_CMD, f"Unknown cmd {cmd:#x}")]

    # -------------------------------------------------------------------------
    # Individual Command Handlers
    # -------------------------------------------------------------------------
    def _handle_hello(self, seq: int, p: bytes) -> bytes:
        self._delta_active = False
        self._delta_stage.clear()
        self._up_active = False
        self._dl_active = False
        pref_max = struct.unpack_from("<H", p, 2)[0] if len(p) >= 5 else 0
        pref_win = p[4] if len(p) >= 5 else 0
        self._negotiated_max = min(self.max_payload, pref_max) if pref_max > 0 else self.max_payload
        self._negotiated_win = min(self.window_size, pref_win) if pref_win > 0 else self.window_size
        caps = int(
            CapFlag.PSRAM
            | CapFlag.DUAL_CORE
            | CapFlag.COMPRESSION
            | CapFlag.WIFI
            | CapFlag.BT_SPP
            | CapFlag.LITTLEFS
            | CapFlag.OTA
            | CapFlag.SHA256
            | CapFlag.RTC
            | CapFlag.STREAM_MUX
            | CapFlag.ATOMIC_UPLOAD
            | CapFlag.DELTA_SYNC
        )
        drives = []
        if self.sd_mounted:
            drives.append("sd0:")
        if self.flash_mounted:
            drives.append("flash:")
        resp = bytearray(
            struct.pack("<BBHBI", 2, 6, self._negotiated_max, self._negotiated_win, caps)
            + pack_str16(self.board_name)
            + pack_str16(self.firmware_version)
            + bytes([len(drives)])
        )
        for d in drives:
            resp.extend(pack_str16(d))
        return self._ack(CmdId.HELLO, seq, bytes(resp))

    def _handle_list_drives(self, seq: int) -> bytes:
        entries = [
            ("sd0:", "FAT32", self.sd_mounted, self.sd_total_bytes if self.sd_mounted else 0, self._used_bytes("sd0:") if self.sd_mounted else 0),
            ("flash:", "LittleFS", self.flash_mounted, self.flash_total_bytes, self._used_bytes("flash:")),
        ]
        out = bytearray([len(entries)])
        for nm, fs, mnt, tot, usd in entries:
            out.extend(pack_str16(nm) + pack_str16(fs) + bytes([1 if mnt else 0]) + struct.pack("<QQ", tot, usd))
        return self._ack(CmdId.LIST_DRIVES, seq, bytes(out))

    def _handle_disk_info(self, seq: int, p: bytes) -> bytes:
        drv_s = unpack_str16(p, 0)[0] if len(p) >= 2 else "sd0:"
        drv = "flash:" if drv_s.startswith("flash") else "sd0:"
        mnt = self._is_mounted(drv)
        tot = (self.sd_total_bytes if drv == "sd0:" else self.flash_total_bytes) if mnt else 0
        usd = self._used_bytes(drv) if mnt else 0
        free = max(0, tot - usd)
        fs = "FAT32" if drv == "sd0:" else "LittleFS"
        payload = pack_str16(drv) + pack_str16(fs) + bytes([1 if mnt else 0]) + struct.pack("<QQQ", tot, usd, free)
        return self._ack(CmdId.DISK_INFO, seq, payload)

    def _handle_list_dir(self, seq: int, p: bytes) -> List[bytes]:
        raw_path, _ = unpack_str16(p, 0)
        drv, rel = self.parse_path(raw_path)
        if not self._is_mounted(drv):
            return [self._nack(CmdId.LIST_DIR, seq, ErrCode.NOT_MOUNTED)]
        fs = self._drives[drv]
        node = fs.get(rel)
        if node is None:
            raise FileNotFoundError(raw_path)
        if not node.is_dir:
            raise NotADirectoryError(raw_path)

        prefix = "/" if rel == "/" else rel + "/"
        entries = []
        for path_k, nd in sorted(fs.items()):
            if path_k == rel or not path_k.startswith(prefix):
                continue
            rest = path_k[len(prefix):]
            if "/" not in rest:
                entries.append((rest, nd.is_dir, 0 if nd.is_dir else len(nd.data), nd.mtime))

        frames: List[bytes] = []
        batch = bytearray(2)
        count = 0
        cap = self._negotiated_max
        for nm, is_d, sz, mt in entries:
            item = pack_str16(nm) + bytes([1 if is_d else 0]) + struct.pack("<Qq", sz, mt)
            if len(batch) + len(item) > cap:
                struct.pack_into("<H", batch, 0, count)
                frames.append(self._ack(CmdId.LIST_DIR, seq, bytes(batch), has_more=True, compress=True))
                batch = bytearray(2)
                count = 0
            batch.extend(item)
            count += 1
        struct.pack_into("<H", batch, 0, count)
        frames.append(self._ack(CmdId.LIST_DIR, seq, bytes(batch), has_more=False, compress=True))
        return frames

    def _handle_mkdir(self, seq: int, p: bytes) -> bytes:
        raw, pos = unpack_str16(p, 0)
        rec = p[pos] if pos < len(p) else 1
        drv, rel = self.parse_path(raw)
        if not self._is_mounted(drv):
            return self._nack(CmdId.MKDIR, seq, ErrCode.NOT_MOUNTED)
        fs = self._drives[drv]
        if rel in fs:
            return self._ack(CmdId.MKDIR, seq) if fs[rel].is_dir else self._nack(CmdId.MKDIR, seq, ErrCode.ALREADY_EXISTS)
        if rec:
            self._ensure_parents(drv, rel)
        else:
            parent = rel.rsplit("/", 1)[0] or "/"
            if parent not in fs or not fs[parent].is_dir:
                return self._nack(CmdId.MKDIR, seq, ErrCode.NOT_FOUND)
        fs[rel] = _MockNode(is_dir=True)
        return self._ack(CmdId.MKDIR, seq)

    def _handle_delete(self, seq: int, p: bytes) -> List[bytes]:
        raw, pos = unpack_str16(p, 0)
        rec = p[pos] if pos < len(p) else 1
        drv, rel = self.parse_path(raw)
        if not self._is_mounted(drv):
            return [self._nack(CmdId.DELETE, seq, ErrCode.NOT_MOUNTED)]
        if rel == "/":
            return [self._nack(CmdId.DELETE, seq, ErrCode.PERMISSION)]
        fs = self._drives[drv]
        node = fs.get(rel)
        if node is None:
            return [self._nack(CmdId.DELETE, seq, ErrCode.NOT_FOUND)]
        if not node.is_dir:
            del fs[rel]
            return [self._ack(CmdId.DELETE, seq, struct.pack("<I", 1))]
        children = [k for k in list(fs.keys()) if k.startswith(rel + "/")]
        if children and not rec:
            return [self._nack(CmdId.DELETE, seq, ErrCode.IO, "Directory not empty")]
        for k in children:
            del fs[k]
        del fs[rel]
        total = len(children) + 1
        prog = self._ack(CmdId.PROGRESS, seq, struct.pack("<QQ", total, total), has_more=True)
        return [prog, self._ack(CmdId.DELETE, seq, struct.pack("<I", total))]

    def _handle_rename_move(self, seq: int, p: bytes) -> bytes:
        src_raw, pos = unpack_str16(p, 0)
        dst_raw, _ = unpack_str16(p, pos)
        sdrv, srel = self.parse_path(src_raw)
        ddrv, drel = self.parse_path(dst_raw)
        if not self._is_mounted(sdrv) or not self._is_mounted(ddrv):
            return self._nack(CmdId.RENAME_MOVE, seq, ErrCode.NOT_MOUNTED)
        sfs = self._drives[sdrv]
        if srel not in sfs:
            return self._nack(CmdId.RENAME_MOVE, seq, ErrCode.NOT_FOUND)
        if sdrv == ddrv and srel == drel:
            return self._ack(CmdId.RENAME_MOVE, seq)
        self._copy_tree(sdrv, srel, ddrv, drel)
        for k in [k for k in list(sfs.keys()) if k == srel or k.startswith(srel + "/")]:
            del sfs[k]
        return self._ack(CmdId.RENAME_MOVE, seq)

    def _copy_tree(self, sdrv: str, srel: str, ddrv: str, drel: str) -> Tuple[int, int]:
        sfs = self._drives[sdrv]
        dfs = self._drives[ddrv]
        self._ensure_parents(ddrv, drel)
        root = sfs[srel]
        dfs[drel] = _MockNode(is_dir=root.is_dir, data=bytearray(root.data), mtime=root.mtime)
        total_bytes = 0 if root.is_dir else len(root.data)
        total_items = 1
        if root.is_dir:
            for k, nd in list(sfs.items()):
                if k.startswith(srel + "/"):
                    sub = k[len(srel):]
                    dfs[drel + sub] = _MockNode(is_dir=nd.is_dir, data=bytearray(nd.data), mtime=nd.mtime)
                    if not nd.is_dir:
                        total_bytes += len(nd.data)
                    total_items += 1
        return total_bytes, total_items

    def _handle_copy(self, seq: int, p: bytes) -> List[bytes]:
        src_raw, pos = unpack_str16(p, 0)
        dst_raw, _ = unpack_str16(p, pos)
        sdrv, srel = self.parse_path(src_raw)
        ddrv, drel = self.parse_path(dst_raw)
        if not self._is_mounted(sdrv) or not self._is_mounted(ddrv):
            return [self._nack(CmdId.COPY, seq, ErrCode.NOT_MOUNTED)]
        if srel not in self._drives[sdrv]:
            return [self._nack(CmdId.COPY, seq, ErrCode.NOT_FOUND)]
        if sdrv == ddrv and (srel == drel or drel.startswith(srel + "/")):
            return [self._nack(CmdId.COPY, seq, ErrCode.INVALID_ARGS)]
        total_bytes, total_items = self._copy_tree(sdrv, srel, ddrv, drel)
        prog = self._ack(CmdId.PROGRESS, seq, struct.pack("<QQ", total_bytes, total_bytes), has_more=True)
        return [prog, self._ack(CmdId.COPY, seq, struct.pack("<QI", total_bytes, total_items))]

    def _handle_console_in(self, seq: int, p: bytes) -> bytes:
        line, _ = unpack_str16(p, 0)
        self.console_inputs.append(line)
        s = line.strip()
        if self.on_console_input is not None:
            reply = self.on_console_input(s)
            if reply:
                self.emit_log(reply, level=2, channel=0)
        elif s == "status":
            self.emit_log(
                f"[CONSOLE] status ok sd={int(self.sd_mounted)} flash={int(self.flash_mounted)} mock=1\n",
                level=2,
                channel=0,
            )
        elif s == "ping":
            self.emit_log("[CONSOLE] pong\n", level=2, channel=0)
        elif s == "help":
            self.emit_log("[CONSOLE] commands: status, ping, help, echo <text>\n", level=2, channel=0)
        elif s.startswith("echo "):
            self.emit_log(f"[CONSOLE] echo: {s[5:]}\n", level=2, channel=0)
        elif s:
            self.emit_log(f"[CONSOLE] unknown cmd: {s}\n", level=3, channel=0)
        return self._ack(CmdId.CONSOLE_IN, seq)

    def _handle_upload_start(self, seq: int, p: bytes) -> bytes:
        raw, pos = unpack_str16(p, 0)
        _tot_sz, offset, flags = struct.unpack_from("<QQB", p, pos)
        drv, rel = self.parse_path(raw)
        if not self._is_mounted(drv):
            return self._nack(CmdId.UPLOAD_START, seq, ErrCode.NOT_MOUNTED)
        self._ensure_parents(drv, rel)
        fs = self._drives[drv]
        accepted = 0
        atomic = bool(flags & UPLOAD_FLAG_ATOMIC) and offset == 0
        self._up_atomic = atomic
        self._up_temp_rel = None
        if atomic:
            parent, name = (rel.rsplit("/", 1) if "/" in rel else ("", rel))
            prefix = "/" if parent == "" else parent + "/"
            self._up_temp_rel = f"{prefix}.{name}.efm.tmp"
            fs[self._up_temp_rel] = _MockNode(is_dir=False)
            self._up_buf = bytearray()
        elif offset == 0:
            self._up_buf = bytearray()
        else:
            existing = fs.get(rel)
            if existing and not existing.is_dir:
                accepted = min(offset, len(existing.data))
                self._up_buf = bytearray(existing.data[:accepted])
            else:
                accepted = 0
                self._up_buf = bytearray()
        self._up_active = True
        self._up_drive = drv
        self._up_rel = rel
        self._up_expected_off = accepted
        self._up_chunk_size = self._negotiated_max - 8
        self._up_slots.clear()
        return self._ack(CmdId.UPLOAD_START, seq, struct.pack("<QHB", accepted, self._up_chunk_size, self._negotiated_win))

    def _handle_upload_data(self, seq: int, p: bytes) -> bytes:
        if not self._up_active or len(p) < 8:
            return self._nack(CmdId.UPLOAD_DATA, seq, ErrCode.INVALID_ARGS)
        off = struct.unpack_from("<Q", p, 0)[0]
        chunk = p[8:]
        if off < self._up_expected_off:
            return self._ack(CmdId.UPLOAD_DATA, seq, struct.pack("<HQ", seq, self._up_expected_off))
        if off == self._up_expected_off:
            self._up_buf.extend(chunk)
            self._up_expected_off += len(chunk)
            while self._up_expected_off in self._up_slots:
                buffered = self._up_slots.pop(self._up_expected_off)
                self._up_buf.extend(buffered)
                self._up_expected_off += len(buffered)
            if self._up_atomic and self._up_temp_rel:
                tmp_nd = self._drives[self._up_drive].get(self._up_temp_rel)
                if tmp_nd is not None:
                    tmp_nd.data = bytearray(self._up_buf)
        else:
            if off >= self._up_expected_off + self._negotiated_win * self._up_chunk_size:
                return self._nack(CmdId.UPLOAD_DATA, seq, ErrCode.INVALID_ARGS, "Outside window")
            self._up_slots[off] = chunk
        return self._ack(CmdId.UPLOAD_DATA, seq, struct.pack("<HQ", seq, self._up_expected_off))

    def _handle_upload_finish(self, seq: int, p: bytes) -> bytes:
        if not self._up_active:
            return self._nack(CmdId.UPLOAD_FINISH, seq, ErrCode.INVALID_ARGS)
        exp_sz, has_crc, exp_crc = struct.unpack_from("<QBI", p, 0)
        was_atomic = self._up_atomic
        tmp_rel = self._up_temp_rel
        self._up_active = False
        self._up_atomic = False
        self._up_temp_rel = None
        self._up_slots.clear()
        actual_crc = crc32_ieee(bytes(self._up_buf))
        if len(self._up_buf) != exp_sz:
            if was_atomic and tmp_rel:
                self._drives[self._up_drive].pop(tmp_rel, None)
            return self._nack(CmdId.UPLOAD_FINISH, seq, ErrCode.IO, f"Size mismatch {len(self._up_buf)} != {exp_sz}")
        if has_crc and actual_crc != exp_crc:
            if was_atomic and tmp_rel:
                self._drives[self._up_drive].pop(tmp_rel, None)
            return self._nack(CmdId.UPLOAD_FINISH, seq, ErrCode.BAD_CRC, "Whole file CRC mismatch")
        if was_atomic and tmp_rel:
            self._drives[self._up_drive].pop(tmp_rel, None)
        self._drives[self._up_drive][self._up_rel] = _MockNode(is_dir=False, data=bytearray(self._up_buf))
        self._notify_changed(self._up_drive, self._up_rel, 2 if was_atomic else 1)
        return self._ack(CmdId.UPLOAD_FINISH, seq, struct.pack("<QI", len(self._up_buf), actual_crc))

    def _handle_download_start(self, seq: int, p: bytes) -> List[bytes]:
        raw, pos = unpack_str16(p, 0)
        offset, flags = struct.unpack_from("<QB", p, pos)
        drv, rel = self.parse_path(raw)
        if not self._is_mounted(drv):
            return [self._nack(CmdId.DOWNLOAD_START, seq, ErrCode.NOT_MOUNTED)]
        nd = self._drives[drv].get(rel)
        if nd is None:
            return [self._nack(CmdId.DOWNLOAD_START, seq, ErrCode.NOT_FOUND)]
        if nd.is_dir:
            return [self._nack(CmdId.DOWNLOAD_START, seq, ErrCode.IS_DIR)]
        if offset > len(nd.data):
            return [self._nack(CmdId.DOWNLOAD_START, seq, ErrCode.INVALID_ARGS)]

        self._dl_data = bytes(nd.data)
        self._dl_total = len(self._dl_data)
        self._dl_base_off = offset
        self._dl_next_off = offset
        self._dl_chunk_size = self._negotiated_max - 8
        self._dl_win = self._negotiated_win
        self._dl_next_seq = 0
        self._dl_compress = bool(flags & 0x01)
        self._dl_inflight.clear()
        self._dl_eof_sent = False

        ack = self._ack(
            CmdId.DOWNLOAD_START,
            seq,
            struct.pack("<QQHB", self._dl_total, offset, self._dl_chunk_size, self._dl_win),
        )
        if offset >= self._dl_total:
            self._dl_active = False
            eof = self._ack(CmdId.DOWNLOAD_DATA, 0, struct.pack("<Q", self._dl_total), has_more=False)
            return [ack, eof]
        self._dl_active = True
        return [ack]

    def _handle_search(self, seq: int, p: bytes) -> List[bytes]:
        root_raw, pos = unpack_str16(p, 0)
        substr, pos = unpack_str16(p, pos)
        ext, pos = unpack_str16(p, pos)
        min_s, max_s, max_res = struct.unpack_from("<QQI", p, pos)
        drv, rel = self.parse_path(root_raw)
        if not self._is_mounted(drv):
            return [self._nack(CmdId.SEARCH, seq, ErrCode.NOT_MOUNTED)]
        fs = self._drives[drv]
        root_nd = fs.get(rel)
        if root_nd is None:
            return [self._nack(CmdId.SEARCH, seq, ErrCode.NOT_FOUND)]
        if not root_nd.is_dir:
            return [self._nack(CmdId.SEARCH, seq, ErrCode.NOT_DIR)]

        ext_norm = ext.lower()
        if ext_norm and not ext_norm.startswith("."):
            ext_norm = "." + ext_norm
        prefix = "/" if rel == "/" else rel + "/"
        matches = []
        truncated = False
        for k, nd in sorted(fs.items()):
            if k == rel or not k.startswith(prefix):
                continue
            nm = k.rsplit("/", 1)[-1]
            if substr and substr.lower() not in nm.lower():
                continue
            if ext_norm and (nd.is_dir or not nm.lower().endswith(ext_norm)):
                continue
            sz = 0 if nd.is_dir else len(nd.data)
            if nd.is_dir and (min_s > 0 or ext_norm):
                continue
            if not nd.is_dir and not (min_s <= sz <= max_s):
                continue
            if max_res > 0 and len(matches) >= max_res:
                truncated = True
                break
            matches.append((f"{drv}{k}", nd.is_dir, sz, nd.mtime))

        frames: List[bytes] = []
        batch = bytearray(2)
        count = 0
        cap = self._negotiated_max - 5
        for fpath, is_d, sz, mt in matches:
            item = pack_str16(fpath) + bytes([1 if is_d else 0]) + struct.pack("<Qq", sz, mt)
            if len(batch) + len(item) > cap:
                struct.pack_into("<H", batch, 0, count)
                frames.append(self._ack(CmdId.SEARCH, seq, bytes(batch), has_more=True, compress=True))
                batch = bytearray(2)
                count = 0
            batch.extend(item)
            count += 1
        struct.pack_into("<H", batch, 0, count)
        batch.extend(struct.pack("<IB", len(matches), 1 if truncated else 0))
        frames.append(self._ack(CmdId.SEARCH, seq, bytes(batch), has_more=False, compress=True))
        return frames

    def _handle_hash(self, seq: int, p: bytes) -> bytes:
        raw, pos = unpack_str16(p, 0)
        algo = p[pos]
        drv, rel = self.parse_path(raw)
        if not self._is_mounted(drv):
            return self._nack(CmdId.HASH, seq, ErrCode.NOT_MOUNTED)
        nd = self._drives[drv].get(rel)
        if nd is None:
            return self._nack(CmdId.HASH, seq, ErrCode.NOT_FOUND)
        if nd.is_dir:
            return self._nack(CmdId.HASH, seq, ErrCode.IS_DIR)
        raw_bytes = bytes(nd.data)
        if algo == 0:
            digest = struct.pack("<I", crc32_ieee(raw_bytes))
        elif algo == 1:
            digest = hashlib.sha256(raw_bytes).digest()
        else:
            return self._nack(CmdId.HASH, seq, ErrCode.INVALID_ARGS)
        payload = bytes([algo, len(digest)]) + digest + struct.pack("<Q", len(raw_bytes))
        return self._ack(CmdId.HASH, seq, payload)

    def _handle_read_tail(self, seq: int, p: bytes) -> bytes:
        raw, pos = unpack_str16(p, 0)
        offset, max_bytes = struct.unpack_from("<QI", p, pos)
        drv, rel = self.parse_path(raw)
        if not self._is_mounted(drv):
            return self._nack(CmdId.READ_TAIL, seq, ErrCode.NOT_MOUNTED)
        nd = self._drives[drv].get(rel)
        if nd is None:
            return self._nack(CmdId.READ_TAIL, seq, ErrCode.NOT_FOUND)
        if nd.is_dir:
            return self._nack(CmdId.READ_TAIL, seq, ErrCode.IS_DIR)
        fsize = len(nd.data)
        truncated = 1 if offset > fsize else 0
        actual_off = 0 if truncated else offset
        cap = self._negotiated_max - 17
        want = cap if (max_bytes == 0 or max_bytes > cap) else max_bytes
        chunk = bytes(nd.data[actual_off : actual_off + want])
        payload = struct.pack("<QQB", fsize, actual_off, truncated) + chunk
        return self._ack(CmdId.READ_TAIL, seq, payload, compress=True)

    def _handle_ota(self, seq: int, p: bytes) -> List[bytes]:
        raw, pos = unpack_str16(p, 0)
        flags = p[pos]
        drv, rel = self.parse_path(raw)
        if not self._is_mounted(drv):
            return [self._nack(CmdId.OTA_FLASH, seq, ErrCode.NOT_MOUNTED)]
        nd = self._drives[drv].get(rel)
        if nd is None:
            return [self._nack(CmdId.OTA_FLASH, seq, ErrCode.NOT_FOUND)]
        if nd.is_dir or len(nd.data) == 0 or nd.data[0] != 0xE9:
            return [self._nack(CmdId.OTA_FLASH, seq, ErrCode.OTA_FAILED, "Invalid ESP32 OTA binary")]
        self.last_ota_image = bytes(nd.data)
        if flags & 0x01:
            self.ota_reboot_count += 1
        sz = len(nd.data)
        prog = self._ack(CmdId.PROGRESS, seq, struct.pack("<QQ", sz, sz), has_more=True)
        ack = self._ack(CmdId.OTA_FLASH, seq, struct.pack("<QB", sz, 1 if (flags & 0x01) else 0))
        return [prog, ack]

    def _handle_delta_hashes(self, seq: int, p: bytes) -> List[bytes]:
        raw, pos = unpack_str16(p, 0)
        blk_sz = struct.unpack_from("<I", p, pos)[0]
        if blk_sz == 0:
            blk_sz = 4096
        drv, rel = self.parse_path(raw)
        if not self._is_mounted(drv):
            return [self._nack(CmdId.DELTA_HASHES, seq, ErrCode.NOT_MOUNTED)]
        nd = self._drives[drv].get(rel)
        if nd is None:
            return [self._nack(CmdId.DELTA_HASHES, seq, ErrCode.NOT_FOUND)]
        if nd.is_dir:
            return [self._nack(CmdId.DELTA_HASHES, seq, ErrCode.IS_DIR)]

        data = bytes(nd.data)
        blocks: List[Tuple[int, int, bytes]] = []
        for off in range(0, len(data), blk_sz):
            ch = data[off : off + blk_sz]
            blocks.append((len(ch), crc32_ieee(ch), hashlib.sha256(ch).digest()[:8]))

        if not blocks:
            hdr = struct.pack("<QIIH", 0, blk_sz, 0, 0)
            return [self._ack(CmdId.DELTA_HASHES, seq, hdr, has_more=False)]

        per_batch = max(8, min(128, (self._negotiated_max - 32) // 16))
        frames: List[bytes] = []
        idx = 0
        while idx < len(blocks):
            sub = blocks[idx : idx + per_batch]
            has_more = (idx + len(sub)) < len(blocks)
            buf = bytearray(struct.pack("<QIIH", len(data), blk_sz, idx, len(sub)))
            for blen, bcrc, sha8 in sub:
                buf.extend(struct.pack("<II8s", blen, bcrc, sha8))
            frames.append(self._ack(CmdId.DELTA_HASHES, seq, bytes(buf), has_more=has_more, compress=True))
            idx += len(sub)
        return frames

    def _handle_delta_patch_start(self, seq: int, p: bytes) -> bytes:
        raw, pos = unpack_str16(p, 0)
        new_sz, exp_crc = struct.unpack_from("<QI", p, pos)
        drv, rel = self.parse_path(raw)
        if not self._is_mounted(drv):
            return self._nack(CmdId.DELTA_PATCH_START, seq, ErrCode.NOT_MOUNTED)
        nd = self._drives[drv].get(rel)
        if nd is None:
            return self._nack(CmdId.DELTA_PATCH_START, seq, ErrCode.NOT_FOUND)
        if nd.is_dir:
            return self._nack(CmdId.DELTA_PATCH_START, seq, ErrCode.IS_DIR)
        self._delta_drv = drv
        self._delta_rel = rel
        self._delta_old_data = bytes(nd.data)
        self._delta_new_size = new_sz
        self._delta_crc = exp_crc
        self._delta_stage = bytearray()
        self._delta_active = True
        return self._ack(CmdId.DELTA_PATCH_START, seq, b"\x01")

    def _handle_delta_patch_op(self, seq: int, p: bytes) -> bytes:
        if not self._delta_active:
            return self._nack(CmdId.DELTA_PATCH_OP, seq, ErrCode.INVALID_ARGS)
        op_cnt = struct.unpack_from("<H", p, 0)[0]
        pos = 2
        for _ in range(op_cnt):
            op_type = p[pos]
            pos += 1
            if op_type == 0:
                old_off, cp_len = struct.unpack_from("<QI", p, pos)
                pos += 12
                if old_off + cp_len > len(self._delta_old_data):
                    return self._nack(CmdId.DELTA_PATCH_OP, seq, ErrCode.INVALID_ARGS, "Copy range out of bounds")
                self._delta_stage.extend(self._delta_old_data[old_off : old_off + cp_len])
            elif op_type == 1:
                lit_len = struct.unpack_from("<I", p, pos)[0]
                pos += 4
                self._delta_stage.extend(p[pos : pos + lit_len])
                pos += lit_len
            else:
                return self._nack(CmdId.DELTA_PATCH_OP, seq, ErrCode.INVALID_ARGS)
        return self._ack(CmdId.DELTA_PATCH_OP, seq, struct.pack("<Q", len(self._delta_stage)))

    def _handle_delta_patch_finish(self, seq: int) -> bytes:
        if not self._delta_active:
            return self._nack(CmdId.DELTA_PATCH_FINISH, seq, ErrCode.INVALID_ARGS)
        self._delta_active = False
        data = bytes(self._delta_stage)
        self._delta_stage.clear()
        if len(data) != self._delta_new_size:
            return self._nack(CmdId.DELTA_PATCH_FINISH, seq, ErrCode.IO, "Delta size mismatch")
        actual_crc = crc32_ieee(data)
        if actual_crc != self._delta_crc:
            return self._nack(CmdId.DELTA_PATCH_FINISH, seq, ErrCode.BAD_CRC, "Delta CRC mismatch")
        self._drives[self._delta_drv][self._delta_rel] = _MockNode(is_dir=False, data=bytearray(data))
        self._notify_changed(self._delta_drv, self._delta_rel, 3)
        return self._ack(CmdId.DELTA_PATCH_FINISH, seq, struct.pack("<QI", len(data), actual_crc))

    def _handle_diag(self, seq: int) -> bytes:
        payload = (
            pack_str16("ESP32")
            + pack_str16("ESP32-D0WD-V3 (Mock)")
            + struct.pack("<IBIIIIB", 240, 2, 327680, 185000, 4194304, 3400000, 1 if self.sd_mounted else 0)
            + pack_str16("SDHC" if self.sd_mounted else "NONE")
            + struct.pack("<I", 20000000)
            + pack_str16("FAT32" if self.sd_mounted else "NONE")
            + pack_str16("LittleFS" if self.flash_mounted else "NONE")
            + struct.pack("<QB", 123456, 0)
            + pack_str16("0.0.0.0")
        )
        return self._ack(CmdId.DIAG_INFO, seq, payload)
