#include "efm_hal.h"
#include "efm_sd_backends.h"
#include <stdlib.h>
#include <string.h>

#if defined(EFM_ARCH_ESP32)
  #include <esp_system.h>
  #include <esp_heap_caps.h>
  #include <esp_rom_crc.h>
  #include <sys/time.h>
  #include <time.h>
  #include <mbedtls/version.h>
  #if __has_include(<mbedtls/sha256.h>)
    #include <mbedtls/sha256.h>
    #define EFM_ESP32_SHA256_LEGACY 1
  #elif __has_include(<psa/crypto.h>)
    #include <psa/crypto.h>
    #define EFM_ESP32_SHA256_PSA 1
  #endif
  #if EFM_ENABLE_COMPRESSION
    #if __has_include(<rom/miniz.h>)
      #include <rom/miniz.h>
      #define EFM_ESP32_ROM_MINIZ 1
    #else
      #include "efm_zlib_soft.h"
    #endif
  #endif
#elif defined(EFM_ARCH_RP2040)
  #include <sys/time.h>
  #include <time.h>
  #include <bearssl/bearssl_hash.h>
  #if EFM_ENABLE_COMPRESSION
    #include "efm_zlib_soft.h"
  #endif
#elif defined(EFM_ARCH_AVR)
  #include <avr/pgmspace.h>
#endif

#if defined(EFM_ARCH_ESP32) && EFM_ENABLE_COMPRESSION && defined(EFM_ESP32_ROM_MINIZ)
static tdefl_compressor* g_compressor = nullptr;
static tinfl_decompressor* g_decompressor = nullptr;
#endif

static int64_t g_softEpochBase = 0;
static uint32_t g_softMillisBase = 0;
static bool g_softTimeSet = false;

void efm_hal_init() {
#if defined(EFM_ARCH_ESP32) && EFM_ENABLE_COMPRESSION && defined(EFM_ESP32_ROM_MINIZ)
    if (psramFound()) {
        if (!g_compressor) {
            g_compressor = (tdefl_compressor*)efm_hal_alloc_prefer_psram(sizeof(tdefl_compressor));
        }
        if (!g_decompressor) {
            g_decompressor = (tinfl_decompressor*)efm_hal_alloc_prefer_psram(sizeof(tinfl_decompressor));
        }
    } else {
        if (!g_decompressor && ESP.getFreeHeap() > 90000) {
            g_decompressor = (tinfl_decompressor*)malloc(sizeof(tinfl_decompressor));
        }
    }
#endif
}

const char* efm_hal_arch_name() {
#if defined(EFM_ARCH_ESP32)
    return "ESP32";
#elif defined(PICO_RP2350)
    return "RP2350";
#elif defined(EFM_ARCH_RP2040)
    return "RP2040";
#elif defined(EFM_ARCH_STM32)
    return "STM32";
#elif defined(EFM_ARCH_TEENSY)
    return "Teensy";
#elif defined(EFM_ARCH_ESP8266)
    return "ESP8266";
#elif defined(EFM_ARCH_AVR)
    return "AVR";
#else
    return "Arduino";
#endif
}

const char* efm_hal_chip_model() {
#if defined(EFM_ARCH_ESP32)
    return ESP.getChipModel();
#elif defined(PICO_RP2350)
    return "RP2350";
#elif defined(EFM_ARCH_RP2040)
    return "RP2040";
#else
    return EFM_BOARD_NAME;
#endif
}

uint32_t efm_hal_cpu_mhz() {
#if defined(EFM_ARCH_ESP32)
    return (uint32_t)ESP.getCpuFreqMHz();
#else
    return (uint32_t)(F_CPU / 1000000UL);
#endif
}

uint8_t efm_hal_core_count() {
#if defined(EFM_ARCH_ESP32)
    return (uint8_t)ESP.getChipCores();
#elif defined(EFM_ARCH_RP2040)
    return 2;
#else
    return 1;
#endif
}

bool efm_hal_has_psram() {
#if defined(EFM_ARCH_ESP32)
    return psramFound();
#else
    return false;
#endif
}

uint32_t efm_hal_heap_total() {
#if defined(EFM_ARCH_ESP32)
    return (uint32_t)ESP.getHeapSize();
#elif defined(EFM_ARCH_RP2040)
    return (uint32_t)rp2040.getTotalHeap();
#else
    return 0;
#endif
}

uint32_t efm_hal_heap_free() {
#if defined(EFM_ARCH_ESP32)
    return (uint32_t)ESP.getFreeHeap();
#elif defined(EFM_ARCH_RP2040)
    return (uint32_t)rp2040.getFreeHeap();
#else
    return 0;
#endif
}

uint32_t efm_hal_psram_total() {
#if defined(EFM_ARCH_ESP32)
    return psramFound() ? (uint32_t)ESP.getPsramSize() : 0;
#else
    return 0;
#endif
}

uint32_t efm_hal_psram_free() {
#if defined(EFM_ARCH_ESP32)
    return psramFound() ? (uint32_t)ESP.getFreePsram() : 0;
#else
    return 0;
#endif
}

uint32_t efm_hal_capabilities(bool littlefsMounted, bool spiffsMounted) {
    uint32_t caps = 0;
    if (efm_hal_has_psram()) caps |= EFM_CAP_PSRAM;
#if EFM_ENABLE_DUAL_CORE_PIPELINE
    if (efm_hal_core_count() > 1) caps |= EFM_CAP_DUAL_CORE;
#endif
    if (efm_hal_compression_supported()) caps |= EFM_CAP_COMPRESSION;
#if EFM_ENABLE_WIFI
    caps |= EFM_CAP_WIFI;
#endif
#if EFM_ENABLE_BT_SPP
    caps |= EFM_CAP_BT_SPP;
#endif
#if EFM_ENABLE_BLE
    caps |= EFM_CAP_BLE;
#endif
    if (littlefsMounted) caps |= EFM_CAP_LITTLEFS;
    if (spiffsMounted) caps |= EFM_CAP_SPIFFS;
#if EFM_ENABLE_OTA
    caps |= EFM_CAP_OTA;
#endif
    if (EfmSha256::isSupported()) caps |= EFM_CAP_SHA256;
    caps |= EFM_CAP_RTC;
#if EFM_ENABLE_NATIVE_USB
    caps |= EFM_CAP_NATIVE_USB;
#endif
    caps |= EFM_CAP_STREAM_MUX;
    caps |= EFM_CAP_ATOMIC_UPLOAD;
#if EFM_ENABLE_DELTA_SYNC && (defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040))
    caps |= EFM_CAP_DELTA_SYNC;
#endif
    if (efm_sd_has_mmc_backend()) caps |= EFM_CAP_SD_MMC;
    if (efm_sd_has_exfat_backend()) caps |= EFM_CAP_EXFAT;
    return caps;
}

void* efm_hal_alloc_prefer_psram(size_t size) {
    if (size == 0) return nullptr;
#if defined(EFM_ARCH_ESP32)
    if (psramFound()) {
        void* p = heap_caps_malloc(size, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (p) return p;
    }
#endif
    return malloc(size);
}

void efm_hal_free(void* ptr) {
    if (ptr) free(ptr);
}

uint32_t efm_crc32_update(uint32_t crc, const uint8_t* data, size_t len) {
    if (!data || len == 0) return crc;
#if defined(EFM_ARCH_ESP32)
    return esp_rom_crc32_le(crc, data, (uint32_t)len);
#else
    uint32_t c = crc ^ 0xFFFFFFFFUL;
    for (size_t i = 0; i < len; ++i) {
        c ^= (uint32_t)data[i];
        for (uint8_t b = 0; b < 8; ++b) {
            if (c & 1UL) {
                c = (c >> 1) ^ 0xEDB88320UL;
            } else {
                c >>= 1;
            }
        }
    }
    return c ^ 0xFFFFFFFFUL;
#endif
}

EfmSha256::EfmSha256() : _ctx(nullptr), _active(false) {}

EfmSha256::~EfmSha256() {
#if defined(EFM_ARCH_ESP32) && defined(EFM_ESP32_SHA256_LEGACY)
    if (_ctx) {
        mbedtls_sha256_context* c = (mbedtls_sha256_context*)_ctx;
        mbedtls_sha256_free(c);
        free(c);
        _ctx = nullptr;
    }
#elif defined(EFM_ARCH_ESP32) && defined(EFM_ESP32_SHA256_PSA)
    if (_ctx) {
        psa_hash_operation_t* op = (psa_hash_operation_t*)_ctx;
        psa_hash_abort(op);
        free(op);
        _ctx = nullptr;
    }
#elif defined(EFM_ARCH_RP2040)
    if (_ctx) {
        free(_ctx);
        _ctx = nullptr;
    }
#endif
}

bool EfmSha256::isSupported() {
#if (defined(EFM_ARCH_ESP32) && (defined(EFM_ESP32_SHA256_LEGACY) || defined(EFM_ESP32_SHA256_PSA))) || defined(EFM_ARCH_RP2040)
    return true;
#else
    return false;
#endif
}

bool EfmSha256::begin() {
#if defined(EFM_ARCH_ESP32) && defined(EFM_ESP32_SHA256_LEGACY)
    if (!_ctx) {
        _ctx = malloc(sizeof(mbedtls_sha256_context));
        if (!_ctx) return false;
    }
    mbedtls_sha256_context* c = (mbedtls_sha256_context*)_ctx;
    mbedtls_sha256_init(c);
  #if defined(MBEDTLS_VERSION_NUMBER) && (MBEDTLS_VERSION_NUMBER >= 0x03000000)
    int rc = mbedtls_sha256_starts(c, 0);
  #else
    int rc = mbedtls_sha256_starts_ret(c, 0);
  #endif
    _active = (rc == 0);
    return _active;
#elif defined(EFM_ARCH_ESP32) && defined(EFM_ESP32_SHA256_PSA)
    if (psa_crypto_init() != PSA_SUCCESS) {
        _active = false;
        return false;
    }
    if (!_ctx) {
        _ctx = malloc(sizeof(psa_hash_operation_t));
        if (!_ctx) return false;
    }
    psa_hash_operation_t* op = (psa_hash_operation_t*)_ctx;
    *op = psa_hash_operation_init();
    _active = (psa_hash_setup(op, PSA_ALG_SHA_256) == PSA_SUCCESS);
    return _active;
#elif defined(EFM_ARCH_RP2040)
    if (!_ctx) {
        _ctx = malloc(sizeof(br_sha256_context));
        if (!_ctx) return false;
    }
    br_sha256_init((br_sha256_context*)_ctx);
    _active = true;
    return true;
#else
    return false;
#endif
}

void EfmSha256::update(const uint8_t* data, size_t len) {
#if defined(EFM_ARCH_ESP32) && defined(EFM_ESP32_SHA256_LEGACY)
    if (!_active || !data || len == 0) return;
    mbedtls_sha256_context* c = (mbedtls_sha256_context*)_ctx;
  #if defined(MBEDTLS_VERSION_NUMBER) && (MBEDTLS_VERSION_NUMBER >= 0x03000000)
    mbedtls_sha256_update(c, data, len);
  #else
    mbedtls_sha256_update_ret(c, data, len);
  #endif
#elif defined(EFM_ARCH_ESP32) && defined(EFM_ESP32_SHA256_PSA)
    if (!_active || !_ctx || !data || len == 0) return;
    psa_hash_update((psa_hash_operation_t*)_ctx, data, len);
#elif defined(EFM_ARCH_RP2040)
    if (!_active || !_ctx || !data || len == 0) return;
    br_sha256_update((br_sha256_context*)_ctx, data, len);
#else
    (void)data;
    (void)len;
#endif
}

bool EfmSha256::finish(uint8_t outDigest[32]) {
#if defined(EFM_ARCH_ESP32) && defined(EFM_ESP32_SHA256_LEGACY)
    if (!_active || !_ctx) return false;
    mbedtls_sha256_context* c = (mbedtls_sha256_context*)_ctx;
  #if defined(MBEDTLS_VERSION_NUMBER) && (MBEDTLS_VERSION_NUMBER >= 0x03000000)
    int rc = mbedtls_sha256_finish(c, outDigest);
  #else
    int rc = mbedtls_sha256_finish_ret(c, outDigest);
  #endif
    _active = false;
    return (rc == 0);
#elif defined(EFM_ARCH_ESP32) && defined(EFM_ESP32_SHA256_PSA)
    if (!_active || !_ctx || !outDigest) return false;
    size_t outLen = 0;
    psa_status_t st = psa_hash_finish((psa_hash_operation_t*)_ctx, outDigest, 32, &outLen);
    _active = false;
    return (st == PSA_SUCCESS && outLen == 32);
#elif defined(EFM_ARCH_RP2040)
    if (!_active || !_ctx || !outDigest) return false;
    br_sha256_out((const br_sha256_context*)_ctx, outDigest);
    _active = false;
    return true;
#else
    (void)outDigest;
    return false;
#endif
}

bool efm_hal_compression_supported() {
#if defined(EFM_ARCH_ESP32) && EFM_ENABLE_COMPRESSION && defined(EFM_ESP32_ROM_MINIZ)
    return (g_compressor != nullptr && g_decompressor != nullptr);
#elif EFM_ENABLE_COMPRESSION
    return true;
#else
    return false;
#endif
}

bool efm_hal_compress(const uint8_t* src, size_t srcLen, uint8_t* dst, size_t dstCap, size_t* outLen) {
#if defined(EFM_ARCH_ESP32) && EFM_ENABLE_COMPRESSION && defined(EFM_ESP32_ROM_MINIZ)
    if (!g_compressor || !src || !dst || !outLen || srcLen == 0 || dstCap == 0) return false;
    int flags = TDEFL_WRITE_ZLIB_HEADER | TDEFL_GREEDY_PARSING_FLAG | 16;
    if (tdefl_init(g_compressor, nullptr, nullptr, flags) != TDEFL_STATUS_OKAY) {
        return false;
    }
    size_t inBytes = srcLen;
    size_t outBytes = dstCap;
    tdefl_status st = tdefl_compress(g_compressor, src, &inBytes, dst, &outBytes, TDEFL_FINISH);
    if (st != TDEFL_STATUS_DONE || inBytes != srcLen || outBytes >= srcLen) {
        return false;
    }
    *outLen = outBytes;
    return true;
#elif EFM_ENABLE_COMPRESSION
    return efm_zlib_soft_compress(src, srcLen, dst, dstCap, outLen);
#else
    (void)src; (void)srcLen; (void)dst; (void)dstCap; (void)outLen;
    return false;
#endif
}

bool efm_hal_decompress(const uint8_t* src, size_t srcLen, uint8_t* dst, size_t dstCap, size_t* outLen) {
#if defined(EFM_ARCH_ESP32) && EFM_ENABLE_COMPRESSION && defined(EFM_ESP32_ROM_MINIZ)
    if (!g_decompressor || !src || !dst || !outLen || srcLen == 0 || dstCap == 0) return false;
    tinfl_init(g_decompressor);
    size_t inBytes = srcLen;
    size_t outBytes = dstCap;
    tinfl_status st = tinfl_decompress(
        g_decompressor,
        src,
        &inBytes,
        dst,
        dst,
        &outBytes,
        TINFL_FLAG_PARSE_ZLIB_HEADER | TINFL_FLAG_USING_NON_WRAPPING_OUTPUT_BUF
    );
    if (st != TINFL_STATUS_DONE) {
        return false;
    }
    *outLen = outBytes;
    return true;
#elif EFM_ENABLE_COMPRESSION
    return efm_zlib_soft_decompress(src, srcLen, dst, dstCap, outLen);
#else
    (void)src; (void)srcLen; (void)dst; (void)dstCap; (void)outLen;
    return false;
#endif
}

bool efm_hal_set_time(int64_t unixEpochSec) {
#if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040)
    struct timeval tv;
    tv.tv_sec = (time_t)unixEpochSec;
    tv.tv_usec = 0;
    settimeofday(&tv, nullptr);
#endif
    g_softEpochBase = unixEpochSec;
    g_softMillisBase = millis();
    g_softTimeSet = true;
    return true;
}

int64_t efm_hal_get_time() {
#if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040)
    time_t now = time(nullptr);
    if (now > 1600000000) return (int64_t)now;
#endif
    if (g_softTimeSet) {
        return g_softEpochBase + (int64_t)((millis() - g_softMillisBase) / 1000UL);
    }
    return 0;
}

void efm_hal_restart() {
#if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_ESP8266)
    ESP.restart();
#elif defined(EFM_ARCH_RP2040)
    rp2040.reboot();
#endif
}
