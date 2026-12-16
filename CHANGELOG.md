# Changelog

All notable changes to Embedded File Manager are documented in this file.

## [5.0.0] - 2026-12-16 (Lean Core Refactor)
### Changed
- Consolidated the architecture around a fast, lean, reliable SD & Flash file manager core across `firmware/`, `efm_core`, `efm_cli` (19 commands), `efm-gui`, and the `web_client/` offline PWA.
- Aligned binary protocol version `2.6` across C++ firmware, Python host core, Web JS client, and [`docs/PROTOCOL.md`](docs/PROTOCOL.md) (30 opcodes, 16 error codes, 17 capability bits, 4 frame flags).
- Folded block-based delta transfer directly into `efm push --delta` and simplified Hardware Diagnostics to focus strictly on chip/memory/filesystem/storage health.
- Removed non-file-management debugging/production subsystems (hardware bus/pin probing, RTOS/telemetry/blackbox recorders, crash symbolizer, remote RPC, multi-device orchestration, raw sector disk imaging, AEAD/signed-OTA layers, factory station, standalone C11 SDK, and editor extensions) to cut firmware Flash footprint and maintenance surface.
- Added full multi-architecture RP2350 verification ([`tests/test_pico2w_hil.py`](tests/test_pico2w_hil.py)) on Olimex PICO-PC + Raspberry Pi Pico 2 W (`12 MHz` & `20 MHz` SD SPI, Native USB CDC, dual `sd0:` + `flash:` LittleFS, `CAP_OTA=0` CLI/GUI graceful degradation, 15-cycle zero-leak soak), expanded [`README.md`](README.md), and added [`docs/TECHNICAL_GUIDE.md`](docs/TECHNICAL_GUIDE.md).

## [2.5.0] - Drop-In C++ Library Mode, Serial Multiplexer, Virtual Disk & Watcher
- Added `EFMServer` Arduino/PlatformIO library packaging (`onFileChanged`, `onConsoleInput`, shared SPI/SD mutex support).
- Added single-port multiplexed `LOG_TEXT` / `CONSOLE_IN` frames, `efm monitor`, GUI Serial Monitor dock, and atomic `.efm.tmp` commits (`FLAG_ATOMIC`).
- Added WebDAV/FUSE `efm mount` bridge with TTL caching and debounced `.efmignore`-aware `efm watch` auto-sync.

## [2.0.0] - Binary Protocol v2 Complete Architecture Upgrade
- Replaced delimiter-based text protocol with framed `0xEF 0x4D` CRC32 sliding-window protocol supporting spaces/colons/UTF-8 filenames, zlib/miniz compression, offset resume, recursive operations, cross-drive copy/move, and instant `ABORT`.
- Added dual-core ESP32 FreeRTOS async SD writer, multi-drive (`sd0:`, `flash:`), Serial/Native USB/Wi-Fi TCP/BT/BLE transports, CLI, and PyQt6 Dual-Pane Desktop Suite.
