#pragma once

#include "efm_config.h"
#include <stdint.h>
#include <stddef.h>

// Capability bitmask (Protocol v2 Lean Core)
#define EFM_CAP_PSRAM         (1UL << 0)
#define EFM_CAP_DUAL_CORE     (1UL << 1)
#define EFM_CAP_COMPRESSION   (1UL << 2)
#define EFM_CAP_WIFI          (1UL << 3)
#define EFM_CAP_BT_SPP        (1UL << 4)
#define EFM_CAP_BLE           (1UL << 5)
#define EFM_CAP_LITTLEFS      (1UL << 6)
#define EFM_CAP_SPIFFS        (1UL << 7)
#define EFM_CAP_OTA           (1UL << 8)
#define EFM_CAP_SHA256        (1UL << 9)
#define EFM_CAP_RTC           (1UL << 10)
#define EFM_CAP_NATIVE_USB    (1UL << 11)
#define EFM_CAP_STREAM_MUX    (1UL << 12)
#define EFM_CAP_ATOMIC_UPLOAD (1UL << 13)
#define EFM_CAP_DELTA_SYNC    (1UL << 16)
#define EFM_CAP_SD_MMC        (1UL << 21)
#define EFM_CAP_EXFAT         (1UL << 22)

void efm_hal_init();

// Architecture & Hardware Info
const char* efm_hal_arch_name();
const char* efm_hal_chip_model();
uint32_t efm_hal_cpu_mhz();
uint8_t efm_hal_core_count();
bool efm_hal_has_psram();
uint32_t efm_hal_heap_total();
uint32_t efm_hal_heap_free();
uint32_t efm_hal_psram_total();
uint32_t efm_hal_psram_free();
uint32_t efm_hal_capabilities(bool littlefsMounted, bool spiffsMounted);

// Memory allocation preferring PSRAM when available
void* efm_hal_alloc_prefer_psram(size_t size);
void efm_hal_free(void* ptr);

// IEEE 802.3 CRC32 (incremental: pass crc=0 initially)
uint32_t efm_crc32_update(uint32_t crc, const uint8_t* data, size_t len);

// SHA-256 (supported on ESP32 / mbedTLS platforms)
class EfmSha256 {
public:
    EfmSha256();
    ~EfmSha256();
    bool begin();
    void update(const uint8_t* data, size_t len);
    bool finish(uint8_t outDigest[32]);
    static bool isSupported();
private:
    void* _ctx;
    bool _active;
};

// On-the-fly zlib compression / decompression (RFC 1950 zlib stream)
bool efm_hal_compression_supported();
bool efm_hal_compress(const uint8_t* src, size_t srcLen, uint8_t* dst, size_t dstCap, size_t* outLen);
bool efm_hal_decompress(const uint8_t* src, size_t srcLen, uint8_t* dst, size_t dstCap, size_t* outLen);

// RTC / Time synchronization
bool efm_hal_set_time(int64_t unixEpochSec);
int64_t efm_hal_get_time();

// Reboot helper
void efm_hal_restart();
