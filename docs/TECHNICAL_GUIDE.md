# Embedded File Manager — Technical Architecture Guide

This document details the internal architecture of **Embedded File Manager (EFM)** across its firmware core, Binary Protocol v2.6 wire engine, multi-platform storage abstractions, Python client/Virtual Drive/Watcher subsystems, and offline Web PWA.

---

## 1. System Topology

EFM splits responsibilities into three clean layers:

```text
+-------------------------------------------------------------------+
|  Host Layer (Python 3.10+ & Modern Browsers)                      |
|   - efm_core: FrameStreamParser, EfmClient, SyncEngine, Delta,    |
|     WebDAV/FUSE VirtualDrive, FolderWatcher, Transports           |
|   - efm CLI (19 commands) & PyQt6 Dual-Pane Desktop GUI           |
|   - web_client/: WebSerial + WebBluetooth Offline PWA             |
+-------------------------------------------------------------------+
        | USB-UART / Native USB CDC / Wi-Fi TCP / BT SPP / BLE NUS
        v
+-------------------------------------------------------------------+
|  Firmware Engine (firmware/src/)                                  |
|   - EFMServer drop-in library + Standalone sketch                 |
|   - efm_protocol: Non-blocking frame RX/TX + deflate + sliding    |
|     window + single-port stream mux (LOG_TEXT / CONSOLE_IN)       |
|   - efm_storage: Unified sd0: & flash: + atomic staging + delta   |
|   - efm_sd_backends: SPI SD, SD_MMC 1/4-bit, SdFat exFAT          |
|   - efm_hal / efm_transport: Board profiles, CRC32, FreeRTOS I/O  |
+-------------------------------------------------------------------+
```

---

## 2. Binary Framing & Stream Multiplexer

### 2.1 Why Length-Prefixed Binary Frames Replaced Delimiters
Text protocols delimited by `|` or `:` fail on valid filenames containing spaces, colons (allowed on `LittleFS`), or arbitrary binary content. EFM uses an 8-byte header (`0xEF 0x4D | VERSION_FLAGS | CMD_ID | SEQ_ID | PAYLOAD_LEN`) plus a trailing 4-byte IEEE 802.3 CRC32 over `[VERSION_FLAGS .. PAYLOAD]`.

### 2.2 Single-Port Stream Multiplexing & Demuxer
`FrameStreamParser` (`python/efm_core/protocol.py`, `web_client/js/protocol.js`) scans incoming byte streams for the `0xEF 0x4D` preamble:
* Any bytes arriving outside a valid frame (such as ROM bootloader messages, `Serial.println()` prints, or crash dumps) flush through `on_raw_bytes` to the Serial Monitor without stalling RPC waits.
* Asynchronous `CMD_LOG_TEXT` (`0x50`) frames produced by firmware `efm.log` or hooked `esp_log_set_vprintf()` are intercepted in the client RX loop (`_rx_loop` / `feedIncomingBytes`) and routed directly to registered log listeners, even mid-upload or mid-download.
* Firmware acquires `_txMutex` around every complete frame write so binary chunks and log packets never interleave.
* `CMD_CONSOLE_IN` (`0x51`) sends interactive host commands under `_tx_lock` while blocking file transfers are in flight.

### 2.3 Sliding Window, Retransmission & Instant Abort
During downloads, the host configures `window_size` (`1` on AVR/constrained MCUs, `4–8` on ESP32/RP2350/Wi-Fi). Firmware transmits up to `window_size` `DOWNLOAD_DATA` packets concurrently while waiting selectively for host `FLAG_IS_ACK` or `FLAG_IS_NACK` frames keyed by `(SEQ_ID, offset)` and retransmitting timed-out slots.
When the host sends `CMD_ABORT` (`0x04`), firmware closes open upload/download/delta/search file handles, removes any incomplete `.efm.tmp` staging file, resets window state, and acknowledges cleanly.

### 2.4 On-the-Fly Compression (`miniz` vs Portable `zlib`)
Packets larger than `64 B` test compression and automatically fall back to `FLAG_COMPRESSED = 0` whenever compressed output does not strictly shrink wire size:
* **ESP32:** Uses ROM `tdefl` / `tinfl` (`rom/miniz.h`).
* **RP2040 / RP2350 / Generic MCUs:** Uses `efm_zlib_soft.h`, a zero-allocation RFC 1950/1951 deflate/inflate engine whose output is bit-verified against Python `zlib.decompress` and browser `DecompressionStream("deflate")`.

---

## 3. Storage Virtualization, Atomic Staging & Delta Sync

### 3.1 Logical Namespace & Safety Checks (`efm_storage.cpp`)
* Paths normalize to `sd0:/...` or `flash:/...` (unprefixed paths default to `sd0:`). Any path containing `..` traversal segments is rejected with `EFM_ERR_PERMISSION` (`0x0F`).
* Recursive `DELETE`, `COPY`, `SEARCH`, and cross-drive `RENAME_MOVE` (`sd0: <-> flash:`) iterate using heap-managed directory stacks rather than deep recursion to prevent MCU stack overflow.

### 3.2 Atomic Staging Commits (`UPLOAD_FLAG_ATOMIC = 0x04`)
When `FLAG_ATOMIC` is set in `UPLOAD_START`, firmware writes sequentially into a sibling hidden file `.<basename>.efm.tmp`. Only after `UPLOAD_FINISH` drains the async queue and validates both exact byte count and whole-file CRC32 does firmware remove the old destination, rename `.efm.tmp` into place, and fire `onFileChanged`. If power fails or `ABORT` arrives mid-transfer, `.efm.tmp` is deleted and the prior destination file stays untouched.

### 3.3 Block-Based Delta Sync (`0x25..0x28`)
When updating existing remote files larger than `16 KB` via `SyncEngine`, `FolderWatcher`, or `efm push --delta`:
1. Host sends `DELTA_HASHES` with a `4 KB` block size. Firmware streams per-block descriptors (`u32 block_len | u32 crc32 | u8[8] sha256_prefix`).
2. Host hashes sliding `4 KB` local blocks against the remote signature map and builds compact `DELTA_PATCH_OP` batches containing `COPY_OLD (old_offset, length)` directives and zlib-compressed `LITERAL` data blocks.
3. Firmware reconstructs the updated target in `.efm.tmp`, validates the complete CRC32 on `DELTA_PATCH_FINISH`, and atomically renames it into place.

### 3.4 Dual-Core Async Pipeline vs Single-Core Fallback & SD Backends
* **ESP32 PSRAM Async SD Writer (`EfmAsyncWriter`):** On dual-core PSRAM boards such as Olimex `ESP32-SBC-FabGL`, PSRAM buffers queue writes to a dedicated FreeRTOS task pinned to Core 0 while Core 1 handles UART/TCP RX and CRC32/zlib decoding.
* **Single-Core / No-PSRAM Fallback:** Boards like RP2350 Pico 2 W execute synchronously using shared SPI/SD locks (`setStorageMutex` / `setStorageLockCallbacks`).
* **SD Backends (`efm_sd_backends.*`):** Compile-time flags select standard Arduino `SD` SPI (default), `SD_MMC` (1-bit or 4-bit SDIO), or `SdFat` (`exFAT` support for >32 GB cards).

---

## 4. Cross-Architecture Portability (`ESP32` vs `RP2350`)

| Aspect | Olimex ESP32-SBC-FabGL (`ESP32-WROVER-E`) | Olimex PICO-PC + Pico 2 W (`RP2350`) |
|---|---|---|
| **RAM & Buffering** | 520 KB SRAM + **8 MB PSRAM** (`16 KB` buffers) | 520 KB SRAM only (**no PSRAM**; `8,200 B` chunks) |
| **USB Interface** | USB-UART bridge (`921600 baud`; `DTR=False, RTS=False` prevents reset) | **Native USB CDC** (`VID 0x2E8A`; `DTR=True, RTS=False`, skips `1200 baud` BOOTSEL reset) |
| **Disconnect Handling** | Bridge holds UART open | `isConnected()` checks `(bool)Serial`; TX returns `0` immediately when unplugged |
| **OTA Updates** | `CAP_OTA = 1` (`Update` library + `partitions_4mb_ota_lfs.csv`) | `CAP_OTA = 0` (handled gracefully in CLI and GUI) |
| **SPI SD Speed** | `20 MHz` (`13 / 12 / 35 / 14`) | `20 MHz` with automatic `{20, 12, 4} MHz` fallback (`22 / 7 / 4 / 6`) |

---

## 5. Host Services: Virtual Drive (`mount`) & Live Folder Watcher (`watch`)

* **`WebDavServer` & `FuseDriveServer` (`python/efm_core/virtual_drive.py`):** Exposes `sd0:` or `flash:` over localhost HTTP WebDAV (`127.0.0.1:<port>`) without requiring kernel drivers (optional `wsgidav` + `cheroot` or pure-stdlib HTTP WebDAV fallback, plus optional `refuse`/`fusepy` WinFsp backend). A configurable TTL cache (default `5.0 s`) absorbs Windows Explorer / Finder `PROPFIND` storms and invalidates immediately on `PUT`, `MKCOL`, `DELETE`, or `MOVE`.
* **`FolderWatcher` (`python/efm_core/watcher.py`):** Uses `watchdog` (with clean polling fallback if absent) to coalesce editor save events over a `300 ms` debounce window, filter `.efmignore` rules (`.git/`, `__pycache__/`, `*.tmp`, `*.swp`, `.DS_Store`), stage updates atomically (`FLAG_ATOMIC`), and automatically choose delta sync for modified files `>16 KB`.
