#pragma once

#include <Arduino.h>

// =============================================================================
// Embedded File Manager v5.0 — Compile-Time Configuration & Board Profiles
// =============================================================================

#define EFM_FW_VERSION "5.0.0"
#define EFM_PROTO_VER_MAJOR 2
#define EFM_PROTO_VER_MINOR 6

// -----------------------------------------------------------------------------
// Architecture & Board Detection
// -----------------------------------------------------------------------------
#if defined(ESP32) || defined(ARDUINO_ARCH_ESP32)
  #define EFM_ARCH_ESP32 1
  #if defined(ESP_IDF_VERSION_MAJOR)
    #include <sdkconfig.h>
  #endif
#elif defined(ARDUINO_ARCH_RP2040)
  #define EFM_ARCH_RP2040 1
#elif defined(ARDUINO_ARCH_STM32)
  #define EFM_ARCH_STM32 1
#elif defined(TEENSYDUINO)
  #define EFM_ARCH_TEENSY 1
#elif defined(ESP8266) || defined(ARDUINO_ARCH_ESP8266)
  #define EFM_ARCH_ESP8266 1
#elif defined(__AVR__)
  #define EFM_ARCH_AVR 1
#endif

// Default board profile when none explicitly selected via build_flags
#if !defined(EFM_BOARD_OLIMEX_FABGL) && !defined(EFM_BOARD_OLIMEX_PICO_PC_2W) && \
    !defined(EFM_BOARD_ESP32_DEV) && !defined(EFM_BOARD_ESP32S3_USB) && \
    !defined(EFM_BOARD_RP2040) && !defined(EFM_BOARD_STM32) && \
    !defined(EFM_BOARD_TEENSY) && !defined(EFM_BOARD_ESP8266) && \
    !defined(EFM_BOARD_AVR_MEGA)
  #if defined(EFM_ARCH_ESP32)
    #if CONFIG_IDF_TARGET_ESP32S3 || CONFIG_IDF_TARGET_ESP32S2 || \
        CONFIG_IDF_TARGET_ESP32C3 || CONFIG_IDF_TARGET_ESP32C6 || \
        defined(CONFIG_IDF_TARGET_ESP32P4)
      #define EFM_BOARD_ESP32S3_USB 1
    #else
      #define EFM_BOARD_OLIMEX_FABGL 1
    #endif
  #elif defined(EFM_ARCH_RP2040)
    #if defined(ARDUINO_RASPBERRY_PI_PICO_2W) || defined(PICO_RP2350)
      #define EFM_BOARD_OLIMEX_PICO_PC_2W 1
    #else
      #define EFM_BOARD_RP2040 1
    #endif
  #elif defined(EFM_ARCH_STM32)
    #define EFM_BOARD_STM32 1
  #elif defined(EFM_ARCH_TEENSY)
    #define EFM_BOARD_TEENSY 1
  #elif defined(EFM_ARCH_ESP8266)
    #define EFM_BOARD_ESP8266 1
  #elif defined(EFM_ARCH_AVR)
    #define EFM_BOARD_AVR_MEGA 1
  #endif
#endif

// -----------------------------------------------------------------------------
// Board Profiles (Pins, SPI Frequency, Board Name)
// -----------------------------------------------------------------------------
#if defined(EFM_BOARD_OLIMEX_FABGL)
  #define EFM_BOARD_NAME    "Olimex ESP32-SBC-FabGL"
  #define EFM_SD_CS         13
  #define EFM_SD_MOSI       12
  #define EFM_SD_MISO       35
  #define EFM_SD_SCK        14
  #define EFM_SD_SPI_FREQ   20000000UL
  #define EFM_SD_HAS_CUSTOM_PINS 1

#elif defined(EFM_BOARD_ESP32S3_USB)
  #define EFM_BOARD_NAME    "ESP32-S3/Native-USB"
  #ifndef EFM_SD_CS
    #define EFM_SD_CS       10
  #endif
  #ifndef EFM_SD_MOSI
    #define EFM_SD_MOSI     11
  #endif
  #ifndef EFM_SD_MISO
    #define EFM_SD_MISO     13
  #endif
  #ifndef EFM_SD_SCK
    #define EFM_SD_SCK      12
  #endif
  #ifndef EFM_SD_SPI_FREQ
    #define EFM_SD_SPI_FREQ 20000000UL
  #endif
  #define EFM_SD_HAS_CUSTOM_PINS 1

#elif defined(EFM_BOARD_ESP32_DEV)
  #define EFM_BOARD_NAME    "ESP32 DevKit"
  #ifndef EFM_SD_CS
    #define EFM_SD_CS       5
  #endif
  #ifndef EFM_SD_MOSI
    #define EFM_SD_MOSI     23
  #endif
  #ifndef EFM_SD_MISO
    #define EFM_SD_MISO     19
  #endif
  #ifndef EFM_SD_SCK
    #define EFM_SD_SCK      18
  #endif
  #ifndef EFM_SD_SPI_FREQ
    #define EFM_SD_SPI_FREQ 20000000UL
  #endif
  #define EFM_SD_HAS_CUSTOM_PINS 1

#elif defined(EFM_BOARD_OLIMEX_PICO_PC_2W)
  #define EFM_BOARD_NAME    "Olimex PICO-PC (Pico 2 W)"
  #ifndef EFM_SD_CS
    #define EFM_SD_CS       22
  #endif
  #ifndef EFM_SD_MOSI
    #define EFM_SD_MOSI     7
  #endif
  #ifndef EFM_SD_MISO
    #define EFM_SD_MISO     4
  #endif
  #ifndef EFM_SD_SCK
    #define EFM_SD_SCK      6
  #endif
  #ifndef EFM_SD_SPI_FREQ
    // Verified stable at 20 MHz on Olimex PICO-PC; efm_storage falls back 20 MHz -> 12 MHz -> 4 MHz on slower cards
    #define EFM_SD_SPI_FREQ 20000000UL
  #endif
  #define EFM_SD_HAS_CUSTOM_PINS 1

#elif defined(EFM_BOARD_RP2040)
  #define EFM_BOARD_NAME    "RP2040 Pico"
  #ifndef EFM_SD_CS
    #define EFM_SD_CS       17
  #endif
  #define EFM_SD_SPI_FREQ   12000000UL
  #define EFM_SD_HAS_CUSTOM_PINS 0

#elif defined(EFM_BOARD_STM32)
  #define EFM_BOARD_NAME    "STM32"
  #ifndef EFM_SD_CS
    #define EFM_SD_CS       PA4
  #endif
  #define EFM_SD_SPI_FREQ   18000000UL
  #define EFM_SD_HAS_CUSTOM_PINS 0

#elif defined(EFM_BOARD_TEENSY)
  #define EFM_BOARD_NAME    "Teensy"
  #ifndef EFM_SD_CS
    #define EFM_SD_CS       BUILTIN_SDCARD
  #endif
  #define EFM_SD_SPI_FREQ   24000000UL
  #define EFM_SD_HAS_CUSTOM_PINS 0

#elif defined(EFM_BOARD_ESP8266)
  #define EFM_BOARD_NAME    "ESP8266"
  #ifndef EFM_SD_CS
    #define EFM_SD_CS       15
  #endif
  #define EFM_SD_SPI_FREQ   16000000UL
  #define EFM_SD_HAS_CUSTOM_PINS 0

#else
  #define EFM_BOARD_NAME    "Arduino AVR"
  #ifndef EFM_SD_CS
    #ifdef SS
      #define EFM_SD_CS     SS
    #else
      #define EFM_SD_CS     53
    #endif
  #endif
  #define EFM_SD_SPI_FREQ   4000000UL
  #define EFM_SD_HAS_CUSTOM_PINS 0
#endif

// -----------------------------------------------------------------------------
// Compile-Time Feature Flags (All overridable via compiler -D flags)
// -----------------------------------------------------------------------------
#ifndef EFM_ENABLE_NATIVE_USB
  #if (defined(ARDUINO_USB_CDC_ON_BOOT) && ARDUINO_USB_CDC_ON_BOOT == 1) || \
      defined(USBCON) || defined(USE_TINYUSB) || defined(EFM_ARCH_RP2040) || \
      defined(EFM_ARCH_TEENSY)
    #define EFM_ENABLE_NATIVE_USB 1
  #else
    #define EFM_ENABLE_NATIVE_USB 0
  #endif
#endif

#ifndef EFM_ENABLE_WIFI
  #if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_ESP8266) || \
      defined(ARDUINO_RASPBERRY_PI_PICO_W) || defined(ARDUINO_RASPBERRY_PI_PICO_2W) || \
      defined(PICO_CYW43_SUPPORTED)
    #define EFM_ENABLE_WIFI 1
  #else
    #define EFM_ENABLE_WIFI 0
  #endif
#endif

#ifndef EFM_ENABLE_BT_SPP
  #if defined(EFM_ARCH_ESP32) && defined(CONFIG_BT_ENABLED) && defined(CONFIG_BT_CLASSIC_ENABLED)
    #define EFM_ENABLE_BT_SPP 1
  #else
    #define EFM_ENABLE_BT_SPP 0
  #endif
#endif

#ifndef EFM_ENABLE_BLE
  #if defined(EFM_ARCH_ESP32) && defined(CONFIG_BT_ENABLED) && defined(CONFIG_BLUEDROID_ENABLED) && !EFM_ENABLE_BT_SPP
    #define EFM_ENABLE_BLE 1
  #else
    #define EFM_ENABLE_BLE 0
  #endif
#endif

#ifndef EFM_ENABLE_LITTLEFS
  #if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040) || defined(EFM_ARCH_ESP8266)
    #define EFM_ENABLE_LITTLEFS 1
  #else
    #define EFM_ENABLE_LITTLEFS 0
  #endif
#endif

#ifndef EFM_ENABLE_SPIFFS
  #define EFM_ENABLE_SPIFFS 0
#endif

#ifndef EFM_ENABLE_OTA
  #if defined(EFM_ARCH_ESP32)
    #define EFM_ENABLE_OTA 1
  #else
    #define EFM_ENABLE_OTA 0
  #endif
#endif

#ifndef EFM_ENABLE_COMPRESSION
  #if defined(EFM_ARCH_ESP32) || defined(PICO_RP2350)
    #define EFM_ENABLE_COMPRESSION 1
  #else
    #define EFM_ENABLE_COMPRESSION 0
  #endif
#endif

#ifndef EFM_ENABLE_DUAL_CORE_PIPELINE
  #if defined(EFM_ARCH_ESP32) && !defined(CONFIG_FREERTOS_UNICORE)
    #define EFM_ENABLE_DUAL_CORE_PIPELINE 1
  #else
    #define EFM_ENABLE_DUAL_CORE_PIPELINE 0
  #endif
#endif

// -----------------------------------------------------------------------------
// Storage Backends & Delta Sync Flags
// -----------------------------------------------------------------------------
#ifndef EFM_SD_BACKEND_SPI
  #if !defined(EFM_SD_BACKEND_SD_MMC_1BIT) && !defined(EFM_SD_BACKEND_SD_MMC_4BIT) && !defined(EFM_SD_BACKEND_SDFAT_EXFAT)
    #define EFM_SD_BACKEND_SPI 1
  #else
    #define EFM_SD_BACKEND_SPI 0
  #endif
#endif
#ifndef EFM_SD_BACKEND_SD_MMC_1BIT
  #define EFM_SD_BACKEND_SD_MMC_1BIT 0
#endif
#ifndef EFM_SD_BACKEND_SD_MMC_4BIT
  #define EFM_SD_BACKEND_SD_MMC_4BIT 0
#endif
#ifndef EFM_SD_BACKEND_SDFAT_EXFAT
  #define EFM_SD_BACKEND_SDFAT_EXFAT 0
#endif

#ifndef EFM_ENABLE_DELTA_SYNC
  #if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040)
    #define EFM_ENABLE_DELTA_SYNC 1
  #else
    #define EFM_ENABLE_DELTA_SYNC 0
  #endif
#endif

// -----------------------------------------------------------------------------
// Transport & Buffer Tuning
// -----------------------------------------------------------------------------
#ifndef EFM_UART_BAUD
  #if defined(EFM_ARCH_AVR)
    #define EFM_UART_BAUD 115200UL
  #else
    #define EFM_UART_BAUD 921600UL
  #endif
#endif

#ifndef EFM_UART_RX_BUF
  #if defined(EFM_ARCH_ESP32)
    #define EFM_UART_RX_BUF 32768
  #elif defined(PICO_RP2350)
    #define EFM_UART_RX_BUF 8192
  #else
    #define EFM_UART_RX_BUF 2048
  #endif
#endif

#ifndef EFM_MAX_PAYLOAD_HARD_CAP
  #if defined(EFM_ARCH_AVR)
    #define EFM_MAX_PAYLOAD_HARD_CAP 512
  #elif defined(EFM_ARCH_ESP32)
    #define EFM_MAX_PAYLOAD_HARD_CAP 16384
  #elif defined(PICO_RP2350)
    #define EFM_MAX_PAYLOAD_HARD_CAP 8200
  #else
    #define EFM_MAX_PAYLOAD_HARD_CAP 4096
  #endif
#endif

#ifndef EFM_MAX_WINDOW_CAP
  #if defined(EFM_ARCH_ESP32)
    #define EFM_MAX_WINDOW_CAP 8
  #elif defined(PICO_RP2350)
    #define EFM_MAX_WINDOW_CAP 4
  #elif defined(EFM_ARCH_RP2040)
    #define EFM_MAX_WINDOW_CAP 2
  #else
    #define EFM_MAX_WINDOW_CAP 1
  #endif
#endif

#ifndef EFM_WIFI_SSID
  #define EFM_WIFI_SSID ""
#endif

#ifndef EFM_WIFI_PASS
  #define EFM_WIFI_PASS ""
#endif

#ifndef EFM_WIFI_PORT
  #define EFM_WIFI_PORT 8080
#endif

#ifndef EFM_MDNS_HOSTNAME
  #define EFM_MDNS_HOSTNAME "efm-device"
#endif

#ifndef EFM_BT_NAME
  #define EFM_BT_NAME "EFM-ESP32-Storage"
#endif
