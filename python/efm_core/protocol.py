"""EFM Binary Protocol v2 framing, CRC32, compression, and binary codecs."""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from enum import IntEnum, IntFlag
from typing import Callable, Optional, Tuple

FRAME_MAGIC = b"\xEF\x4D"
PROTO_VER_MAJOR = 2
PROTO_VER_MINOR = 6

FLAG_IS_NACK = 0x01
FLAG_IS_ACK = 0x02
FLAG_HAS_MORE = 0x04
FLAG_COMPRESSED = 0x08

UPLOAD_FLAG_OVERWRITE = 0x01
UPLOAD_FLAG_RESUME = 0x02
UPLOAD_FLAG_ATOMIC = 0x04

HEADER_STRUCT = struct.Struct("<2sBBHH")  # magic(2), vf(1), cmd(1), seq(2), len(2)
CRC_STRUCT = struct.Struct("<I")


class CmdId(IntEnum):
    HELLO = 0x01
    PING = 0x02
    SET_TIME = 0x03
    ABORT = 0x04

    LIST_DRIVES = 0x10
    DISK_INFO = 0x11
    LIST_DIR = 0x12
    MKDIR = 0x13
    DELETE = 0x14
    RENAME_MOVE = 0x15
    COPY = 0x16

    UPLOAD_START = 0x20
    UPLOAD_DATA = 0x21
    UPLOAD_FINISH = 0x22
    DOWNLOAD_START = 0x23
    DOWNLOAD_DATA = 0x24
    DELTA_HASHES = 0x25
    DELTA_PATCH_START = 0x26
    DELTA_PATCH_OP = 0x27
    DELTA_PATCH_FINISH = 0x28

    SEARCH = 0x30
    HASH = 0x31
    READ_TAIL = 0x32

    OTA_FLASH = 0x40
    DIAG_INFO = 0x41
    UNMOUNT = 0x43
    REMOUNT = 0x44

    LOG_TEXT = 0x50
    CONSOLE_IN = 0x51

    PROGRESS = 0x7E


class ErrCode(IntEnum):
    OK = 0x00
    UNKNOWN_CMD = 0x01
    INVALID_ARGS = 0x02
    BAD_CRC = 0x03
    NOT_FOUND = 0x04
    ALREADY_EXISTS = 0x05
    NOT_DIR = 0x06
    IS_DIR = 0x07
    NO_SPACE = 0x08
    IO = 0x09
    NOT_MOUNTED = 0x0A
    UNSUPPORTED = 0x0B
    ABORTED = 0x0C
    BUSY = 0x0D
    OTA_FAILED = 0x0E
    PERMISSION = 0x0F


class CapFlag(IntFlag):
    PSRAM = 1 << 0
    DUAL_CORE = 1 << 1
    COMPRESSION = 1 << 2
    WIFI = 1 << 3
    BT_SPP = 1 << 4
    BLE = 1 << 5
    LITTLEFS = 1 << 6
    SPIFFS = 1 << 7
    OTA = 1 << 8
    SHA256 = 1 << 9
    RTC = 1 << 10
    NATIVE_USB = 1 << 11
    STREAM_MUX = 1 << 12
    ATOMIC_UPLOAD = 1 << 13
    DELTA_SYNC = 1 << 16
    SD_MMC = 1 << 21
    EXFAT = 1 << 22


class EfmError(Exception):
    """Base exception for Embedded File Manager."""


class EfmProtocolError(EfmError):
    """Frame encoding/decoding or sequence error."""


class EfmCrcError(EfmProtocolError):
    """Corrupted frame CRC32 detected."""

    def __init__(self, cmd: int = 0, seq: int = 0, message: str = "Frame CRC mismatch"):
        super().__init__(message)
        self.cmd = cmd
        self.seq = seq


class EfmCommandError(EfmError):
    """Device returned a NACK error response."""

    def __init__(self, code: int, message: str = ""):
        try:
            self.code = ErrCode(code)
            name = self.code.name
        except ValueError:
            self.code = ErrCode.IO
            name = f"ERR_{code:#x}"
        self.raw_code = code
        self.device_message = message
        super().__init__(f"{name} ({code:#04x}): {message}")


class EfmAbortedError(EfmCommandError):
    """Operation aborted by user or client."""

    def __init__(self, message: str = "Aborted"):
        super().__init__(ErrCode.ABORTED, message)


def crc32_ieee(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def pack_str16(text: str) -> bytes:
    raw = text.encode("utf-8")
    if len(raw) > 65535:
        raise ValueError("str16 exceeds 65535 bytes")
    return struct.pack("<H", len(raw)) + raw


def unpack_str16(buf: bytes, pos: int) -> Tuple[str, int]:
    if pos + 2 > len(buf):
        raise EfmProtocolError("Truncated str16 length")
    n = struct.unpack_from("<H", buf, pos)[0]
    pos += 2
    if pos + n > len(buf):
        raise EfmProtocolError("Truncated str16 body")
    return buf[pos : pos + n].decode("utf-8", errors="replace"), pos + n


@dataclass
class Frame:
    cmd: int
    seq: int
    payload: bytes
    flags: int = 0
    was_compressed: bool = False
    wire_payload_len: int = 0

    @property
    def is_ack(self) -> bool:
        return bool(self.flags & FLAG_IS_ACK)

    @property
    def is_nack(self) -> bool:
        return bool(self.flags & FLAG_IS_NACK)

    @property
    def has_more(self) -> bool:
        return bool(self.flags & FLAG_HAS_MORE)

    @property
    def is_compressed(self) -> bool:
        return bool(self.flags & FLAG_COMPRESSED)


def encode_frame(
    cmd: int,
    seq: int,
    payload: bytes = b"",
    flags: int = 0,
    compress: bool = False,
    min_compress_len: int = 64,
) -> Tuple[bytes, bool, int]:
    """Encode a Protocol v2 frame. Returns (wire_bytes, compressed_used, wire_payload_len)."""
    wire_payload = payload
    compressed_used = False

    if compress and len(payload) >= min_compress_len:
        comp = zlib.compress(payload, level=6)
        if len(comp) < len(payload):
            wire_payload = comp
            compressed_used = True

    base_flags = (flags & 0x0F) | (FLAG_COMPRESSED if compressed_used else 0)
    wire_flags = (PROTO_VER_MAJOR << 4) | base_flags
    out_len = len(wire_payload)
    if out_len > 65535:
        raise EfmProtocolError(f"Payload length {out_len} exceeds u16 limit")

    header = HEADER_STRUCT.pack(FRAME_MAGIC, wire_flags, cmd & 0xFF, seq & 0xFFFF, out_len)
    crc_val = crc32_ieee(header[2:] + wire_payload)
    return header + wire_payload + CRC_STRUCT.pack(crc_val), compressed_used, out_len


def parse_nack_payload(payload: bytes) -> Tuple[int, str]:
    if not payload:
        return int(ErrCode.IO), "Unknown error"
    code = payload[0]
    msg = ""
    if len(payload) >= 3:
        try:
            msg, _ = unpack_str16(payload, 1)
        except EfmProtocolError:
            msg = ""
    return code, msg


class FrameStreamParser:
    """Incremental streaming frame parser with magic resync, CRC32 validation, and raw stream demux."""

    def __init__(
        self,
        max_payload: int = 65535,
        on_raw_bytes: Optional[Callable[[bytes], None]] = None,
    ):
        self._buf = bytearray()
        self.max_payload = max_payload
        self._on_raw_bytes = on_raw_bytes

    def feed(self, data: bytes) -> None:
        if data:
            self._buf.extend(data)

    def clear(self) -> None:
        self._buf.clear()

    def pop_frame(self) -> Frame | None:
        """Pop the next valid Frame, or raise EfmCrcError on corrupted frame."""
        while True:
            idx = self._buf.find(FRAME_MAGIC)
            if idx < 0:
                # Keep trailing 0xEF if it could be start of next MAGIC
                if self._buf.endswith(b"\xEF"):
                    if len(self._buf) > 1:
                        if self._on_raw_bytes is not None:
                            self._on_raw_bytes(bytes(self._buf[:-1]))
                        del self._buf[:-1]
                else:
                    if self._buf and self._on_raw_bytes is not None:
                        self._on_raw_bytes(bytes(self._buf))
                    self._buf.clear()
                return None

            if idx > 0:
                if self._on_raw_bytes is not None:
                    self._on_raw_bytes(bytes(self._buf[:idx]))
                del self._buf[:idx]

            if len(self._buf) < HEADER_STRUCT.size:
                return None

            _, vf, cmd, seq, plen = HEADER_STRUCT.unpack_from(self._buf, 0)
            ver = (vf >> 4) & 0x0F
            flags = vf & 0x0F

            if ver != PROTO_VER_MAJOR or plen > self.max_payload:
                # False magic sync or corrupt header; advance past first byte and resync
                del self._buf[0]
                continue

            total_len = HEADER_STRUCT.size + plen + CRC_STRUCT.size
            if len(self._buf) < total_len:
                return None

            frame_bytes = bytes(self._buf[:total_len])
            del self._buf[:total_len]

            crc_rx = CRC_STRUCT.unpack_from(frame_bytes, HEADER_STRUCT.size + plen)[0]
            crc_calc = crc32_ieee(frame_bytes[2 : HEADER_STRUCT.size + plen])
            if crc_rx != crc_calc:
                raise EfmCrcError(cmd=cmd, seq=seq, message=f"CRC mismatch: rx={crc_rx:#010x} calc={crc_calc:#010x}")

            raw_payload = frame_bytes[HEADER_STRUCT.size : HEADER_STRUCT.size + plen]
            was_compressed = bool(flags & FLAG_COMPRESSED)
            if was_compressed:
                try:
                    payload = zlib.decompress(raw_payload)
                except zlib.error as exc:
                    raise EfmProtocolError(f"Decompression failed: {exc}") from exc
            else:
                payload = raw_payload

            return Frame(
                cmd=cmd,
                seq=seq,
                payload=payload,
                flags=flags,
                was_compressed=was_compressed,
                wire_payload_len=plen,
            )
