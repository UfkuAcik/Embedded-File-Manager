"""Protocol Fuzzer (25k+ inputs), Fault-Injection, Atomic Power-Cut & Delta Sync Stress Tests."""

from __future__ import annotations

import hashlib
import os
import random
import threading

from efm_core import (
    CmdId,
    EfmAbortedError,
    EfmClient,
    EfmCrcError,
    EfmProtocolError,
    InMemoryTransport,
    MockDevice,
)
from efm_core.protocol import (
    FRAME_MAGIC,
    FrameStreamParser,
    encode_frame,
)


def test_python_protocol_fuzzer_25000_iterations():
    rng = random.Random(20261215)
    raw_logs = []
    parser = FrameStreamParser(max_payload=8192, on_raw_bytes=raw_logs.append)

    for idx in range(25000):
        mode = idx % 6
        if mode == 0:
            # Totally random noise burst (must never crash parser)
            chunk = bytes(rng.getrandbits(8) for _ in range(rng.randint(1, 96)))
        elif mode == 1:
            # Valid magic + bogus version/length header
            ver_flags = rng.getrandbits(8)
            cmd = rng.getrandbits(8)
            seq = rng.getrandbits(16)
            plen = rng.randint(0, 65535)
            body = bytes(rng.getrandbits(8) for _ in range(rng.randint(0, 32)))
            chunk = FRAME_MAGIC + bytes([ver_flags, cmd]) + seq.to_bytes(2, "little") + plen.to_bytes(2, "little") + body
        elif mode == 2:
            # Valid frame with flipped bit inside CRC or payload
            wire, _, _ = encode_frame(CmdId.PING, idx & 0xFFFF, b"FUZZ_" + os.urandom(rng.randint(0, 40)))
            arr = bytearray(wire)
            arr[rng.randrange(2, len(arr))] ^= 1 << rng.randrange(0, 8)
            chunk = bytes(arr)
        elif mode == 3:
            # Fake compressed flag with garbage payload
            wire, _, _ = encode_frame(CmdId.PING, idx & 0xFFFF, b"\x78\x9c" + os.urandom(20), flags=0x08, compress=False)
            chunk = wire
        elif mode == 4:
            # Truncated half frame followed by noisy trailing tail
            wire, _, _ = encode_frame(CmdId.LIST_DIR, idx & 0xFFFF, b"A" * 60)
            chunk = wire[: rng.randint(3, len(wire) - 1)] + b"BOOT LOG LINE\r\n"
        else:
            # Interleaved valid LOG_TEXT + corrupted trailing byte + raw UART text
            w_log, _, _ = encode_frame(CmdId.LOG_TEXT, idx & 0xFFFF, b"\x02\x00log_tick")
            chunk = b"NOISE_" + w_log[: rng.randint(2, len(w_log))] + FRAME_MAGIC + b"\x99\x00"

        parser.feed(chunk)
        while True:
            try:
                fr = parser.pop_frame()
                if fr is None:
                    break
            except (EfmCrcError, EfmProtocolError):
                pass

    # Parser must cleanly recover and decode a valid frame right after 25k hostile inputs
    parser.clear()
    clean_wire, _, _ = encode_frame(CmdId.PING, 777, b"POST_FUZZ_ALIVE")
    parser.feed(b"\x00\xefNOISE" + clean_wire)
    recovered = None
    while recovered is None:
        try:
            recovered = parser.pop_frame()
            if recovered is None:
                break
        except (EfmCrcError, EfmProtocolError):
            continue
    assert recovered is not None and recovered.cmd == CmdId.PING and recovered.seq == 777
    assert recovered.payload == b"POST_FUZZ_ALIVE"


class _FaultyInMemoryTransport(InMemoryTransport):
    """Injects deterministic chunk bit-flips and drops on download responses."""

    def __init__(self, device: MockDevice, drop_rate: float = 0.08, seed: int = 99):
        super().__init__(device, timeout=2.0)
        self.drop_rate = drop_rate
        self.rng = random.Random(seed)
        self.corrupt_next = False

    def _enqueue_from_device(self, wire_bytes: bytes) -> None:
        if len(wire_bytes) > 100 and self.rng.random() < self.drop_rate:
            return
        if self.corrupt_next and len(wire_bytes) > 40:
            self.corrupt_next = False
            arr = bytearray(wire_bytes)
            arr[12] ^= 0x40
            wire_bytes = bytes(arr)
        super()._enqueue_from_device(wire_bytes)


def test_stress_fault_injection_resume_and_atomic_power_cut(tmp_path):
    dev = MockDevice(max_payload=1024, window_size=4)
    # Seed critical file before simulated power loss
    crit_payload = b"CRITICAL_SYSTEM_CFG_V1_" * 100
    dev.put_file("sd0:/prod.cfg", crit_payload)

    # 1. Power-cut during atomic upload leaves existing file untouched & removes .efm.tmp
    up_src = tmp_path / "new_prod.cfg"
    up_src.write_bytes(b"BROKEN_PARTIAL_" * 2000)

    tr_cut = InMemoryTransport(dev, timeout=2.0)
    cli = EfmClient(tr_cut, default_timeout=2.0)
    cli.connect()
    abort_ev = threading.Event()

    def _on_prog(tp):
        if tp.done_bytes > 2048:
            abort_ev.set()

    try:
        cli.upload_file(str(up_src), "sd0:/prod.cfg", compress=False, progress_cb=_on_prog, abort_event=abort_ev, atomic=True)
    except EfmAbortedError:
        pass
    assert dev.get_file("sd0:/prod.cfg") == crit_payload
    assert not dev.exists("sd0:/.prod.cfg.efm.tmp")
    cli.close()

    # 2. Fault-injection (8% dropped response chunks + bit-flip) download + integrity verify
    blob = os.urandom(96 * 1024)
    dev.put_file("sd0:/fault_test.bin", blob)
    ftr = _FaultyInMemoryTransport(dev, drop_rate=0.06, seed=42)
    ftr.corrupt_next = True
    fcli = EfmClient(ftr, default_timeout=3.0)
    fcli.connect()
    dl_out = fcli.download_bytes("sd0:/fault_test.bin", compress=True)
    assert hashlib.sha256(dl_out).hexdigest() == hashlib.sha256(blob).hexdigest()

    # 3. Mid-upload abort + seeded partial resume across faulty transport
    mid_path = tmp_path / "mid_resume.bin"
    mid_data = os.urandom(48 * 1024)
    mid_path.write_bytes(mid_data)
    ab_ev = threading.Event()

    def _abort_mid(tp):
        if tp.done_bytes >= 8192:
            ab_ev.set()

    try:
        fcli.upload_file(str(mid_path), "sd0:/aborted.bin", compress=False, progress_cb=_abort_mid, abort_event=ab_ev, atomic=False)
    except EfmAbortedError:
        pass
    dev.put_file("sd0:/resumable.bin", mid_data[:16384])
    fcli.upload_file(str(mid_path), "sd0:/resumable.bin", resume_offset=16384, compress=True, atomic=False)
    assert dev.get_file("sd0:/resumable.bin") == mid_data
    fcli.close()


def test_delta_sync_savings_and_correctness(tmp_path):
    dev = MockDevice(max_payload=4096, window_size=4)
    tr = InMemoryTransport(dev, timeout=2.0)
    cli = EfmClient(tr, default_timeout=3.0)
    cli.connect()
    try:
        rng = random.Random(777)
        base = bytearray(rng.getrandbits(8) for _ in range(128 * 1024))
        local_p = tmp_path / "asset.bin"
        remote_p = "sd0:/asset.bin"
        local_p.write_bytes(base)

        # 1. Non-existent target falls back cleanly to full atomic upload
        st_new = cli.delta_push(str(local_p), remote_p, block_size=4096)
        assert dev.get_file(remote_p) == bytes(base)
        assert st_new.total_bytes == len(base)

        # 2. Identical file reuses all blocks with zero literal payload bytes
        st_same = cli.delta_push(str(local_p), remote_p, block_size=4096)
        assert st_same.blocks_total == 32
        assert st_same.blocks_reused == 32
        assert st_same.literal_bytes == 0
        assert st_same.savings_ratio > 0.99

        # 3. Modify 2 out of 32 blocks (blocks 3 and 20)
        mod = bytearray(base)
        mod[3 * 4096 : 4 * 4096] = b"\x5A" * 4096
        mod[20 * 4096 : 21 * 4096] = b"\xC3" * 4096
        local_p.write_bytes(mod)
        st_mod = cli.delta_push(str(local_p), remote_p, block_size=4096)
        assert st_mod.blocks_reused == 30
        assert st_mod.literal_bytes == 8192
        assert st_mod.savings_ratio > 0.90
        assert hashlib.sha256(dev.get_file(remote_p)).hexdigest() == hashlib.sha256(mod).hexdigest()

        # 4. Append unaligned tail + verify full match
        appended = bytes(mod) + os.urandom(1500)
        local_p.write_bytes(appended)
        cli.delta_push(str(local_p), remote_p, block_size=4096)
        assert dev.get_file(remote_p) == appended

        # 5. Truncate smaller + verify full match
        truncated = appended[: 10 * 4096 + 333]
        local_p.write_bytes(truncated)
        cli.delta_push(str(local_p), remote_p, block_size=4096)
        assert dev.get_file(remote_p) == truncated
    finally:
        cli.close()
