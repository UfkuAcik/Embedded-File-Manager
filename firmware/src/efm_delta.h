#pragma once

#include "efm_config.h"
#include "efm_hal.h"
#include "efm_storage.h"
#include <stdint.h>
#include <stddef.h>

struct EfmDeltaBlockHash {
    uint32_t blockLen;
    uint32_t crc32;
    uint8_t shaPrefix[8];
};

typedef bool (*EfmDeltaHashBatchFn)(uint64_t totalFileSize, uint32_t blockSize,
                                    uint32_t startIdx, const EfmDeltaBlockHash* items,
                                    size_t count, bool hasMore, void* user);

EfmErrCode efm_delta_stream_hashes(EfmStorage& storage, const char* path, uint32_t blockSize,
                                   size_t maxPerBatch, EfmDeltaHashBatchFn cb, void* user);

class EfmDeltaPatcher {
public:
    EfmDeltaPatcher();
    bool isActive() const { return _active; }

    EfmErrCode begin(EfmStorage& storage, const char* path, uint64_t expectedNewSize, uint32_t expectedWholeCrc);
    EfmErrCode applyCopyOld(EfmStorage& storage, uint64_t oldOffset, uint32_t length);
    EfmErrCode applyLiteral(EfmStorage& storage, const uint8_t* data, uint32_t length);
    EfmErrCode finish(EfmStorage& storage, uint64_t* outFinalSize, uint32_t* outActualCrc);
    void abort(EfmStorage& storage);

    uint64_t stagedBytes() const { return _writtenBytes; }

private:
    bool _active;
    EfmDrive _drive;
    String _relPath;
    String _tmpRelPath;
    uint64_t _expectedSize;
    uint32_t _expectedCrc;
    uint64_t _writtenBytes;
    uint32_t _runningCrc;
};
