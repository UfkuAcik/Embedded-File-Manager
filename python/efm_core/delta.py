"""Block-based rsync/delta computation and incremental patcher for EFM."""

from __future__ import annotations

import hashlib
import os
import zlib
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple


@dataclass
class DeltaBlockHash:
    index: int
    offset: int
    length: int
    crc32: int
    sha_prefix: bytes  # first 8 bytes of SHA-256


@dataclass
class DeltaOp:
    op_type: int  # 0 = COPY_OLD, 1 = LITERAL
    old_offset: int = 0
    length: int = 0
    data: bytes = b""


@dataclass
class DeltaStats:
    total_bytes: int
    copied_bytes: int
    literal_bytes: int
    wire_bytes: int
    blocks_reused: int
    blocks_total: int

    @property
    def savings_ratio(self) -> float:
        if self.total_bytes == 0:
            return 0.0
        return max(0.0, 1.0 - (self.literal_bytes / self.total_bytes))


def compute_delta_ops(
    local_path: str,
    remote_blocks: List[DeltaBlockHash],
    block_size: int = 4096,
) -> Tuple[List[DeltaOp], int, int, int, int]:
    """Compute minimal COPY_OLD and LITERAL patch operations for local_path.

    Returns (ops, total_size, whole_crc32, copied_bytes, literal_bytes).
    Matches blocks both by position and out-of-position map (insertions/shifts).
    """
    sig_map: dict[Tuple[int, bytes], DeltaBlockHash] = {}
    for blk in remote_blocks:
        key = (blk.crc32, blk.sha_prefix)
        if key not in sig_map:
            sig_map[key] = blk

    ops: List[DeltaOp] = []
    whole_crc = 0
    total_size = os.path.getsize(local_path)
    copied = 0
    literal = 0

    with open(local_path, "rb") as f:
        idx = 0
        while True:
            chunk = f.read(block_size)
            if not chunk:
                break
            whole_crc = zlib.crc32(chunk, whole_crc) & 0xFFFFFFFF
            bcrc = zlib.crc32(chunk) & 0xFFFFFFFF
            bsha8 = hashlib.sha256(chunk).digest()[:8]

            matched: Optional[DeltaBlockHash] = None
            if idx < len(remote_blocks):
                cand = remote_blocks[idx]
                if cand.length == len(chunk) and cand.crc32 == bcrc and cand.sha_prefix == bsha8:
                    matched = cand
            if matched is None:
                cand2 = sig_map.get((bcrc, bsha8))
                if cand2 is not None and cand2.length == len(chunk):
                    matched = cand2

            if matched is not None:
                # Coalesce contiguous COPY_OLD runs
                if ops and ops[-1].op_type == 0 and (ops[-1].old_offset + ops[-1].length == matched.offset):
                    ops[-1].length += len(chunk)
                else:
                    ops.append(DeltaOp(op_type=0, old_offset=matched.offset, length=len(chunk)))
                copied += len(chunk)
            else:
                ops.append(DeltaOp(op_type=1, length=len(chunk), data=chunk))
                literal += len(chunk)
            idx += 1

    return ops, total_size, whole_crc, copied, literal


def delta_push_file(
    client,
    local_path: str,
    remote_path: str,
    block_size: int = 4096,
    compress: bool = True,
    progress_cb: Optional[Callable[[int, int], None]] = None,
) -> DeltaStats:
    """Apply block-based delta update from local_path to remote_path (with automatic full upload fallback)."""
    from .protocol import CapFlag, EfmCommandError, ErrCode

    total_size = os.path.getsize(local_path)
    can_delta = bool(client.caps and (client.caps.caps & CapFlag.DELTA_SYNC))
    if not can_delta or total_size == 0:
        tp = client.upload_file(local_path, remote_path, compress=compress, atomic=True)
        return DeltaStats(
            total_bytes=total_size,
            copied_bytes=0,
            literal_bytes=total_size,
            wire_bytes=tp.wire_bytes,
            blocks_reused=0,
            blocks_total=max(1, (total_size + block_size - 1) // block_size),
        )

    try:
        remote_blocks = client.delta_hashes(remote_path, block_size=block_size)
    except EfmCommandError as exc:
        if exc.code == ErrCode.NOT_FOUND:
            tp = client.upload_file(local_path, remote_path, compress=compress, atomic=True)
            return DeltaStats(
                total_bytes=total_size,
                copied_bytes=0,
                literal_bytes=total_size,
                wire_bytes=tp.wire_bytes,
                blocks_reused=0,
                blocks_total=max(1, (total_size + block_size - 1) // block_size),
            )
        raise

    if not remote_blocks:
        tp = client.upload_file(local_path, remote_path, compress=compress, atomic=True)
        return DeltaStats(
            total_bytes=total_size,
            copied_bytes=0,
            literal_bytes=total_size,
            wire_bytes=tp.wire_bytes,
            blocks_reused=0,
            blocks_total=1,
        )

    ops, total_size, whole_crc, copied, literal = compute_delta_ops(local_path, remote_blocks, block_size=block_size)
    blocks_total = max(1, (total_size + block_size - 1) // block_size)
    blocks_reused = copied // block_size

    client.delta_patch_start(remote_path, total_size, whole_crc)
    max_lit = max(512, (client.caps.max_payload - 64) if client.caps else 2048)
    wire_total = 0
    staged = 0

    for op in ops:
        if op.op_type == 0:
            staged, wl = client.delta_patch_op([op], compress=compress)
            wire_total += wl
            if progress_cb:
                progress_cb(staged, total_size)
        else:
            pos = 0
            while pos < len(op.data):
                piece = op.data[pos : pos + max_lit]
                sub_op = DeltaOp(op_type=1, length=len(piece), data=piece)
                staged, wl = client.delta_patch_op([sub_op], compress=compress)
                wire_total += wl
                pos += len(piece)
                if progress_cb:
                    progress_cb(staged, total_size)

    client.delta_patch_finish()
    if progress_cb:
        progress_cb(total_size, total_size)

    return DeltaStats(
        total_bytes=total_size,
        copied_bytes=copied,
        literal_bytes=literal,
        wire_bytes=wire_total,
        blocks_reused=blocks_reused,
        blocks_total=blocks_total,
    )
