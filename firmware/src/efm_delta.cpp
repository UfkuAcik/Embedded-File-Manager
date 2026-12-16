#include "efm_delta.h"

#if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040)
static File g_deltaOldFile;
static File g_deltaTmpFile;
#endif

EfmDeltaPatcher::EfmDeltaPatcher()
    : _active(false),
      _drive(EFM_DRIVE_SD0),
      _expectedSize(0),
      _expectedCrc(0),
      _writtenBytes(0),
      _runningCrc(0) {}

// Helper: declare friend/access cleanly via EfmStorage methods we add to efm_storage.h
EfmErrCode efm_delta_stream_hashes(EfmStorage& storage, const char* path, uint32_t blockSize,
                                   size_t maxPerBatch, EfmDeltaHashBatchFn cb, void* user) {
#if EFM_ENABLE_DELTA_SYNC && (defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040))
    if (!path || blockSize == 0 || maxPerBatch == 0 || !cb) return EFM_ERR_INVALID_ARGS;
    if (blockSize > 32768) blockSize = 32768;

    EfmDrive drv;
    String rel;
    EfmErrCode err = storage.parsePath(path, &drv, rel);
    if (err != EFM_ERR_OK) return err;
    if (!storage.isDriveMounted(drv)) return EFM_ERR_NOT_MOUNTED;

    storage.lockStorage();
    File f = storage.rawOpen(drv, rel, "r");
    if (!f || f.isDirectory()) {
        if (f) f.close();
        storage.unlockStorage();
        return f ? EFM_ERR_IS_DIR : EFM_ERR_NOT_FOUND;
    }
    uint64_t fileSize = (uint64_t)f.size();
    storage.unlockStorage();

    if (fileSize == 0) {
        storage.lockStorage();
        f.close();
        storage.unlockStorage();
        cb(0, blockSize, 0, nullptr, 0, false, user);
        return EFM_ERR_OK;
    }

    uint8_t* blkBuf = (uint8_t*)efm_hal_alloc_prefer_psram(blockSize);
    EfmDeltaBlockHash* batch = (EfmDeltaBlockHash*)efm_hal_alloc_prefer_psram(maxPerBatch * sizeof(EfmDeltaBlockHash));
    if (!blkBuf || !batch) {
        efm_hal_free(blkBuf);
        efm_hal_free(batch);
        storage.lockStorage();
        f.close();
        storage.unlockStorage();
        return EFM_ERR_NO_SPACE;
    }

    uint64_t remaining = fileSize;
    uint32_t blockIdx = 0;
    uint32_t batchStart = 0;
    size_t batchCount = 0;
    bool ok = true;

    while (remaining > 0) {
        size_t want = (remaining > blockSize) ? (size_t)blockSize : (size_t)remaining;
        storage.lockStorage();
        size_t got = f.read(blkBuf, want);
        storage.unlockStorage();
        if (got == 0) break;

        EfmDeltaBlockHash item;
        item.blockLen = (uint32_t)got;
        item.crc32 = efm_crc32_update(0, blkBuf, got);
        memset(item.shaPrefix, 0, sizeof(item.shaPrefix));
        if (EfmSha256::isSupported()) {
            EfmSha256 sha;
            uint8_t dig[32];
            if (sha.begin()) {
                sha.update(blkBuf, got);
                if (sha.finish(dig)) {
                    memcpy(item.shaPrefix, dig, 8);
                }
            }
        }
        batch[batchCount++] = item;
        remaining -= got;
        ++blockIdx;

        if (batchCount >= maxPerBatch || remaining == 0) {
            bool hasMore = (remaining > 0);
            if (!cb(fileSize, blockSize, batchStart, batch, batchCount, hasMore, user)) {
                ok = false;
                break;
            }
            batchStart = blockIdx;
            batchCount = 0;
        }
    }

    if (ok && remaining > 0 && batchCount > 0) {
        cb(fileSize, blockSize, batchStart, batch, batchCount, false, user);
    }

    storage.lockStorage();
    f.close();
    storage.unlockStorage();
    efm_hal_free(blkBuf);
    efm_hal_free(batch);
    return ok ? EFM_ERR_OK : EFM_ERR_ABORTED;
#else
    (void)storage; (void)path; (void)blockSize; (void)maxPerBatch; (void)cb; (void)user;
    return EFM_ERR_UNSUPPORTED;
#endif
}

EfmErrCode EfmDeltaPatcher::begin(EfmStorage& storage, const char* path, uint64_t expectedNewSize, uint32_t expectedWholeCrc) {
#if EFM_ENABLE_DELTA_SYNC && (defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040))
    abort(storage);
    EfmDrive drv;
    String rel;
    EfmErrCode err = storage.parsePath(path, &drv, rel);
    if (err != EFM_ERR_OK) return err;
    if (!storage.isDriveMounted(drv)) return EFM_ERR_NOT_MOUNTED;

    String tmpRel = EfmStorage::makeTempRelPath(rel);
    storage.lockStorage();
    storage.rawEnsureParents(drv, rel);
    g_deltaOldFile = storage.rawOpen(drv, rel, "r");
    g_deltaTmpFile = storage.rawOpen(drv, tmpRel, "w");
    bool ok = (bool)g_deltaTmpFile;
    if (!ok) {
        if (g_deltaOldFile) g_deltaOldFile.close();
        storage.unlockStorage();
        return EFM_ERR_IO;
    }
    storage.unlockStorage();

    _active = true;
    _drive = drv;
    _relPath = rel;
    _tmpRelPath = tmpRel;
    _expectedSize = expectedNewSize;
    _expectedCrc = expectedWholeCrc;
    _writtenBytes = 0;
    _runningCrc = 0;
    return EFM_ERR_OK;
#else
    (void)storage; (void)path; (void)expectedNewSize; (void)expectedWholeCrc;
    return EFM_ERR_UNSUPPORTED;
#endif
}

EfmErrCode EfmDeltaPatcher::applyCopyOld(EfmStorage& storage, uint64_t oldOffset, uint32_t length) {
#if EFM_ENABLE_DELTA_SYNC && (defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040))
    if (!_active || !g_deltaTmpFile || !g_deltaOldFile) return EFM_ERR_INVALID_ARGS;
    if (length == 0) return EFM_ERR_OK;

    uint8_t buf[2048];
    storage.lockStorage();
    if (!g_deltaOldFile.seek((uint32_t)oldOffset)) {
        storage.unlockStorage();
        return EFM_ERR_IO;
    }
    uint32_t left = length;
    while (left > 0) {
        size_t chunk = (left > sizeof(buf)) ? sizeof(buf) : (size_t)left;
        size_t got = g_deltaOldFile.read(buf, chunk);
        if (got == 0) {
            storage.unlockStorage();
            return EFM_ERR_IO;
        }
        size_t w = g_deltaTmpFile.write(buf, got);
        if (w != got) {
            storage.unlockStorage();
            return EFM_ERR_NO_SPACE;
        }
        _runningCrc = efm_crc32_update(_runningCrc, buf, got);
        _writtenBytes += got;
        left -= (uint32_t)got;
    }
    storage.unlockStorage();
    return EFM_ERR_OK;
#else
    (void)storage; (void)oldOffset; (void)length;
    return EFM_ERR_UNSUPPORTED;
#endif
}

EfmErrCode EfmDeltaPatcher::applyLiteral(EfmStorage& storage, const uint8_t* data, uint32_t length) {
#if EFM_ENABLE_DELTA_SYNC && (defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040))
    if (!_active || !g_deltaTmpFile) return EFM_ERR_INVALID_ARGS;
    if (length == 0) return EFM_ERR_OK;
    if (!data) return EFM_ERR_INVALID_ARGS;

    storage.lockStorage();
    size_t w = g_deltaTmpFile.write(data, length);
    storage.unlockStorage();
    if (w != length) return EFM_ERR_NO_SPACE;

    _runningCrc = efm_crc32_update(_runningCrc, data, length);
    _writtenBytes += length;
    return EFM_ERR_OK;
#else
    (void)storage; (void)data; (void)length;
    return EFM_ERR_UNSUPPORTED;
#endif
}

EfmErrCode EfmDeltaPatcher::finish(EfmStorage& storage, uint64_t* outFinalSize, uint32_t* outActualCrc) {
#if EFM_ENABLE_DELTA_SYNC && (defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040))
    if (!_active) return EFM_ERR_INVALID_ARGS;

    storage.lockStorage();
    if (g_deltaOldFile) g_deltaOldFile.close();
    if (g_deltaTmpFile) {
        g_deltaTmpFile.flush();
        g_deltaTmpFile.close();
    }
    storage.unlockStorage();

    _active = false;
    if (outFinalSize) *outFinalSize = _writtenBytes;
    if (outActualCrc) *outActualCrc = _runningCrc;

    if (_writtenBytes != _expectedSize || _runningCrc != _expectedCrc) {
        storage.lockStorage();
        storage.rawRemove(_drive, _tmpRelPath);
        storage.unlockStorage();
        return (_writtenBytes != _expectedSize) ? EFM_ERR_IO : EFM_ERR_BAD_CRC;
    }

    storage.lockStorage();
    if (storage.rawExists(_drive, _relPath)) {
        storage.rawRemove(_drive, _relPath);
    }
    bool ok = storage.rawRename(_drive, _tmpRelPath, _relPath);
    if (!ok) {
        storage.rawRemove(_drive, _tmpRelPath);
        storage.unlockStorage();
        return EFM_ERR_IO;
    }
    storage.unlockStorage();

    storage.notifyPathChanged(_drive, _relPath, EFM_EVT_UPLOAD_ATOMIC);
    return EFM_ERR_OK;
#else
    (void)storage; (void)outFinalSize; (void)outActualCrc;
    return EFM_ERR_UNSUPPORTED;
#endif
}

void EfmDeltaPatcher::abort(EfmStorage& storage) {
#if EFM_ENABLE_DELTA_SYNC && (defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040))
    if (!_active) return;
    storage.lockStorage();
    if (g_deltaOldFile) g_deltaOldFile.close();
    if (g_deltaTmpFile) g_deltaTmpFile.close();
    if (_tmpRelPath.length() > 0) {
        storage.rawRemove(_drive, _tmpRelPath);
    }
    storage.unlockStorage();
#else
    (void)storage;
#endif
    _active = false;
}
