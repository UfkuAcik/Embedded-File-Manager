#include "efm_storage.h"
#include <SPI.h>

#if defined(EFM_ARCH_ESP32) && (EFM_SD_BACKEND_SD_MMC_1BIT || EFM_SD_BACKEND_SD_MMC_4BIT)
  #include <SD_MMC.h>
  #define EFM_SD_FS SD_MMC
  #define EFM_USING_SD_MMC 1
#else
  #include <SD.h>
  #define EFM_SD_FS SD
  #define EFM_USING_SD_MMC 0
#endif

#if EFM_ENABLE_LITTLEFS
  #include <LittleFS.h>
#endif

#if EFM_ENABLE_SPIFFS && defined(EFM_ARCH_ESP32)
  #include <SPIFFS.h>
#endif

#if EFM_ENABLE_OTA && defined(EFM_ARCH_ESP32)
  #include <Update.h>
#endif

#if EFM_ENABLE_DUAL_CORE_PIPELINE
  #include <freertos/FreeRTOS.h>
  #include <freertos/task.h>
  #include <freertos/queue.h>
  #include <freertos/semphr.h>
#endif

static File g_uploadFile;
static File g_downloadFile;

static const char* baseNameOf(const char* raw) {
    if (!raw) return "";
    const char* slash = strrchr(raw, '/');
    return slash ? (slash + 1) : raw;
}

static int64_t fileLastWrite(File& f) {
#if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040)
    return (int64_t)f.getLastWrite();
#else
    (void)f;
    return 0;
#endif
}

struct EfmStorageGuard {
    EfmStorage* st;
    explicit EfmStorageGuard(EfmStorage* s) : st(s) {
        if (st) st->lockStorage();
    }
    ~EfmStorageGuard() {
        if (st) st->unlockStorage();
    }
};

#if defined(EFM_ARCH_ESP32)
static void semLockFn(void* user) {
    SemaphoreHandle_t m = (SemaphoreHandle_t)user;
    if (m) xSemaphoreTake(m, portMAX_DELAY);
}
static void semUnlockFn(void* user) {
    SemaphoreHandle_t m = (SemaphoreHandle_t)user;
    if (m) xSemaphoreGive(m);
}
#endif

// =============================================================================
// Dual-Core Async Write Pipeline (ESP32 FreeRTOS) with Storage Mutex Guard
// =============================================================================
#if EFM_ENABLE_DUAL_CORE_PIPELINE
struct EfmAsyncJob {
    uint8_t* buf;
    size_t len;
    uint64_t offset;
    bool finish;
    bool abort;
};

static const size_t EFM_ASYNC_SLOTS = 12;
static const size_t EFM_ASYNC_SLOT_BYTES = 16400;

class EfmAsyncWriter {
public:
    EfmAsyncWriter()
        : _storage(nullptr), _initialized(false), _active(false), _writeError(false),
          _freeQ(nullptr), _workQ(nullptr), _doneSem(nullptr), _task(nullptr) {
        memset(_pool, 0, sizeof(_pool));
    }

    bool init(EfmStorage* storage) {
        _storage = storage;
        if (_initialized) return true;
        if (!efm_hal_has_psram() || efm_hal_core_count() < 2) return false;
        _freeQ = xQueueCreate(EFM_ASYNC_SLOTS, sizeof(uint8_t*));
        _workQ = xQueueCreate(EFM_ASYNC_SLOTS + 2, sizeof(EfmAsyncJob));
        _doneSem = xSemaphoreCreateBinary();
        if (!_freeQ || !_workQ || !_doneSem) return false;

        for (size_t i = 0; i < EFM_ASYNC_SLOTS; ++i) {
            _pool[i] = (uint8_t*)efm_hal_alloc_prefer_psram(EFM_ASYNC_SLOT_BYTES);
            if (!_pool[i]) return false;
            xQueueSend(_freeQ, &_pool[i], 0);
        }
        BaseType_t ok = xTaskCreatePinnedToCore(
            taskEntry, "efm_sd_wr", 4096, this, 2, &_task, 0
        );
        _initialized = (ok == pdPASS);
        return _initialized;
    }

    bool start(uint64_t initialPos) {
        if (!_initialized) return false;
        xSemaphoreTake(_doneSem, 0);
        _writeError = false;
        _filePos = initialPos;
        _active = true;
        return true;
    }

    bool submit(uint64_t offset, const uint8_t* data, size_t len) {
        if (!_active || _writeError || len > EFM_ASYNC_SLOT_BYTES) return false;
        uint8_t* slot = nullptr;
        if (xQueueReceive(_freeQ, &slot, pdMS_TO_TICKS(15000)) != pdTRUE || !slot) {
            return false;
        }
        memcpy(slot, data, len);
        EfmAsyncJob job{slot, len, offset, false, false};
        if (xQueueSend(_workQ, &job, pdMS_TO_TICKS(15000)) != pdTRUE) {
            xQueueSend(_freeQ, &slot, 0);
            return false;
        }
        return true;
    }

    bool flushAndEnd() {
        if (!_active) return false;
        EfmAsyncJob job{nullptr, 0, 0, true, false};
        xQueueSend(_workQ, &job, portMAX_DELAY);
        xSemaphoreTake(_doneSem, pdMS_TO_TICKS(30000));
        _active = false;
        return !_writeError;
    }

    void abort() {
        if (!_active) return;
        EfmAsyncJob job{nullptr, 0, 0, false, true};
        xQueueSend(_workQ, &job, portMAX_DELAY);
        xSemaphoreTake(_doneSem, pdMS_TO_TICKS(10000));
        _active = false;
    }

    bool isActive() const { return _active; }
    bool isAvailable() const { return _initialized; }

private:
    static void taskEntry(void* arg) {
        ((EfmAsyncWriter*)arg)->workerLoop();
    }

    void workerLoop() {
        EfmAsyncJob job;
        for (;;) {
            if (xQueueReceive(_workQ, &job, portMAX_DELAY) == pdTRUE) {
                if (job.abort) {
                    EfmAsyncJob rem;
                    while (xQueueReceive(_workQ, &rem, 0) == pdTRUE) {
                        if (rem.buf) xQueueSend(_freeQ, &rem.buf, 0);
                    }
                    EfmStorageGuard guard(_storage);
                    if (g_uploadFile) g_uploadFile.close();
                    xSemaphoreGive(_doneSem);
                } else if (job.finish) {
                    EfmStorageGuard guard(_storage);
                    if (g_uploadFile) {
                        g_uploadFile.flush();
                        g_uploadFile.close();
                    }
                    xSemaphoreGive(_doneSem);
                } else if (job.buf) {
                    {
                        EfmStorageGuard guard(_storage);
                        if (!_writeError && g_uploadFile) {
                            if (job.offset != _filePos) {
                                if (!g_uploadFile.seek((uint32_t)job.offset)) {
                                    _writeError = true;
                                } else {
                                    _filePos = job.offset;
                                }
                            }
                            if (!_writeError && job.len > 0) {
                                size_t w = g_uploadFile.write(job.buf, job.len);
                                if (w != job.len) {
                                    _writeError = true;
                                } else {
                                    _filePos += w;
                                }
                            }
                        }
                    }
                    xQueueSend(_freeQ, &job.buf, portMAX_DELAY);
                }
            }
        }
    }

    EfmStorage* _storage;
    bool _initialized;
    volatile bool _active;
    volatile bool _writeError;
    uint64_t _filePos = 0;
    uint8_t* _pool[EFM_ASYNC_SLOTS];
    QueueHandle_t _freeQ;
    QueueHandle_t _workQ;
    SemaphoreHandle_t _doneSem;
    TaskHandle_t _task;
};

static EfmAsyncWriter g_asyncWriter;
#endif

// =============================================================================
// EfmStorage Implementation
// =============================================================================
EfmStorage::EfmStorage()
    : _sdMounted(false),
      _flashMounted(false),
      _flashIsLittleFs(false),
      _flashIsSpiffs(false),
      _sdSpiHz(EFM_SD_SPI_FREQ),
      _ioScratch(nullptr),
      _ioScratchSize(0),
#if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040)
      _extSdFs(nullptr),
      _extFlashFs(nullptr),
#endif
      _lockFn(nullptr),
      _unlockFn(nullptr),
      _lockUser(nullptr),
#if defined(EFM_ARCH_ESP32)
      _espMutex(nullptr),
#endif
      _fileChangedCb(nullptr),
      _fileChangedUser(nullptr),
      _uploadActive(false),
      _uploadAtomic(false),
      _uploadDrive(EFM_DRIVE_SD0),
      _uploadWrittenSize(0),
      _uploadCrc(0),
      _downloadActive(false),
      _downloadDrive(EFM_DRIVE_SD0),
      _downloadTotalSize(0),
      _downloadPos(0) {}

void EfmStorage::begin(const EfmStorageConfig& cfg) {
    _cfg = cfg;
    _sdSpiHz = cfg.sdSpiFreq;

#if defined(EFM_ARCH_AVR)
    _ioScratchSize = 256;
#elif defined(EFM_ARCH_ESP32)
    _ioScratchSize = efm_hal_has_psram() ? 16384 : 4096;
#elif defined(PICO_RP2350)
    _ioScratchSize = 8192;
#elif defined(EFM_ARCH_RP2040)
    _ioScratchSize = 4096;
#else
    _ioScratchSize = 2048;
#endif
    if (!_ioScratch) {
        _ioScratch = (uint8_t*)efm_hal_alloc_prefer_psram(_ioScratchSize);
        if (!_ioScratch) {
            _ioScratchSize = 512;
            _ioScratch = (uint8_t*)malloc(_ioScratchSize);
        }
    }

    {
        EfmStorageGuard guard(this);
#if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040)
        if (_extSdFs == nullptr && cfg.autoMountSd) {
            mountSdCard();
        }
        if (_extFlashFs == nullptr && cfg.autoMountFlash) {
            mountFlashFs();
        }
#else
        if (cfg.autoMountSd) mountSdCard();
        if (cfg.autoMountFlash) mountFlashFs();
#endif
    }

#if EFM_ENABLE_DUAL_CORE_PIPELINE
    g_asyncWriter.init(this);
#endif
}

#if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040)
void EfmStorage::attachExternalSd(fs::FS* sdFs) {
    _extSdFs = sdFs;
    _sdMounted = (sdFs != nullptr);
}

void EfmStorage::attachExternalFlash(fs::FS* flashFs) {
    _extFlashFs = flashFs;
    _flashMounted = (flashFs != nullptr);
    if (_flashMounted) {
        _flashIsLittleFs = true;
    }
}
#endif

void EfmStorage::setStorageLockCallbacks(EfmLockFn lockFn, EfmLockFn unlockFn, void* user) {
    _lockFn = lockFn;
    _unlockFn = unlockFn;
    _lockUser = user;
}

#if defined(EFM_ARCH_ESP32)
void EfmStorage::setStorageMutex(SemaphoreHandle_t mutex) {
    _espMutex = mutex;
    if (mutex) {
        setStorageLockCallbacks(semLockFn, semUnlockFn, (void*)mutex);
    } else {
        setStorageLockCallbacks(nullptr, nullptr, nullptr);
    }
}
#endif

void EfmStorage::setFileChangedCallback(EfmFileChangedFn cb, void* user) {
    _fileChangedCb = cb;
    _fileChangedUser = user;
}

void EfmStorage::lockStorage() {
    if (_lockFn) _lockFn(_lockUser);
}

void EfmStorage::unlockStorage() {
    if (_unlockFn) _unlockFn(_lockUser);
}

void EfmStorage::notifyChanged(EfmDrive d, const String& relPath, EfmFileEvent evt) {
    if (_fileChangedCb) {
        String full = formatFullPath(d, relPath);
        _fileChangedCb(full.c_str(), evt, _fileChangedUser);
    }
}

bool EfmStorage::fsExists(EfmDrive d, const String& rel) const {
    if (d == EFM_DRIVE_SD0) {
#if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040)
        if (_extSdFs) return _extSdFs->exists(rel.c_str());
#endif
        return EFM_SD_FS.exists(rel.c_str());
    }
#if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040)
    if (_extFlashFs) return _extFlashFs->exists(rel.c_str());
#endif
#if EFM_ENABLE_LITTLEFS
    if (d == EFM_DRIVE_FLASH) return LittleFS.exists(rel.c_str());
#elif EFM_ENABLE_SPIFFS && defined(EFM_ARCH_ESP32)
    if (d == EFM_DRIVE_FLASH) return SPIFFS.exists(rel.c_str());
#endif
    return false;
}

File EfmStorage::fsOpen(EfmDrive d, const String& rel, const char* mode) const {
    if (d == EFM_DRIVE_SD0) {
#if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040)
        if (_extSdFs) return _extSdFs->open(rel.c_str(), mode);
#endif
#if !defined(EFM_ARCH_ESP32) && !defined(EFM_ARCH_RP2040) && !EFM_USING_SD_MMC
        if (strcmp(mode, "w") == 0) {
            if (SD.exists(rel.c_str())) SD.remove(rel.c_str());
            return SD.open(rel.c_str(), FILE_WRITE);
        }
        if (strcmp(mode, "r+") == 0 || strcmp(mode, "a") == 0) {
            return SD.open(rel.c_str(), FILE_WRITE);
        }
        return SD.open(rel.c_str(), FILE_READ);
#else
        return EFM_SD_FS.open(rel.c_str(), mode);
#endif
    }
#if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040)
    if (_extFlashFs) return _extFlashFs->open(rel.c_str(), mode);
#endif
#if EFM_ENABLE_LITTLEFS
    if (d == EFM_DRIVE_FLASH) return LittleFS.open(rel.c_str(), mode);
#elif EFM_ENABLE_SPIFFS && defined(EFM_ARCH_ESP32)
    if (d == EFM_DRIVE_FLASH) return SPIFFS.open(rel.c_str(), mode);
#endif
    return File();
}

bool EfmStorage::fsMkdir(EfmDrive d, const String& rel) const {
    if (d == EFM_DRIVE_SD0) {
#if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040)
        if (_extSdFs) return _extSdFs->mkdir(rel.c_str());
#endif
        return EFM_SD_FS.mkdir(rel.c_str());
    }
#if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040)
    if (_extFlashFs) return _extFlashFs->mkdir(rel.c_str());
#endif
#if EFM_ENABLE_LITTLEFS
    if (d == EFM_DRIVE_FLASH) return LittleFS.mkdir(rel.c_str());
#endif
    return false;
}

bool EfmStorage::fsRmdir(EfmDrive d, const String& rel) const {
    if (d == EFM_DRIVE_SD0) {
#if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040)
        if (_extSdFs) return _extSdFs->rmdir(rel.c_str());
#endif
        return EFM_SD_FS.rmdir(rel.c_str());
    }
#if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040)
    if (_extFlashFs) return _extFlashFs->rmdir(rel.c_str());
#endif
#if EFM_ENABLE_LITTLEFS
    if (d == EFM_DRIVE_FLASH) return LittleFS.rmdir(rel.c_str());
#endif
    return false;
}

bool EfmStorage::fsRemove(EfmDrive d, const String& rel) const {
    if (d == EFM_DRIVE_SD0) {
#if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040)
        if (_extSdFs) return _extSdFs->remove(rel.c_str());
#endif
        return EFM_SD_FS.remove(rel.c_str());
    }
#if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040)
    if (_extFlashFs) return _extFlashFs->remove(rel.c_str());
#endif
#if EFM_ENABLE_LITTLEFS
    if (d == EFM_DRIVE_FLASH) return LittleFS.remove(rel.c_str());
#elif EFM_ENABLE_SPIFFS && defined(EFM_ARCH_ESP32)
    if (d == EFM_DRIVE_FLASH) return SPIFFS.remove(rel.c_str());
#endif
    return false;
}

bool EfmStorage::fsRename(EfmDrive d, const String& src, const String& dst) const {
#if !defined(EFM_ARCH_ESP32) && !defined(EFM_ARCH_RP2040) && !EFM_USING_SD_MMC
    (void)d; (void)src; (void)dst;
    return false;
#else
    if (d == EFM_DRIVE_SD0) {
  #if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040)
        if (_extSdFs) return _extSdFs->rename(src.c_str(), dst.c_str());
  #endif
        return EFM_SD_FS.rename(src.c_str(), dst.c_str());
    }
  #if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040)
    if (_extFlashFs) return _extFlashFs->rename(src.c_str(), dst.c_str());
  #endif
  #if EFM_ENABLE_LITTLEFS
    if (d == EFM_DRIVE_FLASH) return LittleFS.rename(src.c_str(), dst.c_str());
  #elif EFM_ENABLE_SPIFFS && defined(EFM_ARCH_ESP32)
    if (d == EFM_DRIVE_FLASH) return SPIFFS.rename(src.c_str(), dst.c_str());
  #endif
    return false;
#endif
}

bool EfmStorage::mountSdCard() {
#if EFM_USING_SD_MMC && defined(EFM_ARCH_ESP32)
    bool mode1Bit = (EFM_SD_BACKEND_SD_MMC_1BIT != 0);
    if (SD_MMC.begin("/sdcard", mode1Bit)) {
        _sdMounted = true;
        _sdSpiHz = 40000000UL;
        return true;
    }
    _sdMounted = false;
    return false;
#elif EFM_SD_HAS_CUSTOM_PINS && defined(EFM_ARCH_ESP32)
    SPI.end();
    SPI.begin(_cfg.sdSck, _cfg.sdMiso, _cfg.sdMosi, _cfg.sdCs);
    const uint32_t freqs[] = { _cfg.sdSpiFreq, 10000000UL, 4000000UL };
    for (size_t i = 0; i < 3; ++i) {
        if (SD.begin(_cfg.sdCs, SPI, freqs[i])) {
            _sdMounted = true;
            _sdSpiHz = freqs[i];
            return true;
        }
        SD.end();
    }
    _sdMounted = false;
    return false;
#elif defined(EFM_ARCH_ESP32)
    if (SD.begin(_cfg.sdCs, SPI, _cfg.sdSpiFreq)) {
        _sdMounted = true;
        _sdSpiHz = _cfg.sdSpiFreq;
        return true;
    }
    _sdMounted = false;
    return false;
#elif defined(EFM_ARCH_RP2040)
  #if EFM_SD_HAS_CUSTOM_PINS
    SPI.end();
    SPI.setRX((pin_size_t)_cfg.sdMiso);
    SPI.setSCK((pin_size_t)_cfg.sdSck);
    SPI.setTX((pin_size_t)_cfg.sdMosi);
  #endif
    const uint32_t freqs[] = { _cfg.sdSpiFreq, 12000000UL, 4000000UL };
    for (size_t i = 0; i < 3; ++i) {
        if (i > 0 && freqs[i] == freqs[i - 1]) continue;
        if (i > 1 && freqs[i] == freqs[0]) continue;
        if (SD.begin(_cfg.sdCs, freqs[i], SPI)) {
            _sdMounted = true;
            _sdSpiHz = freqs[i];
            return true;
        }
        SD.end(false);
    }
    _sdMounted = false;
    return false;
#else
    if (SD.begin(_cfg.sdCs)) {
        _sdMounted = true;
        _sdSpiHz = _cfg.sdSpiFreq;
        return true;
    }
    _sdMounted = false;
    return false;
#endif
}

bool EfmStorage::mountFlashFs() {
#if EFM_ENABLE_LITTLEFS
  #if defined(EFM_ARCH_ESP32)
    if (LittleFS.begin(true)) {
        _flashMounted = true;
        _flashIsLittleFs = true;
        return true;
    }
  #else
    if (LittleFS.begin()) {
        _flashMounted = true;
        _flashIsLittleFs = true;
        return true;
    }
  #endif
#elif EFM_ENABLE_SPIFFS && defined(EFM_ARCH_ESP32)
    if (SPIFFS.begin(true)) {
        _flashMounted = true;
        _flashIsSpiffs = true;
        return true;
    }
#endif
    _flashMounted = false;
    return false;
}

bool EfmStorage::isMounted(EfmDrive d) const {
    return (d == EFM_DRIVE_SD0) ? _sdMounted : _flashMounted;
}

const char* EfmStorage::sdCardTypeStr() const {
    if (!_sdMounted) return "NONE";
#if defined(EFM_ARCH_ESP32)
    if (_extSdFs && _extSdFs != &EFM_SD_FS) return "EXT_FS";
    switch (EFM_SD_FS.cardType()) {
        case CARD_NONE: return "NONE";
        case CARD_MMC:  return "MMC";
        case CARD_SD:   return "SDSC";
        case CARD_SDHC: return (EFM_SD_FS.cardSize() > (uint64_t)32 * 1024 * 1024 * 1024ULL) ? "SDXC" : "SDHC";
        default:        return "UNKNOWN";
    }
#elif defined(EFM_ARCH_RP2040)
    uint8_t t = SD.type();
    if (t == 1 || t == 2) return "SDSC";
    if (t == 3) return "SDHC";
    return "SD";
#else
    return "SD";
#endif
}

const char* EfmStorage::sdFsTypeStr() const {
    if (!_sdMounted) return "NONE";
#if defined(EFM_ARCH_RP2040)
    uint8_t f = SD.fatType();
    if (f == 16) return "FAT16";
    if (f == 32) return "FAT32";
    if (f == 64) return "exFAT";
#endif
    return "FAT32";
}

const char* EfmStorage::flashFsTypeStr() const {
    if (!_flashMounted) return "NONE";
    if (_flashIsLittleFs) return "LittleFS";
    if (_flashIsSpiffs) return "SPIFFS";
    return "NONE";
}

EfmErrCode EfmStorage::parsePath(const char* raw, EfmDrive* outDrive, String& outRelPath) const {
    if (!raw) return EFM_ERR_INVALID_ARGS;
    String s(raw);
    s.replace('\\', '/');
    s.trim();

    EfmDrive drv = EFM_DRIVE_SD0;
    if (s.startsWith("sd0:") || s.startsWith("SD0:")) {
        drv = EFM_DRIVE_SD0;
        s = s.substring(4);
    } else if (s.startsWith("flash:") || s.startsWith("FLASH:")) {
        drv = EFM_DRIVE_FLASH;
        s = s.substring(6);
    }

    if (s.length() == 0) s = "/";
    if (s[0] != '/') s = "/" + s;

    String norm = "/";
    int i = 0;
    int n = (int)s.length();
    while (i < n) {
        while (i < n && s[i] == '/') ++i;
        if (i >= n) break;
        int start = i;
        while (i < n && s[i] != '/') ++i;
        String seg = s.substring(start, i);
        if (seg == "..") {
            return EFM_ERR_PERMISSION;
        }
        if (seg == ".") continue;
        if (norm.length() > 1) norm += "/";
        norm += seg;
    }

    if (outDrive) *outDrive = drv;
    outRelPath = norm;
    return EFM_ERR_OK;
}

String EfmStorage::formatFullPath(EfmDrive drive, const String& relPath) {
    String prefix = (drive == EFM_DRIVE_SD0) ? "sd0:" : "flash:";
    if (relPath.startsWith("/")) return prefix + relPath;
    return prefix + "/" + relPath;
}

String EfmStorage::makeTempRelPath(const String& relPath) {
    int slash = relPath.lastIndexOf('/');
    String dir = (slash <= 0) ? "/" : relPath.substring(0, slash);
    String base = (slash < 0) ? relPath : relPath.substring(slash + 1);
    String tmpName = "." + base + ".efm.tmp";
    return (dir == "/") ? ("/" + tmpName) : (dir + "/" + tmpName);
}

bool EfmStorage::getDriveInfo(EfmDrive drive, EfmDriveInfo& outInfo) {
    EfmStorageGuard guard(this);
    if (drive == EFM_DRIVE_SD0) {
        outInfo.name = "sd0:";
        outInfo.fsType = sdFsTypeStr();
        outInfo.mounted = _sdMounted;
        if (_sdMounted) {
#if defined(EFM_ARCH_ESP32)
            if (_extSdFs == nullptr || _extSdFs == &EFM_SD_FS) {
                outInfo.totalBytes = EFM_SD_FS.totalBytes();
                if (outInfo.totalBytes == 0) outInfo.totalBytes = EFM_SD_FS.cardSize();
                outInfo.usedBytes = EFM_SD_FS.usedBytes();
            } else {
                outInfo.totalBytes = 0;
                outInfo.usedBytes = 0;
            }
#elif defined(EFM_ARCH_RP2040)
            FSInfo info;
            if (SDFS.info(info)) {
                outInfo.totalBytes = info.totalBytes;
                outInfo.usedBytes = info.usedBytes;
            } else {
                outInfo.totalBytes = SD.size64();
                outInfo.usedBytes = 0;
            }
#else
            outInfo.totalBytes = 0;
            outInfo.usedBytes = 0;
#endif
        } else {
            outInfo.totalBytes = 0;
            outInfo.usedBytes = 0;
        }
        return _sdMounted;
    } else {
        outInfo.name = "flash:";
        outInfo.fsType = flashFsTypeStr();
        outInfo.mounted = _flashMounted;
        if (_flashMounted) {
#if EFM_ENABLE_LITTLEFS && defined(EFM_ARCH_ESP32)
            outInfo.totalBytes = LittleFS.totalBytes();
            outInfo.usedBytes = LittleFS.usedBytes();
#elif EFM_ENABLE_LITTLEFS && defined(EFM_ARCH_RP2040)
            FSInfo info;
            if (LittleFS.info(info)) {
                outInfo.totalBytes = info.totalBytes;
                outInfo.usedBytes = info.usedBytes;
            } else {
                outInfo.totalBytes = 0;
                outInfo.usedBytes = 0;
            }
#elif EFM_ENABLE_SPIFFS && defined(EFM_ARCH_ESP32)
            outInfo.totalBytes = SPIFFS.totalBytes();
            outInfo.usedBytes = SPIFFS.usedBytes();
#else
            outInfo.totalBytes = 0;
            outInfo.usedBytes = 0;
#endif
        } else {
            outInfo.totalBytes = 0;
            outInfo.usedBytes = 0;
        }
        return _flashMounted;
    }
}

bool EfmStorage::pathExists(EfmDrive d, const String& relPath) {
    if (relPath == "/") return isMounted(d);
    return fsExists(d, relPath);
}

bool EfmStorage::isDirPath(EfmDrive d, const String& relPath) {
    if (relPath == "/") return isMounted(d);
    File f = fsOpen(d, relPath, "r");
    if (!f) return false;
    bool dir = f.isDirectory();
    f.close();
    return dir;
}

bool EfmStorage::mkdirSingle(EfmDrive d, const String& relPath) {
    if (relPath == "/") return true;
    if (isDirPath(d, relPath)) return true;
    return fsMkdir(d, relPath);
}

bool EfmStorage::ensureParents(EfmDrive d, const String& relPath) {
    int slash = relPath.lastIndexOf('/');
    if (slash <= 0) return true;
    String parent = relPath.substring(0, slash);
    String cur = "";
    int pos = 1;
    while (pos < (int)parent.length()) {
        int nxt = parent.indexOf('/', pos);
        if (nxt < 0) nxt = (int)parent.length();
        cur += "/" + parent.substring(pos, nxt);
        if (!mkdirSingle(d, cur)) return false;
        pos = nxt + 1;
    }
    return true;
}

EfmErrCode EfmStorage::listDir(const char* path, EfmDirEntryFn cb, void* user) {
    EfmDrive d;
    String rel;
    EfmErrCode err = parsePath(path, &d, rel);
    if (err != EFM_ERR_OK) return err;
    if (!isMounted(d)) return EFM_ERR_NOT_MOUNTED;

    lockStorage();
    File dir = fsOpen(d, rel, "r");
    if (!dir) {
        unlockStorage();
        return EFM_ERR_NOT_FOUND;
    }
    if (!dir.isDirectory()) {
        dir.close();
        unlockStorage();
        return EFM_ERR_NOT_DIR;
    }

    File entry = dir.openNextFile();
    while (entry) {
        String nameStr = baseNameOf(entry.name());
        bool isD = entry.isDirectory();
        uint64_t sz = isD ? 0 : (uint64_t)entry.size();
        int64_t mt = fileLastWrite(entry);
        entry.close();
        unlockStorage();

        if (nameStr.length() > 0 && nameStr != "." && nameStr != "..") {
            EfmDirEntry e{nameStr, isD, sz, mt};
            if (cb && !cb(e, user)) {
                lockStorage();
                dir.close();
                unlockStorage();
                return EFM_ERR_ABORTED;
            }
        }
        lockStorage();
        entry = dir.openNextFile();
    }
    dir.close();
    unlockStorage();
    return EFM_ERR_OK;
}

EfmErrCode EfmStorage::mkdirPath(const char* path, bool recursive) {
    EfmDrive d;
    String rel;
    EfmErrCode err = parsePath(path, &d, rel);
    if (err != EFM_ERR_OK) return err;
    if (!isMounted(d)) return EFM_ERR_NOT_MOUNTED;
    if (rel == "/") return EFM_ERR_OK;

    {
        EfmStorageGuard guard(this);
        if (recursive) {
            if (!ensureParents(d, rel)) return EFM_ERR_IO;
        }
        if (!mkdirSingle(d, rel)) return EFM_ERR_IO;
    }
    notifyChanged(d, rel, EFM_EVT_MKDIR);
    return EFM_ERR_OK;
}

// =============================================================================
// Iterative Heap-Stack Tree Operations
// =============================================================================
struct StackNode {
    String path;
    bool visited;
};

struct CopyNode {
    String srcRel;
    String dstRel;
    bool isDir;
};

EfmErrCode EfmStorage::deletePathUnlocked(EfmDrive d, const String& rel, bool recursive, uint32_t* outDeleted,
                                          EfmProgressFn progCb, EfmAbortCheckFn abortCb, void* user) {
    if (!isMounted(d)) return EFM_ERR_NOT_MOUNTED;
    if (rel == "/") return EFM_ERR_PERMISSION;

    lockStorage();
    File f = fsOpen(d, rel, "r");
    if (!f) {
        unlockStorage();
        return EFM_ERR_NOT_FOUND;
    }
    bool isDir = f.isDirectory();
    f.close();

    uint32_t deleted = 0;
    if (!isDir) {
        bool ok = fsRemove(d, rel);
        unlockStorage();
        if (!ok) return EFM_ERR_IO;
        if (outDeleted) *outDeleted = 1;
        return EFM_ERR_OK;
    }

    if (!recursive) {
        bool ok = fsRmdir(d, rel);
        unlockStorage();
        if (!ok) return EFM_ERR_IO;
        if (outDeleted) *outDeleted = 1;
        return EFM_ERR_OK;
    }
    unlockStorage();

    size_t cap = 64, top = 0;
    StackNode* stack = new StackNode[cap];
    stack[top++] = {rel, false};

    EfmErrCode result = EFM_ERR_OK;
    while (top > 0) {
        if (abortCb && abortCb(user)) {
            result = EFM_ERR_ABORTED;
            break;
        }
        StackNode& cur = stack[top - 1];
        if (cur.visited) {
            String dirToRemove = cur.path;
            --top;
            lockStorage();
            bool ok = fsRmdir(d, dirToRemove);
            unlockStorage();
            if (!ok) {
                result = EFM_ERR_IO;
                break;
            }
            ++deleted;
            if (progCb) progCb(deleted, deleted + top, user);
            continue;
        }

        cur.visited = true;
        String curPath = cur.path;
        lockStorage();
        File dir = fsOpen(d, curPath, "r");
        if (!dir) {
            unlockStorage();
            result = EFM_ERR_IO;
            break;
        }
        File child = dir.openNextFile();
        while (child) {
            String nm = baseNameOf(child.name());
            bool childIsDir = child.isDirectory();
            child.close();

            if (nm.length() > 0 && nm != "." && nm != "..") {
                String childPath = (curPath == "/") ? ("/" + nm) : (curPath + "/" + nm);
                if (childIsDir) {
                    if (top >= cap) {
                        size_t newCap = cap * 2;
                        StackNode* nextArr = new StackNode[newCap];
                        for (size_t k = 0; k < top; ++k) nextArr[k] = stack[k];
                        delete[] stack;
                        stack = nextArr;
                        cap = newCap;
                    }
                    stack[top++] = {childPath, false};
                } else {
                    if (!fsRemove(d, childPath)) {
                        result = EFM_ERR_IO;
                        break;
                    }
                    ++deleted;
                    if (progCb && (deleted % 8 == 0)) {
                        unlockStorage();
                        progCb(deleted, deleted + top, user);
                        lockStorage();
                    }
                }
            }
            if (abortCb && abortCb(user)) {
                result = EFM_ERR_ABORTED;
                break;
            }
            child = dir.openNextFile();
        }
        dir.close();
        unlockStorage();
        if (result != EFM_ERR_OK) break;
    }

    delete[] stack;
    if (outDeleted) *outDeleted = deleted;
    return result;
}

EfmErrCode EfmStorage::deletePath(const char* path, bool recursive, uint32_t* outDeleted,
                                  EfmProgressFn progCb, EfmAbortCheckFn abortCb, void* user) {
    EfmDrive d;
    String rel;
    EfmErrCode err = parsePath(path, &d, rel);
    if (err != EFM_ERR_OK) return err;
    err = deletePathUnlocked(d, rel, recursive, outDeleted, progCb, abortCb, user);
    if (err == EFM_ERR_OK) {
        notifyChanged(d, rel, EFM_EVT_DELETE);
    }
    return err;
}

EfmErrCode EfmStorage::computeTreeSizeUnlocked(EfmDrive d, const String& relPath, uint64_t* outBytes,
                                               EfmAbortCheckFn abortCb, void* user) {
    lockStorage();
    File root = fsOpen(d, relPath, "r");
    if (!root) {
        unlockStorage();
        return EFM_ERR_NOT_FOUND;
    }
    if (!root.isDirectory()) {
        *outBytes = (uint64_t)root.size();
        root.close();
        unlockStorage();
        return EFM_ERR_OK;
    }
    root.close();
    unlockStorage();

    uint64_t total = 0;
    size_t cap = 64, top = 0;
    String* stack = new String[cap];
    stack[top++] = relPath;

    EfmErrCode res = EFM_ERR_OK;
    while (top > 0) {
        if (abortCb && abortCb(user)) { res = EFM_ERR_ABORTED; break; }
        String cur = stack[--top];
        lockStorage();
        File dir = fsOpen(d, cur, "r");
        if (!dir) { unlockStorage(); continue; }
        File ch = dir.openNextFile();
        while (ch) {
            String nm = baseNameOf(ch.name());
            bool isD = ch.isDirectory();
            uint64_t sz = isD ? 0 : (uint64_t)ch.size();
            ch.close();
            if (nm.length() > 0 && nm != "." && nm != "..") {
                if (isD) {
                    if (top >= cap) {
                        size_t nc = cap * 2;
                        String* na = new String[nc];
                        for (size_t k = 0; k < top; ++k) na[k] = stack[k];
                        delete[] stack;
                        stack = na;
                        cap = nc;
                    }
                    stack[top++] = (cur == "/") ? ("/" + nm) : (cur + "/" + nm);
                } else {
                    total += sz;
                }
            }
            if (abortCb && abortCb(user)) { res = EFM_ERR_ABORTED; break; }
            ch = dir.openNextFile();
        }
        dir.close();
        unlockStorage();
        if (res != EFM_ERR_OK) break;
    }
    delete[] stack;
    *outBytes = total;
    return res;
}

EfmErrCode EfmStorage::copySingleFileUnlocked(EfmDrive srcD, const String& srcRel, EfmDrive dstD, const String& dstRel,
                                              uint64_t* totalCopied, uint64_t grandTotal,
                                              EfmProgressFn progCb, EfmAbortCheckFn abortCb, void* user) {
    if (!_ioScratch) return EFM_ERR_IO;
    lockStorage();
    File src = fsOpen(srcD, srcRel, "r");
    if (!src) { unlockStorage(); return EFM_ERR_NOT_FOUND; }
    if (src.isDirectory()) { src.close(); unlockStorage(); return EFM_ERR_IS_DIR; }

    ensureParents(dstD, dstRel);
    File dst = fsOpen(dstD, dstRel, "w");
    if (!dst) { src.close(); unlockStorage(); return EFM_ERR_IO; }

    uint32_t lastProg = millis();
    EfmErrCode res = EFM_ERR_OK;
    while (src.available()) {
        size_t n = src.read(_ioScratch, _ioScratchSize);
        if (n == 0) break;
        size_t w = dst.write(_ioScratch, n);
        if (w != n) { res = EFM_ERR_NO_SPACE; break; }
        *totalCopied += w;
        if (abortCb && abortCb(user)) { res = EFM_ERR_ABORTED; break; }
        if (progCb && (millis() - lastProg > 150)) {
            unlockStorage();
            progCb(*totalCopied, grandTotal, user);
            lastProg = millis();
            lockStorage();
        }
    }
    src.close();
    dst.close();
    if (res != EFM_ERR_OK) {
        fsRemove(dstD, dstRel);
    }
    unlockStorage();
    return res;
}

EfmErrCode EfmStorage::copyPathUnlocked(EfmDrive srcD, const String& srcRel, EfmDrive dstD, const String& dstRel,
                                        uint64_t* outBytes, uint32_t* outItems,
                                        EfmProgressFn progCb, EfmAbortCheckFn abortCb, void* user) {
    if (!isMounted(srcD) || !isMounted(dstD)) return EFM_ERR_NOT_MOUNTED;
    if (srcD == dstD && srcRel == dstRel) return EFM_ERR_INVALID_ARGS;
    if (srcD == dstD && dstRel.startsWith(srcRel + "/")) return EFM_ERR_INVALID_ARGS;

    uint64_t grandTotal = 0;
    EfmErrCode err = computeTreeSizeUnlocked(srcD, srcRel, &grandTotal, abortCb, user);
    if (err != EFM_ERR_OK) return err;

    lockStorage();
    File root = fsOpen(srcD, srcRel, "r");
    if (!root) { unlockStorage(); return EFM_ERR_NOT_FOUND; }
    bool rootIsDir = root.isDirectory();
    root.close();
    unlockStorage();

    uint64_t copiedBytes = 0;
    uint32_t copiedItems = 0;

    if (!rootIsDir) {
        err = copySingleFileUnlocked(srcD, srcRel, dstD, dstRel, &copiedBytes, grandTotal, progCb, abortCb, user);
        if (err == EFM_ERR_OK) {
            copiedItems = 1;
            if (progCb) progCb(copiedBytes, grandTotal, user);
        }
        if (outBytes) *outBytes = copiedBytes;
        if (outItems) *outItems = copiedItems;
        return err;
    }

    size_t cap = 64, top = 0;
    CopyNode* stack = new CopyNode[cap];
    stack[top++] = {srcRel, dstRel, true};

    EfmErrCode res = EFM_ERR_OK;
    while (top > 0) {
        if (abortCb && abortCb(user)) { res = EFM_ERR_ABORTED; break; }
        CopyNode cur = stack[--top];
        if (!cur.isDir) {
            res = copySingleFileUnlocked(srcD, cur.srcRel, dstD, cur.dstRel, &copiedBytes, grandTotal, progCb, abortCb, user);
            if (res != EFM_ERR_OK) break;
            ++copiedItems;
            continue;
        }

        lockStorage();
        if (!ensureParents(dstD, cur.dstRel) || !mkdirSingle(dstD, cur.dstRel)) {
            unlockStorage();
            res = EFM_ERR_IO;
            break;
        }
        ++copiedItems;

        File dir = fsOpen(srcD, cur.srcRel, "r");
        if (!dir) { unlockStorage(); res = EFM_ERR_IO; break; }
        File ch = dir.openNextFile();
        while (ch) {
            String nm = baseNameOf(ch.name());
            bool isD = ch.isDirectory();
            ch.close();
            if (nm.length() > 0 && nm != "." && nm != "..") {
                String cSrc = (cur.srcRel == "/") ? ("/" + nm) : (cur.srcRel + "/" + nm);
                String cDst = (cur.dstRel == "/") ? ("/" + nm) : (cur.dstRel + "/" + nm);
                if (top >= cap) {
                    size_t nc = cap * 2;
                    CopyNode* na = new CopyNode[nc];
                    for (size_t k = 0; k < top; ++k) na[k] = stack[k];
                    delete[] stack;
                    stack = na;
                    cap = nc;
                }
                stack[top++] = {cSrc, cDst, isD};
            }
            if (abortCb && abortCb(user)) { res = EFM_ERR_ABORTED; break; }
            ch = dir.openNextFile();
        }
        dir.close();
        unlockStorage();
        if (res != EFM_ERR_OK) break;
    }

    delete[] stack;
    if (res == EFM_ERR_OK && progCb) progCb(copiedBytes, grandTotal, user);
    if (outBytes) *outBytes = copiedBytes;
    if (outItems) *outItems = copiedItems;
    return res;
}

EfmErrCode EfmStorage::copyPath(const char* srcPath, const char* dstPath, uint64_t* outBytes, uint32_t* outItems,
                                EfmProgressFn progCb, EfmAbortCheckFn abortCb, void* user) {
    EfmDrive srcD, dstD;
    String srcRel, dstRel;
    EfmErrCode err = parsePath(srcPath, &srcD, srcRel);
    if (err != EFM_ERR_OK) return err;
    err = parsePath(dstPath, &dstD, dstRel);
    if (err != EFM_ERR_OK) return err;
    err = copyPathUnlocked(srcD, srcRel, dstD, dstRel, outBytes, outItems, progCb, abortCb, user);
    if (err == EFM_ERR_OK) {
        notifyChanged(dstD, dstRel, EFM_EVT_COPY);
    }
    return err;
}

EfmErrCode EfmStorage::renameMove(const char* srcPath, const char* dstPath,
                                  EfmProgressFn progCb, EfmAbortCheckFn abortCb, void* user) {
    EfmDrive srcD, dstD;
    String srcRel, dstRel;
    EfmErrCode err = parsePath(srcPath, &srcD, srcRel);
    if (err != EFM_ERR_OK) return err;
    err = parsePath(dstPath, &dstD, dstRel);
    if (err != EFM_ERR_OK) return err;
    if (!isMounted(srcD) || !isMounted(dstD)) return EFM_ERR_NOT_MOUNTED;
    if (srcRel == "/") return EFM_ERR_PERMISSION;

    lockStorage();
    if (!pathExists(srcD, srcRel)) { unlockStorage(); return EFM_ERR_NOT_FOUND; }
    if (srcD == dstD && srcRel == dstRel) { unlockStorage(); return EFM_ERR_OK; }

    if (srcD == dstD) {
        ensureParents(dstD, dstRel);
        if (fsRename(srcD, srcRel, dstRel)) {
            unlockStorage();
            notifyChanged(dstD, dstRel, EFM_EVT_RENAME);
            return EFM_ERR_OK;
        }
    }
    unlockStorage();

    err = copyPathUnlocked(srcD, srcRel, dstD, dstRel, nullptr, nullptr, progCb, abortCb, user);
    if (err != EFM_ERR_OK) return err;
    err = deletePathUnlocked(srcD, srcRel, true, nullptr, nullptr, abortCb, user);
    if (err == EFM_ERR_OK) {
        notifyChanged(dstD, dstRel, EFM_EVT_RENAME);
    }
    return err;
}

// =============================================================================
// Search, Hash, Read Tail, OTA, Unmount/Remount
// =============================================================================
static bool containsIgnoreCase(const String& haystack, const String& needle) {
    if (needle.length() == 0) return true;
    String h = haystack;
    String n = needle;
    h.toLowerCase();
    n.toLowerCase();
    return h.indexOf(n) >= 0;
}

static bool endsWithIgnoreCase(const String& name, const String& ext) {
    if (ext.length() == 0) return true;
    String n = name;
    String e = ext;
    n.toLowerCase();
    e.toLowerCase();
    if (!e.startsWith(".")) e = "." + e;
    return n.endsWith(e);
}

EfmErrCode EfmStorage::search(const char* rootPath, const char* nameSubstr, const char* extFilter,
                              uint64_t minSize, uint64_t maxSize, uint32_t maxResults,
                              uint32_t* outMatched, bool* outTruncated,
                              EfmSearchMatchFn cb, void* cbUser, EfmAbortCheckFn abortCb, void* abortUser) {
    EfmDrive d;
    String rel;
    EfmErrCode err = parsePath(rootPath, &d, rel);
    if (err != EFM_ERR_OK) return err;
    if (!isMounted(d)) return EFM_ERR_NOT_MOUNTED;

    lockStorage();
    bool isD0 = isDirPath(d, rel);
    unlockStorage();
    if (!isD0) return EFM_ERR_NOT_DIR;

    String q(nameSubstr ? nameSubstr : "");
    String ext(extFilter ? extFilter : "");
    uint32_t matched = 0;
    bool truncated = false;

    size_t cap = 64, top = 0;
    String* stack = new String[cap];
    stack[top++] = rel;

    EfmErrCode res = EFM_ERR_OK;
    while (top > 0) {
        if (abortCb && abortCb(abortUser)) { res = EFM_ERR_ABORTED; break; }
        String cur = stack[--top];
        lockStorage();
        File dir = fsOpen(d, cur, "r");
        if (!dir) { unlockStorage(); continue; }
        File ch = dir.openNextFile();
        while (ch) {
            String nm = baseNameOf(ch.name());
            bool isD = ch.isDirectory();
            uint64_t sz = isD ? 0 : (uint64_t)ch.size();
            int64_t mt = fileLastWrite(ch);
            ch.close();

            if (nm.length() > 0 && nm != "." && nm != "..") {
                String childRel = (cur == "/") ? ("/" + nm) : (cur + "/" + nm);
                bool matchName = containsIgnoreCase(nm, q);
                bool matchExt = ext.length() == 0 ? true : (!isD && endsWithIgnoreCase(nm, ext));
                bool matchSize = isD ? (minSize == 0 && ext.length() == 0) : (sz >= minSize && sz <= maxSize);

                if (matchName && matchExt && matchSize) {
                    if (maxResults > 0 && matched >= maxResults) {
                        truncated = true;
                        break;
                    }
                    ++matched;
                    if (cb) {
                        unlockStorage();
                        bool cont = cb(formatFullPath(d, childRel), isD, sz, mt, cbUser);
                        lockStorage();
                        if (!cont) {
                            res = EFM_ERR_ABORTED;
                            break;
                        }
                    }
                }
                if (isD) {
                    if (top >= cap) {
                        size_t nc = cap * 2;
                        String* na = new String[nc];
                        for (size_t k = 0; k < top; ++k) na[k] = stack[k];
                        delete[] stack;
                        stack = na;
                        cap = nc;
                    }
                    stack[top++] = childRel;
                }
            }
            if (abortCb && abortCb(abortUser)) { res = EFM_ERR_ABORTED; break; }
            ch = dir.openNextFile();
        }
        dir.close();
        unlockStorage();
        if (truncated || res != EFM_ERR_OK) break;
    }

    delete[] stack;
    if (outMatched) *outMatched = matched;
    if (outTruncated) *outTruncated = truncated;
    return res;
}

EfmErrCode EfmStorage::computeHash(const char* path, uint8_t algo, uint8_t outDigest[32], uint8_t* outDigestLen,
                                   uint64_t* outFileSize, EfmProgressFn progCb, EfmAbortCheckFn abortCb, void* user) {
    if (!_ioScratch) return EFM_ERR_IO;
    EfmDrive d;
    String rel;
    EfmErrCode err = parsePath(path, &d, rel);
    if (err != EFM_ERR_OK) return err;
    if (!isMounted(d)) return EFM_ERR_NOT_MOUNTED;

    lockStorage();
    File f = fsOpen(d, rel, "r");
    if (!f) { unlockStorage(); return EFM_ERR_NOT_FOUND; }
    if (f.isDirectory()) { f.close(); unlockStorage(); return EFM_ERR_IS_DIR; }

    uint64_t total = (uint64_t)f.size();
    uint64_t done = 0;
    uint32_t lastProg = millis();

    if (algo == 0) {
        uint32_t crc = 0;
        while (f.available()) {
            size_t n = f.read(_ioScratch, _ioScratchSize);
            unlockStorage();
            if (abortCb && abortCb(user)) {
                lockStorage(); f.close(); unlockStorage();
                return EFM_ERR_ABORTED;
            }
            if (n == 0) { lockStorage(); break; }
            crc = efm_crc32_update(crc, _ioScratch, n);
            done += n;
            if (progCb && (millis() - lastProg > 150)) {
                progCb(done, total, user);
                lastProg = millis();
            }
            lockStorage();
        }
        f.close();
        unlockStorage();
        outDigest[0] = crc & 0xFF;
        outDigest[1] = (crc >> 8) & 0xFF;
        outDigest[2] = (crc >> 16) & 0xFF;
        outDigest[3] = (crc >> 24) & 0xFF;
        *outDigestLen = 4;
        if (outFileSize) *outFileSize = total;
        return EFM_ERR_OK;
    } else if (algo == 1) {
        EfmSha256 sha;
        if (!sha.begin()) {
            f.close();
            unlockStorage();
            return EFM_ERR_UNSUPPORTED;
        }
        while (f.available()) {
            size_t n = f.read(_ioScratch, _ioScratchSize);
            unlockStorage();
            if (abortCb && abortCb(user)) {
                lockStorage(); f.close(); unlockStorage();
                return EFM_ERR_ABORTED;
            }
            if (n == 0) { lockStorage(); break; }
            sha.update(_ioScratch, n);
            done += n;
            if (progCb && (millis() - lastProg > 150)) {
                progCb(done, total, user);
                lastProg = millis();
            }
            lockStorage();
        }
        f.close();
        unlockStorage();
        if (!sha.finish(outDigest)) return EFM_ERR_IO;
        *outDigestLen = 32;
        if (outFileSize) *outFileSize = total;
        return EFM_ERR_OK;
    }

    f.close();
    unlockStorage();
    return EFM_ERR_INVALID_ARGS;
}

EfmErrCode EfmStorage::readTail(const char* path, uint64_t offset, uint32_t maxBytes,
                                uint8_t* outBuf, size_t* outRead, uint64_t* outFileSize,
                                uint64_t* outActualOffset, bool* outTruncated) {
    EfmDrive d;
    String rel;
    EfmErrCode err = parsePath(path, &d, rel);
    if (err != EFM_ERR_OK) return err;
    if (!isMounted(d)) return EFM_ERR_NOT_MOUNTED;

    EfmStorageGuard guard(this);
    File f = fsOpen(d, rel, "r");
    if (!f) return EFM_ERR_NOT_FOUND;
    if (f.isDirectory()) { f.close(); return EFM_ERR_IS_DIR; }

    uint64_t fsize = (uint64_t)f.size();
    bool truncated = false;
    uint64_t actualOff = offset;
    if (offset > fsize) {
        truncated = true;
        actualOff = 0;
    }

    size_t toRead = 0;
    if (actualOff < fsize && maxBytes > 0) {
        uint64_t rem = fsize - actualOff;
        toRead = (rem > (uint64_t)maxBytes) ? (size_t)maxBytes : (size_t)rem;
        if (actualOff > 0) {
            if (!f.seek((uint32_t)actualOff)) {
                f.close();
                return EFM_ERR_IO;
            }
        }
        toRead = f.read(outBuf, toRead);
    }

    f.close();
    if (outRead) *outRead = toRead;
    if (outFileSize) *outFileSize = fsize;
    if (outActualOffset) *outActualOffset = actualOff;
    if (outTruncated) *outTruncated = truncated;
    return EFM_ERR_OK;
}

EfmErrCode EfmStorage::otaFlash(const char* path, bool rebootAfter,
                                EfmProgressFn progCb, EfmAbortCheckFn abortCb, void* user) {
#if EFM_ENABLE_OTA && defined(EFM_ARCH_ESP32)
    if (!_ioScratch) return EFM_ERR_IO;
    EfmDrive d;
    String rel;
    EfmErrCode err = parsePath(path, &d, rel);
    if (err != EFM_ERR_OK) return err;
    if (!isMounted(d)) return EFM_ERR_NOT_MOUNTED;

    lockStorage();
    File f = fsOpen(d, rel, "r");
    if (!f) { unlockStorage(); return EFM_ERR_NOT_FOUND; }
    if (f.isDirectory()) { f.close(); unlockStorage(); return EFM_ERR_IS_DIR; }

    size_t totalSize = f.size();
    int firstByte = f.peek();
    if (totalSize == 0 || firstByte != 0xE9 || !Update.begin(totalSize)) {
        f.close();
        unlockStorage();
        return EFM_ERR_OTA_FAILED;
    }

    size_t written = 0;
    uint32_t lastProg = millis();
    EfmErrCode res = EFM_ERR_OK;

    while (f.available()) {
        size_t n = f.read(_ioScratch, _ioScratchSize);
        unlockStorage();
        if (abortCb && abortCb(user)) {
            Update.abort();
            res = EFM_ERR_ABORTED;
            lockStorage();
            break;
        }
        if (n == 0) { lockStorage(); break; }
        size_t w = Update.write(_ioScratch, n);
        if (w != n) {
            Update.abort();
            res = EFM_ERR_OTA_FAILED;
            lockStorage();
            break;
        }
        written += w;
        if (progCb && (millis() - lastProg > 200)) {
            progCb(written, totalSize, user);
            lastProg = millis();
        }
        lockStorage();
    }
    f.close();
    unlockStorage();

    if (res != EFM_ERR_OK) return res;
    if (!Update.end(true)) {
        return EFM_ERR_OTA_FAILED;
    }
    if (progCb) progCb(written, totalSize, user);
    (void)rebootAfter;
    return EFM_ERR_OK;
#else
    (void)path; (void)rebootAfter; (void)progCb; (void)abortCb; (void)user;
    return EFM_ERR_UNSUPPORTED;
#endif
}

EfmErrCode EfmStorage::unmountDrive(EfmDrive drive) {
    if (drive == EFM_DRIVE_SD0) {
        abortUpload();
        endDownload();
        EfmStorageGuard guard(this);
        if (_sdMounted) {
            EFM_SD_FS.end();
            _sdMounted = false;
        }
        return EFM_ERR_OK;
    }
    return EFM_ERR_UNSUPPORTED;
}

EfmErrCode EfmStorage::remountDrive(EfmDrive drive) {
    if (drive == EFM_DRIVE_SD0) {
        abortUpload();
        endDownload();
        EfmStorageGuard guard(this);
        if (_sdMounted) {
            EFM_SD_FS.end();
            _sdMounted = false;
        }
        if (mountSdCard()) return EFM_ERR_OK;
        return EFM_ERR_NOT_MOUNTED;
    }
    return EFM_ERR_UNSUPPORTED;
}

// =============================================================================
// Streaming Upload / Download Helpers (with Atomic Staging)
// =============================================================================
EfmErrCode EfmStorage::beginUpload(const char* path, uint64_t offset, bool overwriteIfZero, bool atomic, uint64_t* outAcceptedOffset) {
    abortUpload();

    EfmDrive d;
    String rel;
    EfmErrCode err = parsePath(path, &d, rel);
    if (err != EFM_ERR_OK) return err;
    if (!isMounted(d)) return EFM_ERR_NOT_MOUNTED;

    String writeRel = atomic ? makeTempRelPath(rel) : rel;

    lockStorage();
    ensureParents(d, rel);

    uint64_t accepted = 0;
    if (offset == 0) {
        (void)overwriteIfZero;
        g_uploadFile = fsOpen(d, writeRel, "w");
        if (!g_uploadFile) { unlockStorage(); return EFM_ERR_IO; }
        accepted = 0;
        _uploadCrc = 0;
    } else {
        if (!fsExists(d, writeRel)) {
            g_uploadFile = fsOpen(d, writeRel, "w");
            if (!g_uploadFile) { unlockStorage(); return EFM_ERR_IO; }
            accepted = 0;
            _uploadCrc = 0;
        } else {
            File rf = fsOpen(d, writeRel, "r");
            if (!rf) { unlockStorage(); return EFM_ERR_IO; }
            uint64_t existingSize = (uint64_t)rf.size();
            accepted = (existingSize >= offset) ? offset : existingSize;
            _uploadCrc = 0;
            uint64_t left = accepted;
            while (left > 0 && _ioScratch) {
                size_t toR = (left > _ioScratchSize) ? _ioScratchSize : (size_t)left;
                size_t n = rf.read(_ioScratch, toR);
                if (n == 0) break;
                _uploadCrc = efm_crc32_update(_uploadCrc, _ioScratch, n);
                left -= n;
            }
            rf.close();

            g_uploadFile = fsOpen(d, writeRel, "r+");
            if (!g_uploadFile) {
                g_uploadFile = fsOpen(d, writeRel, "a");
            }
            if (!g_uploadFile) { unlockStorage(); return EFM_ERR_IO; }
            if (!g_uploadFile.seek((uint32_t)accepted)) {
                g_uploadFile.close();
                unlockStorage();
                return EFM_ERR_IO;
            }
        }
    }
    unlockStorage();

    _uploadActive = true;
    _uploadAtomic = atomic;
    _uploadDrive = d;
    _uploadRelPath = rel;
    _uploadTempRelPath = writeRel;
    _uploadWrittenSize = accepted;

#if EFM_ENABLE_DUAL_CORE_PIPELINE
    if (g_asyncWriter.isAvailable()) {
        g_asyncWriter.start(accepted);
    }
#endif

    if (outAcceptedOffset) *outAcceptedOffset = accepted;
    return EFM_ERR_OK;
}

EfmErrCode EfmStorage::writeUploadChunk(uint64_t offset, const uint8_t* data, size_t len) {
    if (!_uploadActive || !g_uploadFile) return EFM_ERR_INVALID_ARGS;
    if (offset != _uploadWrittenSize) {
        return EFM_ERR_INVALID_ARGS;
    }

    if (len > 0) {
        _uploadCrc = efm_crc32_update(_uploadCrc, data, len);
#if EFM_ENABLE_DUAL_CORE_PIPELINE
        if (g_asyncWriter.isActive()) {
            if (!g_asyncWriter.submit(offset, data, len)) {
                return EFM_ERR_IO;
            }
            _uploadWrittenSize += len;
            return EFM_ERR_OK;
        }
#endif
        EfmStorageGuard guard(this);
        if (g_uploadFile.position() != (size_t)offset) {
            if (!g_uploadFile.seek((uint32_t)offset)) return EFM_ERR_IO;
        }
        size_t w = g_uploadFile.write(data, len);
        if (w != len) return EFM_ERR_NO_SPACE;
        _uploadWrittenSize += w;
    }
    return EFM_ERR_OK;
}

EfmErrCode EfmStorage::finishUpload(uint64_t expectedSize, bool checkCrc, uint32_t expectedCrc,
                                    uint64_t* outFinalSize, uint32_t* outActualCrc) {
    if (!_uploadActive) return EFM_ERR_INVALID_ARGS;

    bool writeOk = true;
#if EFM_ENABLE_DUAL_CORE_PIPELINE
    if (g_asyncWriter.isActive()) {
        writeOk = g_asyncWriter.flushAndEnd();
    } else
#endif
    {
        EfmStorageGuard guard(this);
        if (g_uploadFile) {
            g_uploadFile.flush();
            g_uploadFile.close();
        }
    }

    _uploadActive = false;
    bool wasAtomic = _uploadAtomic;
    _uploadAtomic = false;

    if (!writeOk) {
        if (wasAtomic) {
            EfmStorageGuard guard(this);
            fsRemove(_uploadDrive, _uploadTempRelPath);
        }
        return EFM_ERR_IO;
    }

    lockStorage();
    uint64_t finalSize = _uploadWrittenSize;
    File verifyF = fsOpen(_uploadDrive, _uploadTempRelPath, "r");
    if (verifyF) {
        finalSize = (uint64_t)verifyF.size();
        verifyF.close();
    }

    if (outFinalSize) *outFinalSize = finalSize;
    if (outActualCrc) *outActualCrc = _uploadCrc;

    if (finalSize != expectedSize) {
        if (wasAtomic) fsRemove(_uploadDrive, _uploadTempRelPath);
        unlockStorage();
        return EFM_ERR_IO;
    }
    if (checkCrc && _uploadCrc != expectedCrc) {
        if (wasAtomic) fsRemove(_uploadDrive, _uploadTempRelPath);
        unlockStorage();
        return EFM_ERR_BAD_CRC;
    }

    if (wasAtomic) {
        if (fsExists(_uploadDrive, _uploadRelPath)) {
            fsRemove(_uploadDrive, _uploadRelPath);
        }
        if (!fsRename(_uploadDrive, _uploadTempRelPath, _uploadRelPath)) {
            fsRemove(_uploadDrive, _uploadTempRelPath);
            unlockStorage();
            return EFM_ERR_IO;
        }
    }
    unlockStorage();

    notifyChanged(_uploadDrive, _uploadRelPath, wasAtomic ? EFM_EVT_UPLOAD_ATOMIC : EFM_EVT_UPLOAD);
    return EFM_ERR_OK;
}

void EfmStorage::abortUpload() {
    if (!_uploadActive) return;
#if EFM_ENABLE_DUAL_CORE_PIPELINE
    if (g_asyncWriter.isActive()) {
        g_asyncWriter.abort();
    } else
#endif
    {
        EfmStorageGuard guard(this);
        if (g_uploadFile) g_uploadFile.close();
    }
    if (_uploadAtomic && _uploadTempRelPath.length() > 0) {
        EfmStorageGuard guard(this);
        fsRemove(_uploadDrive, _uploadTempRelPath);
    }
    _uploadActive = false;
    _uploadAtomic = false;
}

EfmErrCode EfmStorage::beginDownload(const char* path, uint64_t offset, uint64_t* outTotalSize) {
    endDownload();
    EfmDrive d;
    String rel;
    EfmErrCode err = parsePath(path, &d, rel);
    if (err != EFM_ERR_OK) return err;
    if (!isMounted(d)) return EFM_ERR_NOT_MOUNTED;

    EfmStorageGuard guard(this);
    g_downloadFile = fsOpen(d, rel, "r");
    if (!g_downloadFile) return EFM_ERR_NOT_FOUND;
    if (g_downloadFile.isDirectory()) {
        g_downloadFile.close();
        return EFM_ERR_IS_DIR;
    }

    uint64_t total = (uint64_t)g_downloadFile.size();
    if (offset > total) {
        g_downloadFile.close();
        return EFM_ERR_INVALID_ARGS;
    }
    if (offset > 0 && !g_downloadFile.seek((uint32_t)offset)) {
        g_downloadFile.close();
        return EFM_ERR_IO;
    }

    _downloadActive = true;
    _downloadDrive = d;
    _downloadRelPath = rel;
    _downloadTotalSize = total;
    _downloadPos = offset;

    if (outTotalSize) *outTotalSize = total;
    return EFM_ERR_OK;
}

EfmErrCode EfmStorage::readDownloadChunk(uint64_t offset, uint8_t* dst, size_t maxLen, size_t* outRead) {
    if (!_downloadActive || !g_downloadFile) return EFM_ERR_INVALID_ARGS;
    EfmStorageGuard guard(this);
    if (offset != _downloadPos) {
        if (!g_downloadFile.seek((uint32_t)offset)) return EFM_ERR_IO;
        _downloadPos = offset;
    }
    size_t n = g_downloadFile.read(dst, maxLen);
    _downloadPos += n;
    if (outRead) *outRead = n;
    return EFM_ERR_OK;
}

void EfmStorage::endDownload() {
    if (_downloadActive) {
        EfmStorageGuard guard(this);
        if (g_downloadFile) g_downloadFile.close();
        _downloadActive = false;
    }
}
