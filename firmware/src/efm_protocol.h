#pragma once

#include "efm_config.h"
#include "efm_hal.h"
#include "efm_storage.h"
#include "efm_transport.h"
#include "efm_delta.h"
#include "efm_sd_backends.h"
#include <stdint.h>
#include <stddef.h>

#if defined(EFM_ARCH_ESP32)
  #include <freertos/FreeRTOS.h>
  #include <freertos/semphr.h>
#endif

#define EFM_FRAME_MAGIC_0   0xEF
#define EFM_FRAME_MAGIC_1   0x4D

#define EFM_FLAG_COMPRESSED 0x08
#define EFM_FLAG_HAS_MORE   0x04
#define EFM_FLAG_IS_ACK     0x02
#define EFM_FLAG_IS_NACK    0x01

enum EfmCmdId : uint8_t {
    EFM_CMD_HELLO              = 0x01,
    EFM_CMD_PING               = 0x02,
    EFM_CMD_SET_TIME           = 0x03,
    EFM_CMD_ABORT              = 0x04,

    EFM_CMD_LIST_DRIVES        = 0x10,
    EFM_CMD_DISK_INFO          = 0x11,
    EFM_CMD_LIST_DIR           = 0x12,
    EFM_CMD_MKDIR              = 0x13,
    EFM_CMD_DELETE             = 0x14,
    EFM_CMD_RENAME_MOVE        = 0x15,
    EFM_CMD_COPY               = 0x16,

    EFM_CMD_UPLOAD_START       = 0x20,
    EFM_CMD_UPLOAD_DATA        = 0x21,
    EFM_CMD_UPLOAD_FINISH      = 0x22,
    EFM_CMD_DOWNLOAD_START     = 0x23,
    EFM_CMD_DOWNLOAD_DATA      = 0x24,
    EFM_CMD_DELTA_HASHES       = 0x25,
    EFM_CMD_DELTA_PATCH_START  = 0x26,
    EFM_CMD_DELTA_PATCH_OP     = 0x27,
    EFM_CMD_DELTA_PATCH_FINISH = 0x28,

    EFM_CMD_SEARCH             = 0x30,
    EFM_CMD_HASH               = 0x31,
    EFM_CMD_READ_TAIL          = 0x32,

    EFM_CMD_OTA_FLASH          = 0x40,
    EFM_CMD_DIAG_INFO          = 0x41,
    EFM_CMD_UNMOUNT            = 0x43,
    EFM_CMD_REMOUNT            = 0x44,

    EFM_CMD_LOG_TEXT           = 0x50,
    EFM_CMD_CONSOLE_IN         = 0x51,

    EFM_CMD_PROGRESS           = 0x7E
};

enum EfmLogLevel : uint8_t {
    EFM_LOG_RAW    = 0,
    EFM_LOG_DEBUG  = 1,
    EFM_LOG_INFO   = 2,
    EFM_LOG_WARN   = 3,
    EFM_LOG_ERROR  = 4,
    EFM_LOG_SYSTEM = 5
};

enum EfmLogChannel : uint8_t {
    EFM_CHAN_APP     = 0,
    EFM_CHAN_ESP_IDF = 1,
    EFM_CHAN_EFM     = 2
};

typedef void (*EfmConsoleInputFn)(const char* line, void* user);

struct EfmUploadSlot {
    bool occupied;
    uint16_t seq;
    uint64_t offset;
    size_t len;
    uint8_t* buf;
};

struct EfmDownloadSlot {
    bool active;
    bool acked;
    bool needsResend;
    uint16_t seq;
    uint64_t offset;
    size_t len;
    uint32_t lastSentMs;
    uint8_t retries;
    uint8_t* buf;
};

class EfmProtocol {
public:
    EfmProtocol(EfmStorage& storage, EfmTransportManager& transports);
    void begin();
    void poll();

    void setConsoleInputCallback(EfmConsoleInputFn cb, void* user = nullptr);

    bool sendFrame(EfmTransport* t, uint8_t flags, uint8_t cmdId, uint16_t seqId,
                   const uint8_t* payload, size_t len, bool allowCompress);
    bool sendLogFrame(uint8_t level, uint8_t channel, const uint8_t* text, size_t len);
    bool sendNack(EfmTransport* t, uint8_t cmdId, uint16_t seqId, EfmErrCode code, const char* msg);
    bool sendProgress(uint64_t done, uint64_t total);
    bool checkAbortFromWire();
    void setCmdTransport(EfmTransport* t) { _cmdTransport = t; }
    void dispatchFrame(EfmTransport* t, uint8_t flags, uint8_t cmd, uint16_t seq,
                       const uint8_t* payload, size_t len);

private:
    enum RxState : uint8_t {
        RX_MAGIC_0 = 0,
        RX_MAGIC_1,
        RX_HEADER,
        RX_PAYLOAD,
        RX_CRC
    };

    EfmStorage& _storage;
    EfmTransportManager& _transports;
    EfmTransport* _cmdTransport;
    bool _initialized;

    uint8_t* _rxBuf;
    uint8_t* _decompBuf;
    uint8_t* _txBuf;
    uint8_t* _compBuf;
    size_t _bufCap;

#if defined(EFM_ARCH_ESP32)
    SemaphoreHandle_t _txMutex;
#endif
    uint16_t _logSeq;

    EfmDeltaPatcher _deltaPatcher;

    EfmConsoleInputFn _consoleCb;
    void* _consoleUser;

    // Parser state
    RxState _rxState;
    uint8_t _wireBuf[256];
    size_t _wirePos;
    size_t _wireLen;
    uint8_t _hdrBuf[6];
    uint8_t _hdrPos;
    uint8_t _crcBuf[4];
    uint8_t _crcPos;
    uint8_t _rxFlags;
    uint8_t _rxCmd;
    uint16_t _rxSeq;
    uint16_t _rxLen;
    size_t _rxPayloadPos;
    uint32_t _lastRxByteMs;

    // Negotiated session params
    uint16_t _negotiatedMaxPayload;
    uint8_t _negotiatedWindow;
    uint16_t _activeOpSeq;
    bool _abortRequested;

    // Sliding-window Upload state
    bool _uploadSessActive;
    uint64_t _uploadExpectedOffset;
    uint16_t _uploadChunkSize;
    uint8_t _uploadWindow;
    EfmUploadSlot _uploadSlots[EFM_MAX_WINDOW_CAP];

    // Sliding-window Download state
    bool _dlSessActive;
    uint64_t _dlTotalSize;
    uint64_t _dlBaseOffset;
    uint64_t _dlNextSendOffset;
    uint16_t _dlChunkSize;
    uint8_t _dlWindow;
    uint16_t _dlNextSeq;
    bool _dlAllowCompress;
    EfmDownloadSlot _dlSlots[EFM_MAX_WINDOW_CAP];

    void txLock();
    void txUnlock();
    void resetRx();
    bool sendRawFrameLocked(EfmTransport* t, uint8_t flags, uint8_t cmdId, uint16_t seqId,
                            const uint8_t* payload, size_t len);
    bool pollRxFrame(EfmTransport* t, uint8_t& outFlags, uint8_t& outCmd, uint16_t& outSeq,
                     const uint8_t*& outPayload, size_t& outLen);
    void stepDownload();
    void clearUploadSlots();
    void clearDownloadSlots();

    // Command handlers
    void handleHello(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len);
    void handlePing(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len);
    void handleSetTime(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len);
    void handleAbort(EfmTransport* t, uint16_t seq);
    void handleListDrives(EfmTransport* t, uint16_t seq);
    void handleDiskInfo(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len);
    void handleListDir(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len);
    void handleMkdir(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len);
    void handleDelete(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len);
    void handleRenameMove(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len);
    void handleCopy(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len);
    void handleUploadStart(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len);
    void handleUploadData(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len);
    void handleUploadFinish(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len);
    void handleDownloadStart(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len);
    void handleDownloadFlow(uint8_t flags, uint16_t seq, const uint8_t* p, size_t len);
    void handleDeltaHashes(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len);
    void handleDeltaPatchStart(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len);
    void handleDeltaPatchOp(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len);
    void handleDeltaPatchFinish(EfmTransport* t, uint16_t seq);
    void handleSearch(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len);
    void handleHash(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len);
    void handleReadTail(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len);
    void handleOtaFlash(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len);
    void handleDiagInfo(EfmTransport* t, uint16_t seq);
    void handleUnmount(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len);
    void handleRemount(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len);
    void handleConsoleIn(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len);
};
