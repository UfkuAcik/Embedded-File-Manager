"""High-level Protocol v2 client supporting sliding-window transfers, delta sync, and stream multiplexing."""

from __future__ import annotations

import hashlib
import os
import queue
import struct
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from .delta import DeltaBlockHash, DeltaOp, DeltaStats, delta_push_file
from .protocol import (
    CapFlag,
    CmdId,
    EfmAbortedError,
    EfmCommandError,
    EfmCrcError,
    EfmProtocolError,
    ErrCode,
    FLAG_HAS_MORE,
    FLAG_IS_ACK,
    FLAG_IS_NACK,
    Frame,
    FrameStreamParser,
    UPLOAD_FLAG_ATOMIC,
    crc32_ieee,
    encode_frame,
    pack_str16,
    parse_nack_payload,
    unpack_str16,
)
from .transport import BaseTransport


LOG_LEVEL_NAMES = {
    0: "RAW",
    1: "DEBUG",
    2: "INFO",
    3: "WARN",
    4: "ERROR",
    5: "SYSTEM",
}
LOG_CHAN_APP = 0
LOG_CHAN_ESP_IDF = 1
LOG_CHAN_RAW_UART = 2


@dataclass
class LogMessage:
    text: str
    level: int = 2
    channel: int = 0
    timestamp: float = field(default_factory=time.time)

    @property
    def level_name(self) -> str:
        return LOG_LEVEL_NAMES.get(self.level, "INFO")


LogListener = Callable[[LogMessage], None]


@dataclass
class DeviceCapabilities:
    proto_major: int
    proto_minor: int
    max_payload: int
    window_size: int
    caps: CapFlag
    board_name: str
    firmware_version: str
    drives: List[str] = field(default_factory=list)


@dataclass
class DriveInfo:
    name: str
    fs_type: str
    mounted: bool
    total_bytes: int
    used_bytes: int

    @property
    def free_bytes(self) -> int:
        return max(0, self.total_bytes - self.used_bytes)


@dataclass
class FileEntry:
    name: str
    is_dir: bool
    size: int
    mtime: int


@dataclass
class SearchMatch:
    path: str
    is_dir: bool
    size: int
    mtime: int


@dataclass
class DiagInfo:
    arch: str
    chip_model: str
    cpu_mhz: int
    cores: int
    heap_total: int
    heap_free: int
    psram_total: int
    psram_free: int
    sd_mounted: bool
    sd_card_type: str
    sd_spi_hz: int
    sd_fs_type: str
    flash_fs_type: str
    uptime_ms: int
    wifi_connected: bool
    wifi_ip: str


@dataclass
class HashResult:
    algo: str
    digest_hex: str
    digest_bytes: bytes
    file_size: int


@dataclass
class TailChunk:
    file_size: int
    actual_offset: int
    truncated: bool
    data: bytes


@dataclass
class TransferProgress:
    done_bytes: int
    total_bytes: int
    speed_bps: float = 0.0
    eta_seconds: float = 0.0
    wire_bytes: int = 0
    raw_bytes: int = 0

    @property
    def compression_ratio(self) -> float:
        if self.raw_bytes <= 0:
            return 1.0
        return self.wire_bytes / self.raw_bytes


ProgressCallback = Callable[[int, int], None]
TransferProgressCallback = Callable[[TransferProgress], None]


def compute_local_hash(local_path: str, algo: str = "crc32") -> HashResult:
    algo_l = algo.lower()
    size = os.path.getsize(local_path)
    if algo_l == "crc32":
        crc = 0
        with open(local_path, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                crc = crc32_ieee(chunk) if crc == 0 else (
                    __import__("zlib").crc32(chunk, crc) & 0xFFFFFFFF
                )
        raw = struct.pack("<I", crc)
        return HashResult(algo="crc32", digest_hex=f"{crc:08x}", digest_bytes=raw, file_size=size)
    if algo_l in ("sha256", "sha-256"):
        h = hashlib.sha256()
        with open(local_path, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                h.update(chunk)
        digest = h.digest()
        return HashResult(algo="sha256", digest_hex=digest.hex(), digest_bytes=digest, file_size=size)
    raise ValueError(f"Unsupported hash algorithm: {algo}")


class EfmClient:
    """Thread-safe Protocol v2/v2.5 client with background stream demuxer."""

    def __init__(self, transport: BaseTransport, default_timeout: float = 4.0):
        self.transport = transport
        self.default_timeout = float(default_timeout)
        self._lock = threading.RLock()
        self._tx_lock = threading.Lock()
        self._seq_lock = threading.Lock()
        self._parser_lock = threading.Lock()
        self._rpc_queue: "queue.Queue[object]" = queue.Queue()
        self._rx_stop = threading.Event()
        self._rx_thread: Optional[threading.Thread] = None
        self._log_lock = threading.Lock()
        self._log_listeners: List[LogListener] = []
        self._raw_line_buf = bytearray()
        self._parser = FrameStreamParser(on_raw_bytes=self._on_raw_bytes)
        self._seq = 1
        self._abort_flag = threading.Event()
        self.caps: Optional[DeviceCapabilities] = None

    @property
    def is_connected(self) -> bool:
        return self.transport.is_open and self.caps is not None

    @property
    def supports_compression(self) -> bool:
        return bool(self.caps and (self.caps.caps & CapFlag.COMPRESSION))

    @property
    def supports_stream_mux(self) -> bool:
        return bool(self.caps and (self.caps.caps & CapFlag.STREAM_MUX))

    @property
    def supports_atomic_upload(self) -> bool:
        return bool(self.caps and (self.caps.caps & CapFlag.ATOMIC_UPLOAD))

    def add_log_listener(self, cb: LogListener) -> None:
        with self._log_lock:
            if cb not in self._log_listeners:
                self._log_listeners.append(cb)

    def remove_log_listener(self, cb: LogListener) -> None:
        with self._log_lock:
            self._log_listeners = [fn for fn in self._log_listeners if fn is not cb]

    def _emit_log(self, msg: LogMessage) -> None:
        with self._log_lock:
            listeners = list(self._log_listeners)
        for fn in listeners:
            try:
                fn(msg)
            except Exception:
                pass

    def _on_raw_bytes(self, raw: bytes) -> None:
        if not raw:
            return
        self._raw_line_buf.extend(raw)
        while True:
            nl = self._raw_line_buf.find(b"\n")
            if nl >= 0:
                line = bytes(self._raw_line_buf[:nl]).rstrip(b"\r")
                del self._raw_line_buf[: nl + 1]
                text = line.decode("utf-8", errors="replace")
                if text:
                    self._emit_log(LogMessage(text=text, level=0, channel=LOG_CHAN_RAW_UART))
            elif len(self._raw_line_buf) >= 256:
                chunk = bytes(self._raw_line_buf)
                self._raw_line_buf.clear()
                text = chunk.decode("utf-8", errors="replace")
                if text:
                    self._emit_log(LogMessage(text=text, level=0, channel=LOG_CHAN_RAW_UART))
            else:
                break

    def _handle_log_frame(self, frame: Frame) -> None:
        p = frame.payload
        if len(p) < 2:
            return
        level = p[0]
        channel = p[1]
        text = p[2:].decode("utf-8", errors="replace").rstrip("\r\n")
        if text:
            self._emit_log(LogMessage(text=text, level=level, channel=channel))

    def _drain_rpc_queue(self) -> None:
        while True:
            try:
                self._rpc_queue.get_nowait()
            except queue.Empty:
                break

    def _clear_rx_state(self) -> None:
        with self._parser_lock:
            self._parser.clear()
            self._raw_line_buf.clear()
        self._drain_rpc_queue()

    def _start_rx_thread(self) -> None:
        self._stop_rx_thread()
        self._rx_stop.clear()
        self._rx_thread = threading.Thread(target=self._rx_loop, name="EfmRxDemux", daemon=True)
        self._rx_thread.start()

    def _stop_rx_thread(self) -> None:
        self._rx_stop.set()
        t = self._rx_thread
        self._rx_thread = None
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=1.0)

    def _rx_loop(self) -> None:
        while not self._rx_stop.is_set() and self.transport.is_open:
            try:
                chunk = self.transport.read(4096)
            except Exception as exc:
                if not self._rx_stop.is_set():
                    self._rpc_queue.put(exc)
                break
            if chunk:
                with self._parser_lock:
                    self._parser.feed(chunk)
                    while True:
                        try:
                            frame = self._parser.pop_frame()
                        except EfmCrcError as exc:
                            self._rpc_queue.put(exc)
                            continue
                        if frame is None:
                            break
                        if frame.cmd == CmdId.LOG_TEXT:
                            self._handle_log_frame(frame)
                        else:
                            self._rpc_queue.put(frame)
            else:
                time.sleep(0.002)

    def request_abort(self) -> None:
        """Signal any in-progress transfer or long operation to abort cleanly."""
        self._abort_flag.set()

    def clear_abort(self) -> None:
        self._abort_flag.clear()

    def _next_seq(self) -> int:
        with self._seq_lock:
            s = self._seq
            self._seq = (self._seq + 1) & 0xFFFF
            if self._seq == 0:
                self._seq = 1
            return s

    def _send(
        self,
        cmd: int,
        seq: int,
        payload: bytes = b"",
        flags: int = 0,
        compress: bool = False,
    ) -> Tuple[bool, int]:
        with self._tx_lock:
            wire, comp_used, wire_len = encode_frame(
                cmd,
                seq,
                payload,
                flags=flags,
                compress=compress and self.supports_compression,
            )
            self.transport.write(wire)
        return comp_used, wire_len

    def _pop_or_read_frame(self, timeout: Optional[float] = None) -> Frame:
        t_lim = self.default_timeout if timeout is None else max(0.001, float(timeout))
        if self._rx_thread is not None and self._rx_thread.is_alive():
            try:
                item = self._rpc_queue.get(timeout=t_lim)
            except queue.Empty:
                raise TimeoutError("Timed out waiting for response frame")
            if isinstance(item, Exception):
                raise item
            return item  # type: ignore[return-value]

        deadline = time.monotonic() + t_lim
        while True:
            with self._parser_lock:
                frame = self._parser.pop_frame()
            if frame is not None:
                if frame.cmd == CmdId.LOG_TEXT:
                    self._handle_log_frame(frame)
                    continue
                return frame
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("Timed out waiting for response frame")
            chunk = self.transport.read(4096)
            if chunk:
                with self._parser_lock:
                    self._parser.feed(chunk)
            else:
                time.sleep(0.001)

    def _rpc(
        self,
        cmd: int,
        payload: bytes = b"",
        timeout: Optional[float] = None,
        progress_cb: Optional[ProgressCallback] = None,
        allow_multi: bool = False,
        retries: int = 3,
    ) -> List[Frame]:
        last_exc: Optional[Exception] = None
        for _ in range(max(1, retries)):
            seq = self._next_seq()
            self._send(cmd, seq, payload)
            try:
                return self._wait_cmd(
                    cmd, seq, timeout=timeout, progress_cb=progress_cb, allow_multi=allow_multi
                )
            except EfmCrcError as exc:
                last_exc = exc
                self._clear_rx_state()
                self.transport.reset_input_buffer()
        assert last_exc is not None
        raise last_exc

    def _wait_cmd(
        self,
        expected_cmd: int,
        seq: int,
        timeout: Optional[float] = None,
        progress_cb: Optional[ProgressCallback] = None,
        allow_multi: bool = False,
    ) -> List[Frame]:
        """Wait for one or more ACK frames matching expected_cmd (handling PROGRESS & ABORT)."""
        frames: List[Frame] = []
        t_lim = self.default_timeout if timeout is None else float(timeout)
        deadline = time.monotonic() + t_lim
        abort_sent = False

        while True:
            if self._abort_flag.is_set() and not abort_sent:
                abort_sent = True
                aseq = self._next_seq()
                self._send(CmdId.ABORT, aseq)
                deadline = time.monotonic() + 3.0

            rem = max(0.05, deadline - time.monotonic())
            try:
                frame = self._pop_or_read_frame(timeout=min(0.4, rem))
            except TimeoutError:
                if time.monotonic() >= deadline:
                    raise
                continue

            if frame.cmd == CmdId.PROGRESS and frame.is_ack:
                if len(frame.payload) >= 16 and progress_cb is not None:
                    done, tot = struct.unpack_from("<QQ", frame.payload, 0)
                    progress_cb(done, tot)
                deadline = time.monotonic() + t_lim
                continue

            if frame.cmd == CmdId.ABORT:
                if abort_sent:
                    self._abort_flag.clear()
                    raise EfmAbortedError("Operation aborted")
                continue

            if frame.cmd != expected_cmd:
                # Ignore stray frames from prior cancelled ops if seq mismatch
                continue

            if frame.is_nack:
                code, msg = parse_nack_payload(frame.payload)
                if code == ErrCode.ABORTED:
                    raise EfmAbortedError(msg)
                raise EfmCommandError(code, msg)

            frames.append(frame)
            if allow_multi and frame.has_more:
                deadline = time.monotonic() + t_lim
                continue
            return frames

    # -------------------------------------------------------------------------
    # Connection & Session
    # -------------------------------------------------------------------------
    def connect(self, preferred_max_payload: int = 0, preferred_window: int = 0, sync_time: bool = True) -> DeviceCapabilities:
        with self._lock:
            self._abort_flag.clear()
            self._clear_rx_state()
            self.transport.open()
            self.transport.reset_input_buffer()
            self._start_rx_thread()

            last_err: Optional[Exception] = None
            hello_frame: Optional[Frame] = None
            for attempt in range(4):
                seq = self._next_seq()
                payload = struct.pack("<BBHB", 2, 6, preferred_max_payload, preferred_window)
                self._send(CmdId.HELLO, seq, payload)
                try:
                    hello_frame = self._wait_cmd(CmdId.HELLO, seq, timeout=max(1.5, self.default_timeout))[0]
                    break
                except (TimeoutError, EfmCrcError, EfmProtocolError) as exc:
                    last_err = exc
                    time.sleep(0.15)
                    self.transport.reset_input_buffer()
                    self._clear_rx_state()
            if hello_frame is None:
                self._stop_rx_thread()
                self.transport.close()
                raise TimeoutError(f"Device did not respond to HELLO: {last_err}")

            p = hello_frame.payload
            pos = 0
            maj, mnr, maxp, win, caps_int = struct.unpack_from("<BBHBI", p, pos)
            pos += 9
            board, pos = unpack_str16(p, pos)
            fw_ver, pos = unpack_str16(p, pos)
            dc = p[pos]
            pos += 1
            drives: List[str] = []
            for _ in range(dc):
                d, pos = unpack_str16(p, pos)
                drives.append(d)

            with self._parser_lock:
                self._parser.max_payload = max(maxp, 1024)
            self.caps = DeviceCapabilities(
                proto_major=maj,
                proto_minor=mnr,
                max_payload=maxp,
                window_size=win,
                caps=CapFlag(caps_int),
                board_name=board,
                firmware_version=fw_ver,
                drives=drives,
            )

            if sync_time and (self.caps.caps & CapFlag.RTC):
                try:
                    self.set_time()
                except Exception:
                    pass
            return self.caps

    def close(self) -> None:
        self._rx_stop.set()
        self.transport.close()
        self._stop_rx_thread()
        with self._lock:
            self.caps = None
            self._clear_rx_state()

    def send_console_input(self, line: str, wait_ack: bool = False) -> None:
        """Send an interactive console line/command to firmware over CMD_CONSOLE_IN.

        Safe to call even while a blocking file transfer is active: if the client
        RPC lock is busy, transmits the frame atomically under _tx_lock without blocking.
        """
        payload = pack_str16(line)
        acquired = self._lock.acquire(blocking=False)
        if acquired:
            try:
                if wait_ack:
                    self._rpc(CmdId.CONSOLE_IN, payload, timeout=2.0)
                else:
                    seq = self._next_seq()
                    self._send(CmdId.CONSOLE_IN, seq, payload)
            finally:
                self._lock.release()
        else:
            seq = self._next_seq()
            self._send(CmdId.CONSOLE_IN, seq, payload)

    def __enter__(self) -> "EfmClient":
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def ping(self, nonce: bytes = b"EFM2") -> bytes:
        with self._lock:
            seq = self._next_seq()
            self._send(CmdId.PING, seq, nonce)
            return self._wait_cmd(CmdId.PING, seq)[0].payload

    def set_time(self, timestamp: Optional[int] = None) -> int:
        with self._lock:
            ts = int(time.time()) if timestamp is None else int(timestamp)
            seq = self._next_seq()
            self._send(CmdId.SET_TIME, seq, struct.pack("<q", ts))
            resp = self._wait_cmd(CmdId.SET_TIME, seq)[0]
            return struct.unpack_from("<q", resp.payload, 0)[0]

    # -------------------------------------------------------------------------
    # Drives & Filesystem Commands
    # -------------------------------------------------------------------------
    def list_drives(self) -> List[DriveInfo]:
        with self._lock:
            seq = self._next_seq()
            self._send(CmdId.LIST_DRIVES, seq)
            p = self._wait_cmd(CmdId.LIST_DRIVES, seq)[0].payload
            count = p[0]
            pos = 1
            out: List[DriveInfo] = []
            for _ in range(count):
                name, pos = unpack_str16(p, pos)
                fs_type, pos = unpack_str16(p, pos)
                mounted = bool(p[pos])
                pos += 1
                total_b, used_b = struct.unpack_from("<QQ", p, pos)
                pos += 16
                out.append(DriveInfo(name=name, fs_type=fs_type, mounted=mounted, total_bytes=total_b, used_bytes=used_b))
            return out

    def disk_info(self, drive: str = "sd0:") -> DriveInfo:
        with self._lock:
            seq = self._next_seq()
            self._send(CmdId.DISK_INFO, seq, pack_str16(drive))
            p = self._wait_cmd(CmdId.DISK_INFO, seq)[0].payload
            pos = 0
            name, pos = unpack_str16(p, pos)
            fs_type, pos = unpack_str16(p, pos)
            mounted = bool(p[pos])
            pos += 1
            total_b, used_b, _free_b = struct.unpack_from("<QQQ", p, pos)
            return DriveInfo(name=name, fs_type=fs_type, mounted=mounted, total_bytes=total_b, used_bytes=used_b)

    def list_dir(self, path: str) -> List[FileEntry]:
        with self._lock:
            seq = self._next_seq()
            self._send(CmdId.LIST_DIR, seq, pack_str16(path))
            frames = self._wait_cmd(CmdId.LIST_DIR, seq, timeout=15.0, allow_multi=True)
            entries: List[FileEntry] = []
            for fr in frames:
                p = fr.payload
                count = struct.unpack_from("<H", p, 0)[0]
                pos = 2
                for _ in range(count):
                    name, pos = unpack_str16(p, pos)
                    is_dir = bool(p[pos])
                    pos += 1
                    size, mtime = struct.unpack_from("<Qq", p, pos)
                    pos += 16
                    entries.append(FileEntry(name=name, is_dir=is_dir, size=size, mtime=mtime))
            return entries

    def mkdir(self, path: str, recursive: bool = True) -> None:
        with self._lock:
            seq = self._next_seq()
            self._send(CmdId.MKDIR, seq, pack_str16(path) + bytes([1 if recursive else 0]))
            self._wait_cmd(CmdId.MKDIR, seq)

    def delete(self, path: str, recursive: bool = True, progress_cb: Optional[ProgressCallback] = None) -> int:
        with self._lock:
            self._abort_flag.clear()
            seq = self._next_seq()
            self._send(CmdId.DELETE, seq, pack_str16(path) + bytes([1 if recursive else 0]))
            resp = self._wait_cmd(CmdId.DELETE, seq, timeout=60.0, progress_cb=progress_cb)[0]
            return struct.unpack_from("<I", resp.payload, 0)[0]

    def rename_move(self, src_path: str, dst_path: str, progress_cb: Optional[ProgressCallback] = None) -> None:
        with self._lock:
            self._abort_flag.clear()
            seq = self._next_seq()
            self._send(CmdId.RENAME_MOVE, seq, pack_str16(src_path) + pack_str16(dst_path))
            self._wait_cmd(CmdId.RENAME_MOVE, seq, timeout=60.0, progress_cb=progress_cb)

    def copy(self, src_path: str, dst_path: str, progress_cb: Optional[ProgressCallback] = None) -> Tuple[int, int]:
        with self._lock:
            self._abort_flag.clear()
            seq = self._next_seq()
            self._send(CmdId.COPY, seq, pack_str16(src_path) + pack_str16(dst_path))
            resp = self._wait_cmd(CmdId.COPY, seq, timeout=120.0, progress_cb=progress_cb)[0]
            copied_bytes, copied_items = struct.unpack_from("<QI", resp.payload, 0)
            return copied_bytes, copied_items

    # -------------------------------------------------------------------------
    # Sliding-Window Upload & Download (Resume, Compression, Abort)
    # -------------------------------------------------------------------------
    def _send_abort_and_drain(self) -> None:
        aseq = self._next_seq()
        self._send(CmdId.ABORT, aseq)
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            try:
                fr = self._pop_or_read_frame(timeout=0.3)
                if fr.cmd == CmdId.ABORT:
                    break
            except EfmCrcError:
                continue
            except TimeoutError:
                break
        self._clear_rx_state()
        self._abort_flag.clear()

    def upload_file(
        self,
        local_path: str,
        remote_path: str,
        resume_offset: int = 0,
        compress: bool = True,
        progress_cb: Optional[TransferProgressCallback] = None,
        pause_event: Optional[threading.Event] = None,
        abort_event: Optional[threading.Event] = None,
        atomic: bool = False,
    ) -> TransferProgress:
        with self._lock:
            self._abort_flag.clear()
            total_size = os.path.getsize(local_path)
            # Compute local whole-file CRC32 cleanly
            whole_crc = 0
            with open(local_path, "rb") as cf:
                while True:
                    blk = cf.read(65536)
                    if not blk:
                        break
                    whole_crc = crc32_ieee(blk) if whole_crc == 0 else (
                        __import__("zlib").crc32(blk, whole_crc) & 0xFFFFFFFF
                    )

            flags = 0x01 | (0x02 if resume_offset > 0 else 0x00) | (UPLOAD_FLAG_ATOMIC if (atomic and resume_offset == 0) else 0x00)
            start_ack = self._rpc(
                CmdId.UPLOAD_START,
                pack_str16(remote_path) + struct.pack("<QQB", total_size, resume_offset, flags),
                timeout=10.0,
            )[0]
            accepted_offset, chunk_data_size, win_size = struct.unpack_from("<QHB", start_ack.payload, 0)
            win_size = max(1, win_size)

            use_comp = bool(compress and self.supports_compression)
            offset = accepted_offset
            confirmed_bytes = accepted_offset
            wire_bytes_total = 0
            raw_bytes_total = 0
            t_start = time.monotonic()
            # seq -> [offset, raw_payload, wire_len, sent_ts, retries]
            inflight: Dict[int, list] = {}
            eof_read = (offset >= total_size)

            def _should_abort() -> bool:
                return self._abort_flag.is_set() or (abort_event is not None and abort_event.is_set())

            def _emit_prog() -> TransferProgress:
                elapsed = max(1e-4, time.monotonic() - t_start)
                session_done = max(0, confirmed_bytes - accepted_offset)
                speed = session_done / elapsed
                rem_bytes = max(0, total_size - confirmed_bytes)
                eta = (rem_bytes / speed) if speed > 1.0 else 0.0
                tp = TransferProgress(
                    done_bytes=confirmed_bytes,
                    total_bytes=total_size,
                    speed_bps=speed,
                    eta_seconds=eta,
                    wire_bytes=wire_bytes_total,
                    raw_bytes=raw_bytes_total,
                )
                if progress_cb is not None:
                    progress_cb(tp)
                return tp

            with open(local_path, "rb") as f:
                if accepted_offset > 0:
                    f.seek(accepted_offset)

                while not eof_read or inflight:
                    if _should_abort():
                        self._send_abort_and_drain()
                        raise EfmAbortedError("Upload aborted")

                    if pause_event is not None and not pause_event.is_set():
                        while not pause_event.is_set():
                            if _should_abort():
                                self._send_abort_and_drain()
                                raise EfmAbortedError("Upload aborted while paused")
                            time.sleep(0.05)

                    # 1. Fill sliding window
                    while not eof_read and len(inflight) < win_size:
                        if _should_abort():
                            self._send_abort_and_drain()
                            raise EfmAbortedError("Upload aborted")
                        data = f.read(chunk_data_size)
                        if not data:
                            eof_read = True
                            break
                        cseq = self._next_seq()
                        raw_payload = struct.pack("<Q", offset) + data
                        _, wire_len = self._send(CmdId.UPLOAD_DATA, cseq, raw_payload, compress=use_comp)
                        inflight[cseq] = [offset, raw_payload, wire_len, time.monotonic(), 0, len(data)]
                        wire_bytes_total += wire_len
                        raw_bytes_total += len(raw_payload)
                        offset += len(data)
                        if offset >= total_size:
                            eof_read = True

                    if not inflight:
                        break

                    # 2. Drain available ACKs / NACKs
                    while inflight:
                        wait_s = 0.002 if (not eof_read and len(inflight) < win_size) else 0.1
                        try:
                            fr = self._pop_or_read_frame(timeout=wait_s)
                        except TimeoutError:
                            break
                        except EfmCrcError:
                            continue

                        if fr.cmd == CmdId.UPLOAD_DATA:
                            if fr.is_ack:
                                acked_seq, contig_off = struct.unpack_from("<HQ", fr.payload, 0)
                                inflight.pop(acked_seq, None)
                                if contig_off > confirmed_bytes:
                                    confirmed_bytes = min(total_size, contig_off)
                                else:
                                    # Fallback when earlier packet in window is being retransmitted
                                    min_inflight = min((v[0] for v in inflight.values()), default=offset)
                                    confirmed_bytes = max(confirmed_bytes, min(total_size, min_inflight))
                                _emit_prog()
                            elif fr.is_nack:
                                entry = inflight.get(fr.seq)
                                if entry is not None:
                                    entry[4] += 1
                                    if entry[4] > 6:
                                        code, msg = parse_nack_payload(fr.payload)
                                        raise EfmCommandError(code, f"Upload chunk retry limit: {msg}")
                                    self._send(CmdId.UPLOAD_DATA, fr.seq, entry[1], compress=use_comp)
                                    entry[3] = time.monotonic()

                    # 3. Retransmit timed-out packets
                    now = time.monotonic()
                    for cseq, entry in list(inflight.items()):
                        if now - entry[3] > max(1.5, self.default_timeout * 0.5):
                            entry[4] += 1
                            if entry[4] > 6:
                                self._send_abort_and_drain()
                                raise TimeoutError(f"Upload chunk seq={cseq} timed out after retries")
                            self._send(CmdId.UPLOAD_DATA, cseq, entry[1], compress=use_comp)
                            entry[3] = now

            finish_seq = self._next_seq()
            self._send(CmdId.UPLOAD_FINISH, finish_seq, struct.pack("<QBI", total_size, 1, whole_crc))
            self._wait_cmd(CmdId.UPLOAD_FINISH, finish_seq, timeout=30.0)
            confirmed_bytes = total_size
            return _emit_prog()

    def upload_bytes(
        self,
        data: bytes,
        remote_path: str,
        compress: bool = True,
        progress_cb: Optional[TransferProgressCallback] = None,
        atomic: bool = False,
    ) -> TransferProgress:
        import tempfile

        with tempfile.NamedTemporaryFile(delete=False) as tf:
            tf.write(data)
            tmp_path = tf.name
        try:
            return self.upload_file(tmp_path, remote_path, compress=compress, progress_cb=progress_cb, atomic=atomic)
        finally:
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    def download_file(
        self,
        remote_path: str,
        local_path: str,
        resume: bool = False,
        compress: bool = True,
        progress_cb: Optional[TransferProgressCallback] = None,
        pause_event: Optional[threading.Event] = None,
        abort_event: Optional[threading.Event] = None,
    ) -> TransferProgress:
        with self._lock:
            self._abort_flag.clear()
            start_off = 0
            if resume and os.path.isfile(local_path):
                start_off = os.path.getsize(local_path)

            flags = 0x01 if (compress and self.supports_compression) else 0x00
            start_ack = self._rpc(
                CmdId.DOWNLOAD_START,
                pack_str16(remote_path) + struct.pack("<QB", start_off, flags),
                timeout=10.0,
            )[0]
            total_size, accepted_off, _chunk_sz, _win_sz = struct.unpack_from("<QQHB", start_ack.payload, 0)

            parent_dir = os.path.dirname(os.path.abspath(local_path))
            if parent_dir:
                os.makedirs(parent_dir, exist_ok=True)

            mode = "r+b" if (accepted_off > 0 and os.path.isfile(local_path)) else "wb"
            t_start = time.monotonic()
            next_write_off = accepted_off
            ooo_buf: Dict[int, bytes] = {}
            seen_offsets = set()
            wire_bytes_total = 0
            raw_bytes_total = 0

            def _should_abort() -> bool:
                return self._abort_flag.is_set() or (abort_event is not None and abort_event.is_set())

            def _emit_prog() -> TransferProgress:
                elapsed = max(1e-4, time.monotonic() - t_start)
                session_done = max(0, next_write_off - accepted_off)
                speed = session_done / elapsed
                rem_bytes = max(0, total_size - next_write_off)
                eta = (rem_bytes / speed) if speed > 1.0 else 0.0
                tp = TransferProgress(
                    done_bytes=next_write_off,
                    total_bytes=total_size,
                    speed_bps=speed,
                    eta_seconds=eta,
                    wire_bytes=wire_bytes_total,
                    raw_bytes=raw_bytes_total,
                )
                if progress_cb is not None:
                    progress_cb(tp)
                return tp

            with open(local_path, mode) as f:
                if accepted_off > 0:
                    f.seek(accepted_off)
                    f.truncate(accepted_off)

                while True:
                    if _should_abort():
                        f.flush()
                        self._send_abort_and_drain()
                        raise EfmAbortedError("Download aborted")

                    if pause_event is not None and not pause_event.is_set():
                        while not pause_event.is_set():
                            if _should_abort():
                                f.flush()
                                self._send_abort_and_drain()
                                raise EfmAbortedError("Download aborted while paused")
                            time.sleep(0.05)

                    try:
                        fr = self._pop_or_read_frame(timeout=max(2.0, self.default_timeout))
                    except EfmCrcError as exc:
                        # Request immediate selective retransmit on CRC failure
                        self._send(
                            CmdId.DOWNLOAD_DATA,
                            exc.seq,
                            struct.pack("<Q", next_write_off),
                            flags=FLAG_IS_NACK,
                        )
                        continue

                    if fr.cmd == CmdId.ABORT:
                        raise EfmAbortedError("Download aborted")

                    if fr.cmd != CmdId.DOWNLOAD_DATA:
                        continue

                    if fr.is_nack:
                        code, msg = parse_nack_payload(fr.payload)
                        raise EfmCommandError(code, msg)

                    if not fr.has_more:
                        # EOF marker
                        while next_write_off in ooo_buf:
                            blk = ooo_buf.pop(next_write_off)
                            f.write(blk)
                            next_write_off += len(blk)
                        f.flush()
                        break

                    chunk_off = struct.unpack_from("<Q", fr.payload, 0)[0]
                    data = fr.payload[8:]
                    # Immediately ACK this chunk back to firmware
                    self._send(
                        CmdId.DOWNLOAD_DATA,
                        fr.seq,
                        struct.pack("<QI", chunk_off, len(data)),
                        flags=FLAG_IS_ACK,
                    )

                    if chunk_off >= next_write_off and chunk_off not in seen_offsets:
                        seen_offsets.add(chunk_off)
                        wire_bytes_total += fr.wire_payload_len
                        raw_bytes_total += len(fr.payload)
                        if chunk_off == next_write_off:
                            f.write(data)
                            next_write_off += len(data)
                            while next_write_off in ooo_buf:
                                blk = ooo_buf.pop(next_write_off)
                                f.write(blk)
                                next_write_off += len(blk)
                        else:
                            ooo_buf[chunk_off] = data
                        _emit_prog()

            return _emit_prog()

    def download_bytes(
        self,
        remote_path: str,
        compress: bool = True,
        progress_cb: Optional[TransferProgressCallback] = None,
    ) -> bytes:
        import tempfile

        fd, tmp_path = tempfile.mkstemp()
        os.close(fd)
        try:
            self.download_file(remote_path, tmp_path, compress=compress, progress_cb=progress_cb)
            with open(tmp_path, "rb") as f:
                return f.read()
        finally:
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    def upload_dir(
        self,
        local_dir: str,
        remote_dir: str,
        compress: bool = True,
        progress_cb: Optional[Callable[[str, TransferProgress], None]] = None,
        atomic: bool = False,
    ) -> Tuple[int, int]:
        """Recursively upload a local directory tree to remote_dir."""
        files_done = 0
        bytes_done = 0
        self.mkdir(remote_dir, recursive=True)
        for root, dirs, files in os.walk(local_dir):
            rel = os.path.relpath(root, local_dir).replace("\\", "/")
            target_dir = remote_dir if rel == "." else f"{remote_dir.rstrip('/')}/{rel}"
            self.mkdir(target_dir, recursive=True)
            for d in dirs:
                self.mkdir(f"{target_dir.rstrip('/')}/{d}", recursive=True)
            for fname in files:
                lpath = os.path.join(root, fname)
                rpath = f"{target_dir.rstrip('/')}/{fname}"
                tp = self.upload_file(
                    lpath,
                    rpath,
                    compress=compress,
                    progress_cb=(lambda p, rp=rpath: progress_cb(rp, p)) if progress_cb else None,
                    atomic=atomic,
                )
                files_done += 1
                bytes_done += tp.total_bytes
        return files_done, bytes_done

    def download_dir(
        self,
        remote_dir: str,
        local_dir: str,
        compress: bool = True,
        progress_cb: Optional[Callable[[str, TransferProgress], None]] = None,
    ) -> Tuple[int, int]:
        """Recursively download a remote directory tree to local_dir."""
        files_done = 0
        bytes_done = 0
        stack = [(remote_dir, local_dir)]
        while stack:
            rdir, ldir = stack.pop()
            os.makedirs(ldir, exist_ok=True)
            for entry in self.list_dir(rdir):
                rchild = f"{rdir.rstrip('/')}/{entry.name}" if not rdir.endswith(":") else f"{rdir}/{entry.name}"
                lchild = os.path.join(ldir, entry.name)
                if entry.is_dir:
                    stack.append((rchild, lchild))
                else:
                    tp = self.download_file(
                        rchild,
                        lchild,
                        compress=compress,
                        progress_cb=(lambda p, rp=rchild: progress_cb(rp, p)) if progress_cb else None,
                    )
                    files_done += 1
                    bytes_done += tp.total_bytes
        return files_done, bytes_done

    # -------------------------------------------------------------------------
    # Search, Hash, Tail, OTA, Diag, Unmount/Remount
    # -------------------------------------------------------------------------
    def search(
        self,
        root_path: str = "sd0:/",
        name_substr: str = "",
        ext_filter: str = "",
        min_size: int = 0,
        max_size: int = 0xFFFFFFFFFFFFFFFF,
        max_results: int = 0,
    ) -> Tuple[List[SearchMatch], bool]:
        with self._lock:
            self._abort_flag.clear()
            seq = self._next_seq()
            payload = (
                pack_str16(root_path)
                + pack_str16(name_substr)
                + pack_str16(ext_filter)
                + struct.pack("<QQI", min_size, max_size, max_results)
            )
            self._send(CmdId.SEARCH, seq, payload)
            frames = self._wait_cmd(CmdId.SEARCH, seq, timeout=60.0, allow_multi=True)
            matches: List[SearchMatch] = []
            truncated = False
            for idx, fr in enumerate(frames):
                p = fr.payload
                count = struct.unpack_from("<H", p, 0)[0]
                pos = 2
                for _ in range(count):
                    fpath, pos = unpack_str16(p, pos)
                    is_d = bool(p[pos])
                    pos += 1
                    sz, mt = struct.unpack_from("<Qq", p, pos)
                    pos += 16
                    matches.append(SearchMatch(path=fpath, is_dir=is_d, size=sz, mtime=mt))
                if idx == len(frames) - 1 and pos + 5 <= len(p):
                    _tot_matched, trunc_b = struct.unpack_from("<IB", p, pos)
                    truncated = bool(trunc_b)
            return matches, truncated

    def hash_file(
        self,
        remote_path: str,
        algo: str = "crc32",
        progress_cb: Optional[ProgressCallback] = None,
    ) -> HashResult:
        algo_l = algo.lower()
        if algo_l == "crc32":
            algo_id = 0
        elif algo_l in ("sha256", "sha-256"):
            algo_id = 1
        else:
            raise ValueError(f"Unsupported hash algorithm: {algo}")

        with self._lock:
            self._abort_flag.clear()
            seq = self._next_seq()
            self._send(CmdId.HASH, seq, pack_str16(remote_path) + bytes([algo_id]))
            p = self._wait_cmd(CmdId.HASH, seq, timeout=120.0, progress_cb=progress_cb)[0].payload
            _alg, dlen = p[0], p[1]
            digest = p[2 : 2 + dlen]
            fsize = struct.unpack_from("<Q", p, 2 + dlen)[0]
            if algo_id == 0:
                val = struct.unpack_from("<I", digest, 0)[0]
                hex_str = f"{val:08x}"
            else:
                hex_str = digest.hex()
            return HashResult(algo=algo_l, digest_hex=hex_str, digest_bytes=digest, file_size=fsize)

    def read_tail(self, remote_path: str, offset: int = 0, max_bytes: int = 0) -> TailChunk:
        with self._lock:
            seq = self._next_seq()
            self._send(CmdId.READ_TAIL, seq, pack_str16(remote_path) + struct.pack("<QI", offset, max_bytes))
            p = self._wait_cmd(CmdId.READ_TAIL, seq, timeout=10.0)[0].payload
            fsize, actual_off, trunc_b = struct.unpack_from("<QQB", p, 0)
            return TailChunk(file_size=fsize, actual_offset=actual_off, truncated=bool(trunc_b), data=p[17:])

    def ota_flash(
        self,
        remote_bin_path: str,
        reboot: bool = True,
        progress_cb: Optional[ProgressCallback] = None,
    ) -> Tuple[int, bool]:
        with self._lock:
            self._abort_flag.clear()
            seq = self._next_seq()
            self._send(CmdId.OTA_FLASH, seq, pack_str16(remote_bin_path) + bytes([1 if reboot else 0]))
            p = self._wait_cmd(CmdId.OTA_FLASH, seq, timeout=180.0, progress_cb=progress_cb)[0].payload
            flashed_bytes, rebooting = struct.unpack_from("<QB", p, 0)
            return flashed_bytes, bool(rebooting)

    def diag_info(self) -> DiagInfo:
        with self._lock:
            seq = self._next_seq()
            self._send(CmdId.DIAG_INFO, seq)
            p = self._wait_cmd(CmdId.DIAG_INFO, seq)[0].payload
            pos = 0
            arch, pos = unpack_str16(p, pos)
            chip, pos = unpack_str16(p, pos)
            mhz, cores, htot, hfree, ptot, pfree, sd_m = struct.unpack_from("<IBIIIIB", p, pos)
            pos += 22
            sd_type, pos = unpack_str16(p, pos)
            sd_hz = struct.unpack_from("<I", p, pos)[0]
            pos += 4
            sd_fs, pos = unpack_str16(p, pos)
            flash_fs, pos = unpack_str16(p, pos)
            uptime_ms, wifi_c = struct.unpack_from("<QB", p, pos)
            pos += 9
            wifi_ip, pos = unpack_str16(p, pos)
            return DiagInfo(
                arch=arch,
                chip_model=chip,
                cpu_mhz=mhz,
                cores=cores,
                heap_total=htot,
                heap_free=hfree,
                psram_total=ptot,
                psram_free=pfree,
                sd_mounted=bool(sd_m),
                sd_card_type=sd_type,
                sd_spi_hz=sd_hz,
                sd_fs_type=sd_fs,
                flash_fs_type=flash_fs,
                uptime_ms=uptime_ms,
                wifi_connected=bool(wifi_c),
                wifi_ip=wifi_ip,
            )

    def unmount(self, drive: str = "sd0:") -> None:
        with self._lock:
            seq = self._next_seq()
            self._send(CmdId.UNMOUNT, seq, pack_str16(drive))
            self._wait_cmd(CmdId.UNMOUNT, seq)

    def remount(self, drive: str = "sd0:") -> Tuple[bool, str]:
        with self._lock:
            seq = self._next_seq()
            self._send(CmdId.REMOUNT, seq, pack_str16(drive))
            p = self._wait_cmd(CmdId.REMOUNT, seq, timeout=10.0)[0].payload
            mounted = bool(p[0])
            card_type, _ = unpack_str16(p, 1)
            return mounted, card_type

    # -------------------------------------------------------------------------
    # Delta Sync
    # -------------------------------------------------------------------------
    def delta_hashes(self, remote_path: str, block_size: int = 4096) -> List[DeltaBlockHash]:
        with self._lock:
            seq = self._next_seq()
            self._send(CmdId.DELTA_HASHES, seq, pack_str16(remote_path) + struct.pack("<I", block_size))
            frames = self._wait_cmd(CmdId.DELTA_HASHES, seq, timeout=30.0, allow_multi=True)
            blocks: List[DeltaBlockHash] = []
            cur_offset = 0
            for fr in frames:
                p = fr.payload
                if len(p) < 18:
                    continue
                _total_sz, _blk_sz, start_idx, count = struct.unpack_from("<QIIH", p, 0)
                pos = 18
                for i in range(count):
                    blen, bcrc, sha8 = struct.unpack_from("<II8s", p, pos)
                    pos += 16
                    blocks.append(
                        DeltaBlockHash(
                            index=start_idx + i,
                            offset=cur_offset,
                            length=blen,
                            crc32=bcrc,
                            sha_prefix=sha8,
                        )
                    )
                    cur_offset += blen
            return blocks

    def delta_patch_start(self, remote_path: str, new_size: int, whole_crc32: int) -> None:
        with self._lock:
            seq = self._next_seq()
            payload = pack_str16(remote_path) + struct.pack("<QI", new_size, whole_crc32 & 0xFFFFFFFF)
            self._send(CmdId.DELTA_PATCH_START, seq, payload)
            self._wait_cmd(CmdId.DELTA_PATCH_START, seq, timeout=15.0)

    def delta_patch_op(self, ops: List[DeltaOp], compress: bool = True) -> Tuple[int, int]:
        with self._lock:
            body = bytearray(struct.pack("<H", len(ops)))
            for op in ops:
                if op.op_type == 0:
                    body.extend(struct.pack("<BQI", 0, op.old_offset, op.length))
                elif op.op_type == 1:
                    body.extend(struct.pack("<BI", 1, len(op.data)) + op.data)
                else:
                    raise ValueError(f"Unsupported DeltaOp type: {op.op_type}")
            seq = self._next_seq()
            _, wire_len = self._send(CmdId.DELTA_PATCH_OP, seq, bytes(body), compress=compress)
            p = self._wait_cmd(CmdId.DELTA_PATCH_OP, seq, timeout=20.0)[0].payload
            staged = struct.unpack_from("<Q", p, 0)[0]
            return staged, wire_len

    def delta_patch_finish(self) -> Tuple[int, int]:
        with self._lock:
            seq = self._next_seq()
            self._send(CmdId.DELTA_PATCH_FINISH, seq)
            p = self._wait_cmd(CmdId.DELTA_PATCH_FINISH, seq, timeout=30.0)[0].payload
            return struct.unpack_from("<QI", p, 0)

    def delta_push(
        self,
        local_path: str,
        remote_path: str,
        block_size: int = 4096,
        compress: bool = True,
        progress_cb: Optional[ProgressCallback] = None,
    ) -> DeltaStats:
        return delta_push_file(
            self,
            local_path=local_path,
            remote_path=remote_path,
            block_size=block_size,
            compress=compress,
            progress_cb=progress_cb,
        )
