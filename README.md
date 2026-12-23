# Embedded File Manager

Manage files on microcontrollers (**SD cards** and **internal LittleFS / SPIFFS flash**) as easily as a USB thumb drive — **without ever unplugging the SD card**.

Whether you are changing a configuration file, grabbing recorded logs, uploading web assets, watching a folder while editing code in VS Code, reading live debug prints, or flashing a firmware update over the wire, **Embedded File Manager (EFM)** gives you a fast, crash-safe workspace across **Desktop GUI (`efm-gui`)**, **Command Line (`efm`)**, **OS Virtual Drive (`efm mount`)**, **Live Folder Sync (`efm watch`)**, and **Chrome/Edge Offline Web App (`web_client/`)**.

---

## Table of Contents

- [Why Embedded File Manager?](#why-embedded-file-manager)
- [Screenshots](#screenshots)
- [How It Works](#how-it-works)
- [Features at a Glance](#features-at-a-glance)
  - [1. PyQt6 Desktop Explorer (`efm-gui`) & 11 Built-In Tools](#1-pyqt6-desktop-explorer-efm-gui--11-built-in-tools)
  - [2. Single-Port Multiplexed Serial Monitor](#2-single-port-multiplexed-serial-monitor)
  - [3. Mount Your Board as a Drive (`efm mount`)](#3-mount-your-board-as-a-drive-efm-mount)
  - [4. Live Folder Watcher (`efm watch`)](#4-live-folder-watcher-efm-watch)
  - [5. Drop-In C++ Library (`EFMServer`)](#5-drop-in-c-library-efmserver)
  - [6. Zero-Install Browser App (`web_client/` PWA)](#6-zero-install-browser-app-web_client-pwa)
- [Supported Boards, Wiring & Verified Benchmarks](#supported-boards-wiring--verified-benchmarks)
  - [Verified Hardware Benchmarks & Resource Footprints](#verified-hardware-benchmarks--resource-footprints)
- [Step-by-Step Getting Started](#step-by-step-getting-started)
  - [Step 1: Flash the Firmware](#step-1-flash-the-firmware)
  - [Step 2: Install the Python CLI & Desktop App](#step-2-install-the-python-cli--desktop-app)
  - [Step 3: Connect Using GUI, CLI, or Browser](#step-3-connect-using-gui-cli-or-browser)
  - [Step 4: Embed `EFMServer` Into Your Own Firmware](#step-4-embed-efmserver-into-your-own-firmware)
- [All 19 CLI Commands](#all-19-cli-commands)
- [Project Layout & Deep Technical Docs](#project-layout--deep-technical-docs)
- [Troubleshooting & FAQ](#troubleshooting--faq)
- [Automated Tests & Packaging](#automated-tests--packaging)

---

## Why Embedded File Manager?

Working with files on an ESP32, Raspberry Pi Pico, or Arduino normally means constant SD card swapping, fragile `Serial.println()` parsers that break when filenames contain spaces, or slow full-flash image rebuilds (`uploadfs`) just to edit one JSON file.

Embedded File Manager solves this cleanly:
* **No more fragile text delimiters:** Replaced brittle `|` / `:` text protocols with a **length-prefixed binary protocol (`EFM v2.6`)** protected by IEEE 802.3 **CRC32**. Filenames with spaces, UTF-8 text, colons (on `LittleFS`), and arbitrary binary files transfer cleanly.
* **No lost data on power cuts (`--atomic`):** Atomic uploads stage writes to a hidden `.<filename>.efm.tmp` file first and replace the destination only after exact size and CRC32 checks pass. Interrupted transfers can also **`--resume`** from the last committed offset.
* **Transfer files and watch logs on one USB cable:** A built-in stream multiplexer runs file commands and live firmware logs (`efm.log`) side-by-side over the same Serial/USB/TCP/BLE link without corrupting packets.
* **True multi-architecture support:** Works on dual-core **ESP32 (with PSRAM)** as well as **PSRAM-less microcontrollers** like **Raspberry Pi Pico 2 W (RP2350)**, RP2040, ESP32-S2/S3/C3/C6, STM32, Teensy, and AVR Mega.

---

## How It Works

```mermaid
flowchart LR
    Host["PC Host (efm-gui / efm CLI / Virtual Drive / Watcher / Web PWA)"]
    Link["Single Transport (USB UART / Native USB CDC / Wi-Fi TCP / BT SPP / BLE NUS)"]
    Proto["Firmware EFM Protocol v2.6 Engine (CRC32 + Compression + Sliding Window + Mux)"]
    Storage["Storage Layer (sd0: SD Card + flash: LittleFS/SPIFFS)"]
    App["Your Sketch (onFileChanged + onConsoleInput + efm.log)"]

    Host <--> Link
    Link <--> Proto
    Proto <--> Storage
    Proto <--> App
```

### The 4-Step Flow
1. **Capability Handshake (`HELLO`):** When the host connects, the board negotiates packet size (`512 B` on AVR, `8,200 B` on RP2350, up to `16–32 KB` on ESP32/Wi-Fi), sliding window depth (`1–8`), and hardware flags (`CAP_PSRAM`, `CAP_OTA`, `CAP_LITTLEFS`, `CAP_DELTA_SYNC`, `CAP_NATIVE_USB`, etc.) plus available drives (`sd0:`, `flash:`).
2. **Fast Windowed & Compressed Transfers:** Packets over `64 B` test zlib/miniz compression automatically and fall back to uncompressed frames whenever random/already-compressed data wouldn't shrink. Out-of-order or noisy packets trigger selective retransmits; **`ABORT`** closes open file handles and removes temporary files immediately.
3. **Smart Block Delta Sync (`--delta` / `--watch`):** When updating an existing remote file larger than `16 KB`, the host compares local `4 KB` blocks against device block hashes (`CRC32` + 8-byte `SHA-256` prefix) and uploads **only the changed blocks**.
4. **Hot-Reload & Safe Commit:** Once a transfer succeeds, firmware atomically swaps `.efm.tmp` into place and triggers your firmware's `onFileChanged` callback so your app can reload settings immediately without rebooting.

---

## Screenshots

### Dual-Pane PyQt6 Desktop Explorer & Multiplexed Serial Monitor (`efm-gui`)
Browse local PC files alongside microcontroller drives (`sd0:` / `flash:`), manage queued transfers, and inspect live multiplexed debug logs without dropping connections:

![Dual-Pane Desktop Explorer and Multiplexed Serial Monitor](docs/screenshots/gui_dual_pane.png)

### Built-In Embedded Developer Tools
Edit configs with syntax highlighting, check MCU memory/storage capabilities, compare & sync folders, and inspect firmware binaries byte-by-byte:

![Built-In Embedded Developer Tools](docs/screenshots/gui_tools_showcase.png)

### Zero-Install Offline Web PWA (`web_client/`)
Open in Chrome or Edge (deployed at [`https://ufkuacik.github.io/Embedded-File-Manager/`](https://ufkuacik.github.io/Embedded-File-Manager/)) to browse files, run Serial Monitor commands, edit files, and flash ESP32 OTA images over WebSerial or WebBluetooth — even offline:

![Zero-Install Offline Web PWA](docs/screenshots/web_pwa.png)

---

## Features at a Glance

### 1. PyQt6 Desktop Explorer (`efm-gui`) & 11 Built-In Tools
Launch `efm-gui` for a familiar dark-themed desktop file manager:
* **Dual-Pane or Single-Pane View:** Drag and drop files/folders either way between your PC and `sd0:` / `flash:`, browse via clickable breadcrumbs, instant-filter with `Ctrl+F`, safely eject/remount (`Unmount` / `Remount`), and auto-reconnect on USB hot-plug.
* **Live Transfer Queue Dock:** Displays active speed (`KB/s`), ETA, pause/resume, and instant cancel (`ABORT`).
* **Graceful Hardware Adaptation:** Automatically detects board capabilities (`CAP_OTA=0` boards like Pico 2 W hide OTA context actions and display clear unsupported notices rather than crashing).
* **11 Integrated Tools:**
  1. **Text / Config Editor** (edit `.json`, `.txt`, `.ini`, `.html` directly on device with safe atomic save)
  2. **Hex Viewer** (inspect raw binary files byte-by-byte)
  3. **Image Preview** (preview PNG/JPEG/BMP assets stored on the card)
  4. **Live Log Tail (`tail -f`)** (follow growing log files on the board)
  5. **Multiplexed Serial Monitor** (bottom dock tab for live logs + sending interactive commands)
  6. **Folder Diff & Sync** (compare local vs device directories in `push`, `pull`, `mirror` modes)
  7. **Recursive Search** (filter by filename substring, extension, and min/max size across subdirectories)
  8. **Hash Verifier** (compute device-side `CRC32` or `SHA-256` and compare with a local file)
  9. **Hardware Diagnostics** (MCU model, CPU MHz, cores, free Heap/PSRAM, SD card type/SPI clock/FS, internal Flash FS)
  10. **One-Click ESP32 OTA Flasher** (flash `.bin` firmware directly from `sd0:` or `flash:` on `CAP_OTA=1` boards)
  11. **Virtual Drive Mount & Live Folder Watch Controllers** (start/stop `mount` and `watch` directly from the toolbar)

### 2. Single-Port Multiplexed Serial Monitor
Traditional debuggers lock the serial port, forcing you to close your file uploader to read `Serial.print()` output. EFM frames application logs (`CMD_LOG_TEXT`) and interactive host commands (`CMD_CONSOLE_IN`) alongside binary file frames (`txMutex` protected on firmware), while capturing raw boot/ROM/bootloader text too.
* Available in **CLI** (`efm --port COM5 monitor`), **PyQt6 GUI** (bottom **Serial Monitor** tab with timestamps, auto-scroll, filter, and command input), and **Browser PWA**.

### 3. Mount Your Board as a Drive (`efm mount`)
Turn `sd0:` or `flash:` into a local drive letter or folder using the built-in **WebDAV** bridge (`http://127.0.0.1:8088`) — zero kernel drivers required (with optional FUSE / WinFsp backend via `--backend fuse`):
* **TTL Directory Cache (default `5 s`):** Keeps Windows Explorer and macOS Finder responsive by absorbing repetitive `PROPFIND` metadata queries and immediately invalidating cache on writes/deletes/moves.
* **Crash-Safe Explorer Saves:** File saves buffered through WebDAV commit to the device using atomic `.efm.tmp` swaps.

### 4. Live Folder Watcher (`efm watch`)
Point `efm watch ./www sd0:/www` at your local web/config folder and keep coding in VS Code or any editor:
* **Debounced (`300 ms` default):** Merges rapid temporary save/rename events from editors into one clean upload.
* **`.efmignore` Aware:** Automatically skips `.git/`, `__pycache__/`, `*.tmp`, `*.swp`, `.DS_Store`, plus any patterns in a local `.efmignore`.
* **Automatic Delta & Atomic Commit:** Sends updated files `>16 KB` over 4 KB delta sync and small files via atomic staging.

### 5. Drop-In C++ Library (`EFMServer`)
Package [`firmware/`](firmware/) directly into any Arduino IDE (`library.properties`) or PlatformIO (`library.json`) project:
* **Mutex Safety:** Protect shared SPI buses between your own sensors/display/audio and EFM transfers via `efm.setStorageMutex()` (FreeRTOS) or portable `setStorageLockCallbacks()`.
* **Callbacks:** `efm.onFileChanged(...)` lets your sketch reload settings immediately when a file is uploaded, renamed, or deleted; `efm.onConsoleInput(...)` handles interactive terminal commands.
* **Thread-Safe Debug Logger:** Print to `efm.log` (`logf(...)`, `println(...)`) or forward ESP-IDF logs (`efm.captureEspLogs(true)`).

### 6. Zero-Install Browser App (`web_client/` PWA)
Open [`web_client/index.html`](web_client/index.html) (or deploy `web_client/` directly to GitHub Pages) in Chromium-based browsers (Chrome/Edge):
* **No Python installation required:** Connects directly via **WebSerial** (USB) or **WebBluetooth** (BLE NUS).
* **Offline Capable:** Includes `manifest.json` and a cache-first Service Worker (`sw.js`) so the field client works completely offline once cached.
* **Built-In Features:** File browser (`sd0:` & `flash:`), inline text editor, multiplexed Serial Monitor, hardware diagnostics, and ESP32 OTA flashing.

---

## Supported Boards, Wiring & Verified Benchmarks

Board pinouts and compile-time feature switches live in [`firmware/src/efm_config.h`](firmware/src/efm_config.h) and PlatformIO environments in [`firmware/platformio.ini`](firmware/platformio.ini).

| Board Profile | MCU & Memory | Default Link | Storage Drives | SD SPI Pins (`CS / MOSI / MISO / SCK`) |
|---|---|---|---|---|
| **Olimex ESP32-SBC-FabGL** *(Default ESP32)* | ESP32-WROVER-E (`240 MHz`, `4 MB` Flash, `8 MB` PSRAM) | USB-UART `921600` + Wi-Fi + BT SPP | `sd0:` (`20 MHz` SPI) + `flash:` (`LittleFS`) | `13 / 12 / 35 / 14` |
| **Olimex PICO-PC + Pico 2 W** *(RP2350)* | Dual Cortex-M33 (`150 MHz`, `4 MB` Flash, `520 KB` SRAM) | Native USB CDC + Wi-Fi + BLE | `sd0:` (`20 -> 12 -> 4 MHz` SPI) + `flash:` (`1 MB LittleFS`) | `22 / 7 / 4 / 6` |
| **ESP32-S2 / S3 / C3 / C6 / P4** | Espressif LX7 / RISC-V | Native USB CDC / HWCDC | `sd0:` (`SPI` / optional `SD_MMC`) + `flash:` | Configurable (`10 / 11 / 13 / 12` on S3) |
| **Raspberry Pi Pico (RP2040)** | Dual Cortex-M0+ (`264 KB` SRAM) | Native USB CDC | `sd0:` (`12 MHz` SPI) + `flash:` (`LittleFS`) | `17` (SPI0 default) |
| **STM32 / Teensy / AVR Mega** | ARM / AVR | USB CDC / UART | `sd0:` (+ `flash:` on supported targets) | Board defaults or `EFMConfig` |

> **SD Backends:** Default is standard Arduino SPI `SD`. Compile-time flags in [`efm_sd_backends.h`](firmware/src/efm_sd_backends.h) also support **1-bit/4-bit `SD_MMC`** (`SDIO`) and **`SdFat` exFAT** (for >32 GB cards).

### Verified Hardware Benchmarks & Resource Footprints

Measured live using the `EmbeddedAppWithLogs` sketch compiled with `--warnings all` (**0 compiler warnings**):

| Metric | Olimex ESP32-SBC-FabGL (`COM5`) | Olimex PICO-PC + Pico 2 W (`COM6`) |
|---|---|---|
| **MCU & Memory** | ESP32-WROVER-E (`240 MHz`, `4 MB` Flash, `8 MB` PSRAM) | RP2350 (`150 MHz`, `4 MB` Flash, `520 KB` SRAM, No PSRAM) |
| **Host Link & Windowing** | USB-UART `921600 baud` (`max_payload=16384 B`, `win=8`) | Native USB CDC (`max_payload=8200 B`, `win=4`) |
| **Firmware Flash / Static RAM** | `1,321,161 B` (`67%`) / `47,512 B` (`14%`) | `454,580 B` (`14%`) / `75,784 B` (`14%`) |
| **Runtime Free Heap / PSRAM** | `125,712 / 250,140 B` Heap · `3,403,003 / 4,191,467 B` PSRAM | `338,808 / 448,504 B` Heap · `0 B` PSRAM |
| **Key `HELLO` Capabilities** | `PSRAM`, `DUAL_CORE`, `OTA`, `WIFI`, `BT_SPP`, `LITTLEFS`, `DELTA_SYNC` | `NATIVE_USB`, `LITTLEFS`, `WIFI`, `DELTA_SYNC`, `SHA256` (`PSRAM=0`, `OTA=0`) |
| **`sd0:` Throughput (`12 MHz` SPI)** | — | Comp (`256 KB`): `525.4 / 842.0 KB/s` · Rand (`256 KB`): `137.7 / 230.6 KB/s` |
| **`sd0:` Throughput (`20 MHz` SPI)** | Uncomp `512 KB` UART resume download: `83.5 KB/s` | Comp (`255 KB`): `817.9 / 1,361.7 KB/s` · Rand (`256 KB`): `146.3 / 256.0 KB/s` |
| **`flash:` LittleFS (`63–64 KB`)** | Mounted & verified | Comp: `216.2 / 3,999.9 KB/s` · Rand: `97.6 / 292.2 KB/s` |
| **`128 KB` Block Delta Sync** | `30/32` blocks reused (`93.8%` wire savings) | `30/32` blocks reused (`93.8%` wire savings) |
| **15-Cycle Soak Leak Check** | `0 B` Heap drop (`124,872->124,872`), `0 B` PSRAM drop | `0 B` Heap drop (`338,648->338,648`) |

---

## Step-by-Step Getting Started

### Step 1: Flash the Firmware

Pick either the ready-to-run [`EmbeddedFileManager.ino`](firmware/EmbeddedFileManager/EmbeddedFileManager.ino) or [`EmbeddedAppWithLogs.ino`](firmware/examples/EmbeddedAppWithLogs/EmbeddedAppWithLogs.ino) (which also streams live 1 Hz heartbeats and handles `status` console commands):

**Option A — Arduino CLI (Olimex ESP32-SBC-FabGL):**
```bash
arduino-cli compile --fqbn esp32:esp32:esp32:PSRAM=enabled,FlashSize=4M,PartitionScheme=min_spiffs \
  --libraries firmware -u -p COM5 firmware/examples/EmbeddedAppWithLogs
```

**Option B — Arduino CLI (Olimex PICO-PC + Raspberry Pi Pico 2 W):**
```bash
arduino-cli compile --fqbn rp2040:rp2040:rpipico2w:flash=4194304_1048576 \
  --libraries firmware -u -p COM6 firmware/examples/EmbeddedAppWithLogs
```

**Option C — PlatformIO:**
```bash
# Olimex ESP32-SBC-FabGL:
pio run -d firmware -e olimex_fabgl -t upload

# Olimex PICO-PC + Pico 2 W:
pio run -d firmware -e olimex_pico_pc_2w -t upload
```

**Option D — Arduino IDE:**
1. Add `firmware/` via **Sketch -> Include Library -> Add .ZIP Library...** (or copy `firmware/` to your Arduino `libraries/` folder).
2. Open **File -> Examples -> EmbeddedFileManager -> StandaloneServer** (or **EmbeddedAppWithLogs**).
3. On 4 MB ESP32 with PSRAM, choose a partition table with OTA + LittleFS (e.g., `Minimal SPIFFS (1.9MB APP with OTA/190KB SPIFFS)` or [`partitions_4mb_ota_lfs.csv`](firmware/partitions_4mb_ota_lfs.csv)) and enable **PSRAM**.
4. Click **Upload**.

---

### Step 2: Install the Python CLI & Desktop App

Requires **Python 3.10+**.

```bash
# Core library + `efm` CLI (depends only on pyserial):
pip install -e ./python

# Recommended: install all optional desktop GUI, Wi-Fi mDNS, BLE, WebDAV mount & Watch extras:
pip install -e "./python[all]"
```

If you install selectively instead of `[all]`, optional features stay cleanly disabled with friendly notices rather than crashing:

| Extra | Packages | Unlocks |
|---|---|---|
| `[gui]` | `PyQt6`, `Pillow` | `efm-gui` desktop explorer & image preview |
| `[mdns]` | `zeroconf` | Automatic Wi-Fi device discovery (`_efm._tcp`) |
| `[ble]` | `bleak` | Bluetooth Low Energy (BLE NUS) transport |
| `[mount]` | `wsgidav`, `cheroot` | `efm mount` WebDAV backend (pure-stdlib fallback also built in) |
| `[fuse]` | `refuse` | Native OS filesystem mount (`--backend fuse`) |
| `[watch]` | `watchdog` | Instant OS filesystem notifications for `efm watch` (polling fallback built in) |

---

### Step 3: Connect Using GUI, CLI, or Browser

**Launch the Desktop Explorer:**
```bash
efm-gui
```
1. Select your port at the top (`Native USB` toggles automatically for CDC boards like Pico 2 W / ESP32-S3).
2. Click **Connect**. Use the drive switcher (`sd0:` / `flash:`), toolbar tools, transfer queue, and bottom **Serial Monitor** dock.

**Or test from the CLI in seconds:**
```bash
# Discover connected USB, Wi-Fi mDNS, and BLE devices
efm discover

# USB-UART board (e.g. Olimex ESP32-SBC-FabGL on COM5):
efm --port COM5 info
efm --port COM5 ls sd0:/

# Native USB CDC board (e.g. Pico 2 W on COM6):
efm --port COM6 --native-usb info
efm --port COM6 --native-usb ls flash:/
```

**Or use the Zero-Install Web App (`web_client/`):**
Serve `web_client/` over HTTP/HTTPS (e.g. `python -m http.server -d web_client 8000`) or open your deployed GitHub Pages URL in Chrome/Edge, click **Connect Serial** or **Connect BLE**, and browse files immediately without installing Python.

---

### Step 4: Embed `EFMServer` Into Your Own Firmware

```cpp
#include <EmbeddedFileManager.h>

EFMServer efm;

void setup() {
  Serial.begin(921600);

  EFMConfig cfg;
  cfg.sdCs = 13; cfg.sdMosi = 12; cfg.sdMiso = 35; cfg.sdSck = 14; // Example: ESP32-SBC-FabGL

  efm.onFileChanged([](const char* path, EfmFileEvent ev, void*) {
    efm.log.logf(EFM_LOG_INFO, "File updated (%d): %s\n", (int)ev, path);
  });

  efm.onConsoleInput([](const char* cmd, void*) {
    if (strcmp(cmd, "ping") == 0) efm.log.println("pong");
  });

  efm.begin(Serial, cfg);

#if defined(EFM_ARCH_ESP32)
  efm.startTask(0, 1, 8192); // Run protocol & multiplexed logger on Core 0
#endif
}

void loop() {
#if !defined(EFM_ARCH_ESP32)
  efm.poll(); // Service incoming frames cleanly on RP2040 / RP2350 / STM32 / AVR
#endif
  delay(1000);
  efm.log.println("sensor tick ok");
}
```

> **Tip for shared SPI peripherals:** If your main sketch also talks to an SD card or another SPI sensor on the same bus, pass a FreeRTOS mutex with `efm.setStorageMutex(spiMutex)` (or callbacks with `efm.setStorageLockCallbacks(lockFn, unlockFn)`).

---

## All 19 CLI Commands

Global connection flags go **before** the subcommand:
`--port COM5` · `--native-usb` · `--host 192.168.1.50 --tcp-port 8080` · `--bt COM8` · `--ble AA:BB:CC:DD:EE:FF` · `--mock` · `--drive flash:` · `--json`

| Command | Usage Example | Description |
|---|---|---|
| `discover` | `efm discover` | Scan Serial ports, Wi-Fi mDNS (`_efm._tcp`), and BLE NUS devices |
| `info` | `efm --port COM5 info` | Print protocol capabilities, mounted drives, CPU/RAM/PSRAM, and SD stats |
| `ls` | `efm --port COM5 ls sd0:/logs` | List files and directories with sizes and timestamps |
| `push` | `efm --port COM5 push ./app.json sd0:/app.json --atomic --delta` | Upload file or folder (`-r`); supports `--resume`, `--atomic`, `--delta`, `--no-compress` |
| `pull` | `efm --port COM5 pull sd0:/logs ./logs -r --resume` | Download file or directory (`-r`) with offset resume |
| `sync` | `efm --port COM5 sync ./dist sd0:/www --mode mirror --verify-hash` | Diff & sync directories (`push`, `pull`, `mirror`, `--dry-run`) |
| `rm` | `efm --port COM5 rm sd0:/old -r` | Remove file or recursively delete populated folders (`-r`) |
| `mkdir` | `efm --port COM5 mkdir sd0:/data/2026` | Create folders (automatically creates parent folders unless `--no-parents`) |
| `mv` | `efm --port COM5 mv sd0:/a.txt flash:/a.txt` | Rename or move files/directories (atomic same-drive; cross-drive supported) |
| `cp` | `efm --port COM5 cp sd0:/cfg.json flash:/cfg_bak.json` | Recursively copy files/folders on-device or across drives (`sd0: <-> flash:`) |
| `search` | `efm --port COM5 search sd0:/ --name log --ext .txt` | Search filenames, extensions, and size ranges recursively |
| `hash` | `efm --port COM5 hash sd0:/fw.bin --algo sha256 --compare ./fw.bin` | Compute hardware/device `crc32` or `sha256` and optionally match local file |
| `tail` | `efm --port COM5 tail sd0:/app.log -f` | Read log tail or follow live additions (`-f`) |
| `ota` | `efm --port COM5 ota sd0:/firmware.bin` | Flash ESP32 firmware binary from device storage (checks `CAP_OTA`) |
| `unmount` | `efm --port COM5 unmount` | Flush caches and safely unmount `sd0:` before physical removal |
| `remount` | `efm --port COM5 remount` | Re-mount `sd0:` after re-inserting the card |
| `monitor` | `efm --port COM5 monitor --log-file session.log` | Interactive multiplexed Serial Monitor + command prompt |
| `mount` | `efm --port COM5 mount --drive sd0: --port 8088 --mount-point Z:` | Mount `sd0:` or `flash:` locally via WebDAV (`--backend webdav`) or FUSE (`--backend fuse`) |
| `watch` | `efm --port COM5 watch ./local_www sd0:/www --initial-sync --delete` | Watch a local folder (`300 ms` debounce, `.efmignore`) and sync changes automatically |

---

## Project Layout & Deep Technical Docs

```text
Embedded-File-Manager/
├── firmware/
│   ├── EmbeddedFileManager/           # Ready-to-flash Arduino standalone sketch
│   ├── examples/
│   │   ├── StandaloneServer/          # Minimal EFMServer sketch
│   │   └── EmbeddedAppWithLogs/       # Full app loop + multiplexed logs + status console + hot-reload
│   ├── src/                           # C++ library core (EFMServer, protocol, storage, SD backends, transport, HAL)
│   ├── partitions_4mb_ota_lfs.csv     # 4 MB ESP32 dual-OTA + LittleFS partition table
│   ├── library.properties             # Arduino Library Manager manifest (v5.0.0)
│   ├── library.json                   # PlatformIO Registry manifest (v5.0.0)
│   └── platformio.ini                 # Ready environments (ESP32, Pico 2 W, S3, RP2040, STM32, Mega2560)
├── python/
│   ├── efm_core/                      # Protocol v2.6, Transports, EfmClient, SyncEngine, Delta, WebDAV/FUSE, Watcher, MockDevice
│   ├── efm_cli/                       # `efm` CLI entry point (19 subcommands)
│   └── efm_gui/                       # PyQt6 desktop explorer (`main_window.py`, `widgets/`, `tools/`)
├── web_client/                        # Offline-capable WebSerial + WebBluetooth PWA (`index.html`, `sw.js`, `manifest.json`, `js/`)
├── packaging/                         # PyInstaller single-binary spec & release verifier (`build_release.py`)
├── tests/                             # Mock, cross-layer compatibility, 25k fuzz/stress, GUI smoke & ESP32/Pico2W HIL suites
└── docs/
    ├── PROTOCOL.md                    # Binary Protocol v2.6 wire specification
    └── TECHNICAL_GUIDE.md             # Deep dive into architecture, compression, PSRAM async pipeline, and portability
```

Want the low-level engineering internals?
* **[Binary Protocol v2.6 Specification (`docs/PROTOCOL.md`)](docs/PROTOCOL.md)** — Exact header byte layout, all 30 command IDs, 16 error codes, 17 capability bits, sliding window ACK/NACK rules, and delta patch encoding.
* **[Technical Architecture Guide (`docs/TECHNICAL_GUIDE.md`)](docs/TECHNICAL_GUIDE.md)** — Stream multiplexing internals, FreeRTOS PSRAM async SD writer, `miniz` vs `efm_zlib_soft` compression, atomic `.efm.tmp` staging, and cross-architecture ESP32 vs RP2350 notes.
* **[Python Package Overview (`python/README.md`)](python/README.md)** — Programmatic Python API usage (`EfmClient`, `SerialTransport`, `WebDavServer`, `FolderWatcher`).
* **[Changelog (`CHANGELOG.md`)](CHANGELOG.md)** — Release history from v2.0 through v5.0 Lean Core.

---

## Troubleshooting & FAQ

* **My Pico 2 W / ESP32-S3 reboots or disappears when I connect (`BOOTSEL` or hang):**
  Native USB CDC boards must **never** receive a `1200 baud` open/close pulse unless intentionally entering bootloader mode. Pass `--native-usb` in CLI or verify the **Native USB** checkbox in `efm-gui` (checked automatically on detected Native USB ports like `VID 0x2E8A`).
* **`SD mount FAILED` at boot:**
  Double-check your CS/MOSI/MISO/SCK pins in [`firmware/src/efm_config.h`](firmware/src/efm_config.h) (`13/12/35/14` for Olimex ESP32-SBC-FabGL, `22/7/4/6` for Olimex PICO-PC + Pico 2 W) and ensure the card is formatted as **FAT16 / FAT32** (or enable `SdFat` exFAT backend for `>32 GB` exFAT cards). Remember `:` and `|` characters are illegal on FAT32 filenames (`sd0:`) while valid on `LittleFS` (`flash:`).
* **Windows `net use Z: http://127.0.0.1:8088` says network path not found:**
  Ensure Windows' built-in **WebClient** service is running (`Start-Service WebClient` in an elevated PowerShell window), or browse the WebDAV address with any WebDAV client / macOS Finder / Linux `davfs2`.
* **`efm` warns about `wsgidav`, `zeroconf`, or `bleak` missing:**
  Core transfers, CLI, WebDAV mount (via stdlib fallback), and folder watching (via polling fallback) still work out of the box. Install `pip install -e "./python[all]"` whenever you want every optional backend.
* **Can automated tests touch files on my SD card?**
  No. All Hardware-in-the-Loop suites snapshot the root directory before and after each test, never format drives, and operate exclusively inside isolated `/__efm_test__` directories that are deleted in `finally:` blocks.

---

## Automated Tests & Packaging

```powershell
$env:QT_QPA_PLATFORM = "offscreen"

# 1. Cross-layer protocol check, unit mock suite, v2.5 mux/mount/watch mock, 25k protocol fuzz/stress & mock GUI tests
pytest -v tests/test_protocol_cross_compat.py tests/test_protocol_mock.py tests/test_v25_mock.py tests/test_delta_and_fuzz_stress.py tests/test_gui_smoke.py -k "not live"

# 2. Web PWA protocol & deflate tests (Node.js)
node web_client/js/test_protocol.mjs

# 3. Package version sync verification (pyproject.toml, library.properties, library.json)
python packaging/build_release.py --check-manifests

# 4. Live Hardware-in-the-Loop (HIL) tests (isolated inside /__efm_test__)
pytest -v -s tests/test_hardware_hil.py      # Olimex ESP32-SBC-FabGL
pytest -v -s tests/test_pico2w_hil.py        # Olimex PICO-PC + Raspberry Pi Pico 2 W

# 5. Build standalone GUI executable via PyInstaller
python packaging/build_release.py --build-gui
```

---

## Support / Donate

Enjoying this project? Instead of buying me a coffee, please consider supporting LÖSEV (Foundation for Children with Leukemia) with a donation.

- [Donate to LÖSEV (English)](https://www.losev.org.tr/v6/en)
- [Donate to LÖSEV (Direct Page — TR)](https://www.losev.org.tr/bagis)
