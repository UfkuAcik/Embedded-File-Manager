#pragma once

#include "efm_config.h"
#include "efm_hal.h"
#include <stdint.h>
#include <stddef.h>
#include <Arduino.h>

#if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040)
  #include <FS.h>
#else
  #include <SD.h>
#endif

#if defined(EFM_ARCH_ESP32)
  #include <freertos/FreeRTOS.h>
  #include <freertos/semphr.h>
#endif

// Protocol Error Codes (must match docs/PROTOCOL.md)
enum EfmErrCode : uint8_t {
    EFM_ERR_OK             = 0x00,
    EFM_ERR_UNKNOWN_CMD    = 0x01,
    EFM_ERR_INVALID_ARGS   = 0x02,
    EFM_ERR_BAD_CRC        = 0x03,
    EFM_ERR_NOT_FOUND      = 0x04,
    EFM_ERR_ALREADY_EXISTS = 0x05,
    EFM_ERR_NOT_DIR        = 0x06,
    EFM_ERR_IS_DIR         = 0x07,
    EFM_ERR_NO_SPACE       = 0x08,
    EFM_ERR_IO             = 0x09,
    EFM_ERR_NOT_MOUNTED    = 0x0A,
    EFM_ERR_UNSUPPORTED    = 0x0B,
    EFM_ERR_ABORTED        = 0x0C,
    EFM_ERR_BUSY           = 0x0D,
    EFM_ERR_OTA_FAILED     = 0x0E,
    EFM_ERR_PERMISSION     = 0x0F
};

enum EfmDrive : uint8_t {
    EFM_DRIVE_SD0   = 0,
    EFM_DRIVE_FLASH = 1
};

enum EfmFileEvent : uint8_t {
    EFM_EVT_UPLOAD        = 1,
    EFM_EVT_UPLOAD_ATOMIC = 2,
    EFM_EVT_DELETE        = 3,
    EFM_EVT_RENAME        = 4,
    EFM_EVT_COPY          = 5,
    EFM_EVT_MKDIR         = 6
};

struct EfmDirEntry {
    String name;
    bool isDir;
    uint64_t size;
    int64_t mtime;
};

struct EfmDriveInfo {
    const char* name;
    const char* fsType;
    bool mounted;
    uint64_t totalBytes;
    uint64_t usedBytes;
};

struct EfmStorageConfig {
    int16_t sdCs = EFM_SD_CS;
#if EFM_SD_HAS_CUSTOM_PINS
    int16_t sdMosi = EFM_SD_MOSI;
    int16_t sdMiso = EFM_SD_MISO;
    int16_t sdSck = EFM_SD_SCK;
#else
    int16_t sdMosi = -1;
    int16_t sdMiso = -1;
    int16_t sdSck = -1;
#endif
    uint32_t sdSpiFreq = EFM_SD_SPI_FREQ;
    bool autoMountSd = true;
    bool autoMountFlash = true;
};

typedef bool (*EfmAbortCheckFn)(void* user);
typedef void (*EfmProgressFn)(uint64_t done, uint64_t total, void* user);
typedef bool (*EfmDirEntryFn)(const EfmDirEntry& entry, void* user);
typedef bool (*EfmSearchMatchFn)(const String& fullPath, bool isDir, uint64_t size, int64_t mtime, void* user);
typedef void (*EfmLockFn)(void* user);
typedef void (*EfmFileChangedFn)(const char* fullPath, EfmFileEvent event, void* user);

class EfmStorage {
public:
    EfmStorage();

    void begin(const EfmStorageConfig& cfg = EfmStorageConfig());

#if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040)
    void attachExternalSd(fs::FS* sdFs);
    void attachExternalFlash(fs::FS* flashFs);
#endif

    void setStorageLockCallbacks(EfmLockFn lockFn, EfmLockFn unlockFn, void* user = nullptr);
#if defined(EFM_ARCH_ESP32)
    void setStorageMutex(SemaphoreHandle_t mutex);
#endif
    void setFileChangedCallback(EfmFileChangedFn cb, void* user = nullptr);

    void lockStorage();
    void unlockStorage();

    bool isSdMounted() const { return _sdMounted; }
    bool isFlashMounted() const { return _flashMounted; }
    bool isLittleFs() const { return _flashIsLittleFs; }
    bool isSpiffs() const { return _flashIsSpiffs; }
    uint32_t sdSpiHz() const { return _sdSpiHz; }
    const char* sdCardTypeStr() const;
    const char* sdFsTypeStr() const;
    const char* flashFsTypeStr() const;

    EfmErrCode parsePath(const char* raw, EfmDrive* outDrive, String& outRelPath) const;
    static String formatFullPath(EfmDrive drive, const String& relPath);
    static String makeTempRelPath(const String& relPath);

    bool getDriveInfo(EfmDrive drive, EfmDriveInfo& outInfo);
    EfmErrCode listDir(const char* path, EfmDirEntryFn cb, void* user);
    EfmErrCode mkdirPath(const char* path, bool recursive);
    EfmErrCode deletePath(const char* path, bool recursive, uint32_t* outDeleted,
                          EfmProgressFn progCb, EfmAbortCheckFn abortCb, void* user);
    EfmErrCode renameMove(const char* srcPath, const char* dstPath,
                          EfmProgressFn progCb, EfmAbortCheckFn abortCb, void* user);
    EfmErrCode copyPath(const char* srcPath, const char* dstPath, uint64_t* outBytes, uint32_t* outItems,
                        EfmProgressFn progCb, EfmAbortCheckFn abortCb, void* user);

    EfmErrCode search(const char* rootPath, const char* nameSubstr, const char* extFilter,
                      uint64_t minSize, uint64_t maxSize, uint32_t maxResults,
                      uint32_t* outMatched, bool* outTruncated,
                      EfmSearchMatchFn cb, void* cbUser, EfmAbortCheckFn abortCb, void* abortUser);

    EfmErrCode computeHash(const char* path, uint8_t algo, uint8_t outDigest[32], uint8_t* outDigestLen,
                           uint64_t* outFileSize, EfmProgressFn progCb, EfmAbortCheckFn abortCb, void* user);

    EfmErrCode readTail(const char* path, uint64_t offset, uint32_t maxBytes,
                        uint8_t* outBuf, size_t* outRead, uint64_t* outFileSize,
                        uint64_t* outActualOffset, bool* outTruncated);

    EfmErrCode otaFlash(const char* path, bool rebootAfter,
                        EfmProgressFn progCb, EfmAbortCheckFn abortCb, void* user);

    // Helpers for delta module under EfmStorage ownership
    bool isDriveMounted(EfmDrive d) const { return isMounted(d); }
    File rawOpen(EfmDrive d, const String& rel, const char* mode) const { return fsOpen(d, rel, mode); }
    bool rawExists(EfmDrive d, const String& rel) const { return fsExists(d, rel); }
    bool rawRemove(EfmDrive d, const String& rel) const { return fsRemove(d, rel); }
    bool rawRename(EfmDrive d, const String& src, const String& dst) const { return fsRename(d, src, dst); }
    bool rawEnsureParents(EfmDrive d, const String& rel) { return ensureParents(d, rel); }
    void notifyPathChanged(EfmDrive d, const String& rel, EfmFileEvent evt) { notifyChanged(d, rel, evt); }

    EfmErrCode unmountDrive(EfmDrive drive);
    EfmErrCode remountDrive(EfmDrive drive);

    // Streaming Upload / Download Session Helpers
    EfmErrCode beginUpload(const char* path, uint64_t offset, bool overwriteIfZero, bool atomic, uint64_t* outAcceptedOffset);
    EfmErrCode writeUploadChunk(uint64_t offset, const uint8_t* data, size_t len);
    EfmErrCode finishUpload(uint64_t expectedSize, bool checkCrc, uint32_t expectedCrc,
                            uint64_t* outFinalSize, uint32_t* outActualCrc);
    void abortUpload();

    EfmErrCode beginDownload(const char* path, uint64_t offset, uint64_t* outTotalSize);
    EfmErrCode readDownloadChunk(uint64_t offset, uint8_t* dst, size_t maxLen, size_t* outRead);
    void endDownload();

private:
    EfmStorageConfig _cfg;
    bool _sdMounted;
    bool _flashMounted;
    bool _flashIsLittleFs;
    bool _flashIsSpiffs;
    uint32_t _sdSpiHz;
    uint8_t* _ioScratch;
    size_t _ioScratchSize;

#if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040)
    fs::FS* _extSdFs;
    fs::FS* _extFlashFs;
#endif
    EfmLockFn _lockFn;
    EfmLockFn _unlockFn;
    void* _lockUser;
#if defined(EFM_ARCH_ESP32)
    SemaphoreHandle_t _espMutex;
#endif
    EfmFileChangedFn _fileChangedCb;
    void* _fileChangedUser;

    // Active upload/download state
    bool _uploadActive;
    bool _uploadAtomic;
    EfmDrive _uploadDrive;
    String _uploadRelPath;
    String _uploadTempRelPath;
    uint64_t _uploadWrittenSize;
    uint32_t _uploadCrc;

    bool _downloadActive;
    EfmDrive _downloadDrive;
    String _downloadRelPath;
    uint64_t _downloadTotalSize;
    uint64_t _downloadPos;

    bool mountSdCard();
    bool mountFlashFs();
    bool isMounted(EfmDrive d) const;
    bool fsExists(EfmDrive d, const String& rel) const;
    File fsOpen(EfmDrive d, const String& rel, const char* mode) const;
    bool fsMkdir(EfmDrive d, const String& rel) const;
    bool fsRmdir(EfmDrive d, const String& rel) const;
    bool fsRemove(EfmDrive d, const String& rel) const;
    bool fsRename(EfmDrive d, const String& src, const String& dst) const;

    bool isDirPath(EfmDrive d, const String& relPath);
    bool pathExists(EfmDrive d, const String& relPath);
    bool mkdirSingle(EfmDrive d, const String& relPath);
    bool ensureParents(EfmDrive d, const String& relPath);
    void notifyChanged(EfmDrive d, const String& relPath, EfmFileEvent evt);

    EfmErrCode deletePathUnlocked(EfmDrive d, const String& rel, bool recursive, uint32_t* outDeleted,
                                  EfmProgressFn progCb, EfmAbortCheckFn abortCb, void* user);
    EfmErrCode copyPathUnlocked(EfmDrive srcD, const String& srcRel, EfmDrive dstD, const String& dstRel,
                                uint64_t* outBytes, uint32_t* outItems,
                                EfmProgressFn progCb, EfmAbortCheckFn abortCb, void* user);
    EfmErrCode copySingleFileUnlocked(EfmDrive srcD, const String& srcRel, EfmDrive dstD, const String& dstRel,
                                      uint64_t* totalCopied, uint64_t grandTotal,
                                      EfmProgressFn progCb, EfmAbortCheckFn abortCb, void* user);
    EfmErrCode computeTreeSizeUnlocked(EfmDrive d, const String& relPath, uint64_t* outBytes,
                                       EfmAbortCheckFn abortCb, void* user);
};
