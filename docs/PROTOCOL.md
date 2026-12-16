# Embedded File Manager Binary Protocol v2.6 Specification

The **Embedded File Manager (EFM) Binary Protocol v2.6** is a length-prefixed, CRC32-protected binary RPC and streaming transfer protocol designed for microcontrollers over UART, Native USB CDC, Wi-Fi TCP, Bluetooth Classic SPP, and BLE NUS.

It supports spaces, colons, pipes, UTF-8 filenames, sliding-window reliable transfers, selective ACK/NACK retransmission, on-the-fly deflate/zlib compression, single-port multiplexed console logs, atomic temporary staging commits, and 4 KB block-based delta synchronization.

All multi-byte integer fields are **little-endian**. `str16` encodes a `uint16_t` byte length followed by UTF-8 bytes (no NUL terminator).

---

## 1. Frame Format

| Offset | Field | Size | Description |
|---|---|---|---|
| `0` | `MAGIC` | `2 B` | `0xEF`, `0x4D` (`"EFM"`) |
| `2` | `VERSION_FLAGS` | `1 B` | Bits 7-4: Protocol major version (`0x2`); Bits 3-0: frame flags |
| `3` | `CMD_ID` | `1 B` | Command / response opcode |
| `4` | `SEQ_ID` | `2 B` | Little-endian `uint16_t` sequence number (`1..65535`) |
| `6` | `PAYLOAD_LEN` | `2 B` | Little-endian `uint16_t` wire payload length (`0..negotiated max_payload`) |
| `8` | `PAYLOAD` | `N B` | Binary payload (zlib stream when `FLAG_COMPRESSED` is set) |
| `8+N` | `CRC32` | `4 B` | IEEE 802.3 CRC32 over `[VERSION_FLAGS .. PAYLOAD]` (`6 + N` bytes) |

### Frame Flags (`VERSION_FLAGS & 0x0F`)

| Flag | Bitmask | Description |
|---|---|---|
| `FLAG_IS_NACK` | `0x01` | Frame is a negative acknowledgment (error payload: `u8 err_code \| str16 msg`) |
| `FLAG_IS_ACK` | `0x02` | Frame is a positive command response or sliding-window chunk ACK |
| `FLAG_HAS_MORE` | `0x04` | Multi-frame response continues; final frame clears this bit |
| `FLAG_COMPRESSED` | `0x08` | `PAYLOAD` is zlib-compressed and must be inflated after CRC verification |

---

## 2. Command Opcodes (`CMD_ID`)

| Value | Name | Direction | Summary |
|---|---|---|---|
| `0x01` | `HELLO` | Both | Capability negotiation, buffer sizing, drive enumeration |
| `0x02` | `PING` | Both | Liveness check echoing nonce payload |
| `0x03` | `SET_TIME` | Both | Synchronize Unix clock (`int64_t` seconds) |
| `0x04` | `ABORT` | Both | Immediately cancel active transfers, recursive ops, or search |
| `0x10` | `LIST_DRIVES` | Both | Return mounted/available logical drives (`sd0:`, `flash:`) |
| `0x11` | `DISK_INFO` | Both | Return filesystem type, total/used/free `uint64_t` bytes for a drive |
| `0x12` | `LIST_DIR` | Both | List directory entries (`name`, `is_dir`, `size`, `mtime`) |
| `0x13` | `MKDIR` | Both | Create directory (optional recursive parent creation) |
| `0x14` | `DELETE` | Both | Delete file or directory recursively |
| `0x15` | `RENAME_MOVE` | Both | Rename/move atomically on same drive or copy+delete cross-drive |
| `0x16` | `COPY` | Both | Copy file or directory tree (including `sd0: <-> flash:`) |
| `0x20` | `UPLOAD_START` | Both | Start/resume file upload; supports overwrite and `UPLOAD_FLAG_ATOMIC` |
| `0x21` | `UPLOAD_DATA` | Both | Upload data window chunk (`u64 offset \| raw/compressed bytes`) |
| `0x22` | `UPLOAD_FINISH` | Both | Commit upload, check total size and whole-file CRC32, atomic swap |
| `0x23` | `DOWNLOAD_START` | Both | Start/resume download from `u64 offset` |
| `0x24` | `DOWNLOAD_DATA` | Both | Download data packet + selective host ACK/NACK per `SEQ_ID`/`offset` |
| `0x25` | `DELTA_HASHES` | Both | Stream remote 4 KB block checksums (`len \| crc32 \| sha256[0..7]`) |
| `0x26` | `DELTA_PATCH_START` | Both | Begin atomic staged delta reconstruction (`path \| u64 new_size \| u32 crc`) |
| `0x27` | `DELTA_PATCH_OP` | Both | Apply batch of `COPY_OLD (0)` and `LITERAL (1)` operations |
| `0x28` | `DELTA_PATCH_FINISH` | Both | Finalize staged file, verify whole-file CRC32, commit atomically |
| `0x30` | `SEARCH` | Both | Recursive directory search with name substring, ext, and size filters |
| `0x31` | `HASH` | Both | On-device `CRC32` (`algo=0`) or `SHA-256` (`algo=1`) file digest |
| `0x32` | `READ_TAIL` | Both | Read newly appended bytes from `offset` (handles rotation/truncation) |
| `0x40` | `OTA_FLASH` | Both | Stream firmware `.bin` from storage into ESP32 `Update` partition |
| `0x41` | `DIAG_INFO` | Both | Hardware arch, chip model, MHz, heap/PSRAM, SD card/FS, Wi-Fi status |
| `0x43` | `UNMOUNT` | Both | Flush and unmount removable storage safely (`SD.end()`) |
| `0x44` | `REMOUNT` | Both | Remount SD card (`SD.begin()`) and report card type |
| `0x50` | `LOG_TEXT` | Device -> Host | Asynchronous multiplexed console log frame (`u8 level \| u8 chan \| utf8`) |
| `0x51` | `CONSOLE_IN` | Host -> Device | Interactive console line forwarded to firmware `onConsoleInput` callback |
| `0x7E` | `PROGRESS` | Device -> Host | Asynchronous progress update (`u64 done_bytes \| u64 total_bytes`) |

---

## 3. Error Codes (`ERR_*`)

| Value | Name | Meaning |
|---|---|---|
| `0x00` | `OK` | Success |
| `0x01` | `UNKNOWN_CMD` | Unrecognized opcode |
| `0x02` | `INVALID_ARGS` | Malformed payload or invalid parameter |
| `0x03` | `BAD_CRC` | Frame CRC32 mismatch or payload inflation failure |
| `0x04` | `NOT_FOUND` | File, directory, or drive entry not found |
| `0x05` | `ALREADY_EXISTS` | Target path exists when overwrite is disabled |
| `0x06` | `NOT_DIR` | Directory operation attempted on a file |
| `0x07` | `IS_DIR` | File operation attempted on a directory |
| `0x08` | `NO_SPACE` | Storage full |
| `0x09` | `IO` | Underlying filesystem or I/O failure |
| `0x0A` | `NOT_MOUNTED` | Requested storage drive is not mounted |
| `0x0B` | `UNSUPPORTED` | Feature disabled at compile time or unsupported on MCU |
| `0x0C` | `ABORTED` | Operation cancelled via `ABORT` |
| `0x0D` | `BUSY` | Device busy with conflicting active operation |
| `0x0E` | `OTA_FAILED` | ESP32 `Update` verification or flash failure |
| `0x0F` | `PERMISSION` | Path traversal (`..`) rejected or access denied |

---

## 4. Capability Bitmask (`CAP_*`)

Reported as a `uint32_t` bitmask in `HELLO` ACK payload:

| Bit | Mask | Name | Description |
|---|---|---|---|
| `0` | `0x00000001` | `PSRAM` | External PSRAM available for async double-buffering |
| `1` | `0x00000002` | `DUAL_CORE` | Dual-core FreeRTOS async I/O pipeline active |
| `2` | `0x00000004` | `COMPRESSION` | On-the-fly zlib/deflate frame compression supported |
| `3` | `0x00000008` | `WIFI` | Wi-Fi TCP server + mDNS enabled |
| `4` | `0x00000010` | `BT_SPP` | Bluetooth Classic SPP enabled |
| `5` | `0x00000020` | `BLE` | Bluetooth Low Energy Nordic UART Service enabled |
| `6` | `0x00000040` | `LITTLEFS` | Internal flash `LittleFS` drive mounted as `flash:` |
| `7` | `0x00000080` | `SPIFFS` | Internal flash `SPIFFS` drive mounted as `flash:` |
| `8` | `0x00000100` | `OTA` | On-device `OTA_FLASH` firmware updates supported |
| `9` | `0x00000200` | `SHA256` | On-device SHA-256 hashing supported in `HASH` |
| `10` | `0x00000400` | `RTC` | `SET_TIME` system clock synchronization supported |
| `11` | `0x00000800` | `NATIVE_USB` | Native USB CDC transport active |
| `12` | `0x00001000` | `STREAM_MUX` | Multiplexed `LOG_TEXT` / `CONSOLE_IN` supported |
| `13` | `0x00002000` | `ATOMIC_UPLOAD` | `.efm.tmp` atomic staging uploads supported |
| `16` | `0x00010000` | `DELTA_SYNC` | 4 KB block delta patching supported |
| `21` | `0x00200000` | `SD_MMC` | 1-bit/4-bit SDIO (`SD_MMC`) SD backend compiled in |
| `22` | `0x00400000` | `EXFAT` | `SdFat` exFAT SD backend compiled in |

---

## 5. Key Flows & Payload Formats

### Handshake (`HELLO 0x01`)
* **Request:** `u8 proto_major (2) | u8 proto_minor (6) | u16 preferred_max_payload (0=auto) | u8 preferred_window (0=auto)`
* **Response (ACK):** `u8 proto_major | u8 proto_minor | u16 max_payload | u8 window_size | u32 caps | str16 board_name | str16 firmware_version | u8 drive_count | str16[drive_count]`

### Reliable Upload & Atomic Staging (`0x20..0x22`)
* **`UPLOAD_START` Request:** `str16 path | u64 total_size | u64 resume_offset | u8 flags`
  * Bit `0` (`0x01`): overwrite existing destination
  * Bit `2` (`0x04`): `UPLOAD_FLAG_ATOMIC` (write to `.<basename>.efm.tmp`; replace target only after size + CRC32 verification succeeds in `UPLOAD_FINISH`; remove staging file on `ABORT`)
* **`UPLOAD_START` ACK:** `u64 accepted_offset | u16 chunk_size | u8 window_size`
* **`UPLOAD_DATA` Request:** `u64 offset | data...` (may stream up to `window_size` frames concurrently)
* **`UPLOAD_FINISH` Request:** `u64 total_size | u8 has_crc | u32 crc32` -> **ACK:** `u64 committed_size`

### Sliding-Window Download (`0x23..0x24`)
* **`DOWNLOAD_START` Request:** `str16 path | u64 start_offset | u8 flags` -> **ACK:** `u64 total_size | u16 chunk_size | u8 window_size`
* **`DOWNLOAD_DATA` Stream (Device -> Host):**
  * Data frames carry `FLAG_IS_ACK | FLAG_HAS_MORE` and payload `u64 offset | bytes...`.
  * Host replies selectively per `SEQ_ID` with `FLAG_IS_ACK` (`u64 offset`) or `FLAG_IS_NACK` (`u64 offset`) to retransmit dropped/corrupted windows.
  * Final EOF frame clears `FLAG_HAS_MORE` with payload `u64 total_size`.

### Block-Based Delta Sync (`0x25..0x28`)
* **`DELTA_HASHES` Request:** `str16 path | u32 block_size`
* **`DELTA_HASHES` ACK (`FLAG_HAS_MORE`):** `u64 file_size | u32 block_size | u32 start_block_idx | u16 count | (u32 block_len | u32 crc32 | u8[8] sha256_prefix)*`
* **`DELTA_PATCH_START` Request:** `str16 path | u64 new_size | u32 whole_crc32`
* **`DELTA_PATCH_OP` Request:** `u16 op_count | op...` where `op_type=0` is `COPY_OLD (u8 0 | u64 old_offset | u32 len)` and `op_type=1` is `LITERAL (u8 1 | u32 len | bytes)`
* **`DELTA_PATCH_FINISH` ACK:** `u64 new_size | u32 actual_crc32`

### Directory & Utility Payloads
* **`LIST_DIR`:** Req `str16 path` -> Multi-frame ACK `u16 count | (str16 name | u8 is_dir | u64 size | i64 mtime)*`
* **`SEARCH`:** Req `str16 root | str16 name_substr | str16 ext | u64 min_sz | u64 max_sz | u32 max_res` -> Multi-frame ACK `u16 count | (str16 path | u8 is_dir | u64 size | i64 mtime)* | u32 total_matched | u8 truncated`
* **`HASH`:** Req `str16 path | u8 algo (0=CRC32, 1=SHA256)` -> ACK `u8 algo | u8 len | bytes[len] | u64 size`
* **`READ_TAIL`:** Req `str16 path | u64 offset | u32 max_bytes` -> ACK `u64 file_size | u64 actual_offset | u8 truncated | bytes...`
* **`DIAG_INFO` ACK:** `str16 arch | str16 chip_model | u32 cpu_mhz | u8 cores | u32 heap_total | u32 heap_free | u32 psram_total | u32 psram_free | u8 sd_mounted | str16 sd_card_type | u32 sd_spi_hz | str16 sd_fs_type | str16 flash_fs_type | u64 uptime_ms | u8 wifi_connected | str16 wifi_ip`
* **`OTA_FLASH`:** Req `str16 remote_bin_path | u8 reboot_flag` -> Progress updates + ACK `u64 flashed_bytes | u8 rebooting`

### Single-Port Stream Multiplexing (`0x50..0x51`)
All outbound device frames (`ACK`, `NACK`, `PROGRESS`, `LOG_TEXT`) acquire `txMutex` before writing to the serial/socket stream so human-readable `efm.log` / `ESP_LOG*` output and binary file transfers run concurrently on one port without interleaving bytes. Bytes outside `0xEF 0x4D` frames (such as bootloader or panic text) are emitted to the host raw log listener cleanly.
