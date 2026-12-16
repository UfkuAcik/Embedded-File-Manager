#include "efm_protocol.h"
#include <string.h>

// =============================================================================
// Little-Endian Binary Encoding / Decoding Helpers
// =============================================================================
struct BinReader {
    const uint8_t* data;
    size_t len;
    size_t pos;

    BinReader(const uint8_t* d, size_t l) : data(d), len(l), pos(0) {}

    bool readU8(uint8_t& out) {
        if (pos + 1 > len) return false;
        out = data[pos++];
        return true;
    }

    bool readU16(uint16_t& out) {
        if (pos + 2 > len) return false;
        out = (uint16_t)data[pos] | ((uint16_t)data[pos + 1] << 8);
        pos += 2;
        return true;
    }

    bool readU32(uint32_t& out) {
        if (pos + 4 > len) return false;
        out = (uint32_t)data[pos]
            | ((uint32_t)data[pos + 1] << 8)
            | ((uint32_t)data[pos + 2] << 16)
            | ((uint32_t)data[pos + 3] << 24);
        pos += 4;
        return true;
    }

    bool readU64(uint64_t& out) {
        if (pos + 8 > len) return false;
        out = 0;
        for (int i = 7; i >= 0; --i) {
            out = (out << 8) | data[pos + i];
        }
        pos += 8;
        return true;
    }

    bool readI64(int64_t& out) {
        uint64_t u = 0;
        if (!readU64(u)) return false;
        out = (int64_t)u;
        return true;
    }

    bool readStr16(String& out) {
        uint16_t n = 0;
        if (!readU16(n)) return false;
        if (pos + n > len) return false;
        out = "";
        out.reserve(n);
        for (uint16_t i = 0; i < n; ++i) {
            out += (char)data[pos + i];
        }
        pos += n;
        return true;
    }
};

struct BinWriter {
    uint8_t* buf;
    size_t cap;
    size_t pos;

    BinWriter(uint8_t* b, size_t c) : buf(b), cap(c), pos(0) {}

    bool writeU8(uint8_t v) {
        if (pos + 1 > cap) return false;
        buf[pos++] = v;
        return true;
    }

    bool writeU16(uint16_t v) {
        if (pos + 2 > cap) return false;
        buf[pos++] = (uint8_t)(v & 0xFF);
        buf[pos++] = (uint8_t)((v >> 8) & 0xFF);
        return true;
    }

    bool writeU32(uint32_t v) {
        if (pos + 4 > cap) return false;
        buf[pos++] = (uint8_t)(v & 0xFF);
        buf[pos++] = (uint8_t)((v >> 8) & 0xFF);
        buf[pos++] = (uint8_t)((v >> 16) & 0xFF);
        buf[pos++] = (uint8_t)((v >> 24) & 0xFF);
        return true;
    }

    bool writeU64(uint64_t v) {
        if (pos + 8 > cap) return false;
        for (int i = 0; i < 8; ++i) {
            buf[pos++] = (uint8_t)((v >> (i * 8)) & 0xFF);
        }
        return true;
    }

    bool writeI64(int64_t v) {
        return writeU64((uint64_t)v);
    }

    bool writeStr16(const char* s) {
        if (!s) s = "";
        size_t n = strlen(s);
#if SIZE_MAX > 0xFFFFU
        if (n > 65535U) return false;
#endif
        if (pos + 2 > cap || n > cap - pos - 2) return false;
        writeU16((uint16_t)n);
        if (n > 0) memcpy(buf + pos, s, n);
        pos += n;
        return true;
    }

    bool writeBytes(const uint8_t* src, size_t n) {
        if (pos + n > cap) return false;
        if (n > 0 && src) memcpy(buf + pos, src, n);
        pos += n;
        return true;
    }
};

static const char* errCodeToMsg(EfmErrCode c) {
    switch (c) {
        case EFM_ERR_OK:             return "OK";
        case EFM_ERR_UNKNOWN_CMD:    return "Unknown command";
        case EFM_ERR_INVALID_ARGS:   return "Invalid arguments";
        case EFM_ERR_BAD_CRC:        return "CRC mismatch";
        case EFM_ERR_NOT_FOUND:      return "Path not found";
        case EFM_ERR_ALREADY_EXISTS: return "Already exists";
        case EFM_ERR_NOT_DIR:        return "Not a directory";
        case EFM_ERR_IS_DIR:         return "Is a directory";
        case EFM_ERR_NO_SPACE:       return "Insufficient space";
        case EFM_ERR_IO:             return "Storage I/O error";
        case EFM_ERR_NOT_MOUNTED:    return "Drive not mounted";
        case EFM_ERR_UNSUPPORTED:    return "Unsupported on this target";
        case EFM_ERR_ABORTED:        return "Aborted";
        case EFM_ERR_BUSY:           return "Busy";
        case EFM_ERR_OTA_FAILED:     return "OTA update failed";
        case EFM_ERR_PERMISSION:     return "Permission denied";
        default:                       return "Error";
    }
}

static bool abortCheckBridge(void* user) {
    return ((EfmProtocol*)user)->checkAbortFromWire();
}

static void progressBridge(uint64_t done, uint64_t total, void* user) {
    ((EfmProtocol*)user)->sendProgress(done, total);
}

// =============================================================================
// EfmProtocol Implementation
// =============================================================================
EfmProtocol::EfmProtocol(EfmStorage& storage, EfmTransportManager& transports)
    : _storage(storage),
      _transports(transports),
      _cmdTransport(nullptr),
      _initialized(false),
      _rxBuf(nullptr),
      _decompBuf(nullptr),
      _txBuf(nullptr),
      _compBuf(nullptr),
      _bufCap(EFM_MAX_PAYLOAD_HARD_CAP),
#if defined(EFM_ARCH_ESP32)
      _txMutex(nullptr),
#endif
      _logSeq(1),
      _consoleCb(nullptr),
      _consoleUser(nullptr),
      _rxState(RX_MAGIC_0),
      _wirePos(0),
      _wireLen(0),
      _hdrPos(0),
      _crcPos(0),
      _rxFlags(0),
      _rxCmd(0),
      _rxSeq(0),
      _rxLen(0),
      _rxPayloadPos(0),
      _lastRxByteMs(0),
      _negotiatedMaxPayload(512),
      _negotiatedWindow(1),
      _activeOpSeq(0),
      _abortRequested(false),
      _uploadSessActive(false),
      _uploadExpectedOffset(0),
      _uploadChunkSize(512),
      _uploadWindow(1),
      _dlSessActive(false),
      _dlTotalSize(0),
      _dlBaseOffset(0),
      _dlNextSendOffset(0),
      _dlChunkSize(512),
      _dlWindow(1),
      _dlNextSeq(0),
      _dlAllowCompress(false) {
    memset(_uploadSlots, 0, sizeof(_uploadSlots));
    memset(_dlSlots, 0, sizeof(_dlSlots));
}

void EfmProtocol::begin() {
    if (!_rxBuf) _rxBuf = (uint8_t*)efm_hal_alloc_prefer_psram(_bufCap + 32);
    if (!_txBuf) _txBuf = (uint8_t*)efm_hal_alloc_prefer_psram(_bufCap);
#if EFM_ENABLE_COMPRESSION
    if (efm_hal_compression_supported()) {
        if (!_decompBuf) _decompBuf = (uint8_t*)efm_hal_alloc_prefer_psram(_bufCap);
        if (!_compBuf) _compBuf = (uint8_t*)efm_hal_alloc_prefer_psram(_bufCap);
    }
#endif
    if (efm_hal_has_psram() || efm_hal_heap_total() >= 300000UL) {
        for (size_t i = 0; i < EFM_MAX_WINDOW_CAP; ++i) {
            if (!_uploadSlots[i].buf) _uploadSlots[i].buf = (uint8_t*)efm_hal_alloc_prefer_psram(_bufCap);
            if (!_dlSlots[i].buf) _dlSlots[i].buf = (uint8_t*)efm_hal_alloc_prefer_psram(_bufCap);
        }
    }
#if defined(EFM_ARCH_ESP32)
    if (!_txMutex) {
        _txMutex = xSemaphoreCreateMutex();
    }
#endif
    resetRx();
    _initialized = true;
}

void EfmProtocol::setConsoleInputCallback(EfmConsoleInputFn cb, void* user) {
    _consoleCb = cb;
    _consoleUser = user;
}

void EfmProtocol::txLock() {
#if defined(EFM_ARCH_ESP32)
    if (_txMutex) xSemaphoreTake(_txMutex, portMAX_DELAY);
#endif
}

void EfmProtocol::txUnlock() {
#if defined(EFM_ARCH_ESP32)
    if (_txMutex) xSemaphoreGive(_txMutex);
#endif
}

void EfmProtocol::resetRx() {
    _rxState = RX_MAGIC_0;
    _hdrPos = 0;
    _crcPos = 0;
    _rxPayloadPos = 0;
}

void EfmProtocol::clearUploadSlots() {
    bool keepPool = efm_hal_has_psram() || (efm_hal_heap_total() >= 300000UL);
    for (size_t i = 0; i < EFM_MAX_WINDOW_CAP; ++i) {
        _uploadSlots[i].occupied = false;
        _uploadSlots[i].len = 0;
        _uploadSlots[i].offset = 0;
        if (!keepPool && _uploadSlots[i].buf) {
            efm_hal_free(_uploadSlots[i].buf);
            _uploadSlots[i].buf = nullptr;
        }
    }
}

void EfmProtocol::clearDownloadSlots() {
    bool keepPool = efm_hal_has_psram() || (efm_hal_heap_total() >= 300000UL);
    for (size_t i = 0; i < EFM_MAX_WINDOW_CAP; ++i) {
        _dlSlots[i].active = false;
        _dlSlots[i].acked = false;
        _dlSlots[i].needsResend = false;
        _dlSlots[i].len = 0;
        if (!keepPool && _dlSlots[i].buf) {
            efm_hal_free(_dlSlots[i].buf);
            _dlSlots[i].buf = nullptr;
        }
    }
}

bool EfmProtocol::sendRawFrameLocked(EfmTransport* t, uint8_t flags, uint8_t cmdId, uint16_t seqId,
                                     const uint8_t* payload, size_t len) {
    if (!t) return false;
    uint8_t wireFlags = (uint8_t)((EFM_PROTO_VER_MAJOR << 4) | (flags & 0x0F));

    uint8_t hdr[8];
    hdr[0] = EFM_FRAME_MAGIC_0;
    hdr[1] = EFM_FRAME_MAGIC_1;
    hdr[2] = wireFlags;
    hdr[3] = cmdId;
    hdr[4] = (uint8_t)(seqId & 0xFF);
    hdr[5] = (uint8_t)((seqId >> 8) & 0xFF);
    hdr[6] = (uint8_t)(len & 0xFF);
    hdr[7] = (uint8_t)((len >> 8) & 0xFF);

    uint32_t crc = efm_crc32_update(0, hdr + 2, 6);
    if (len > 0 && payload) {
        crc = efm_crc32_update(crc, payload, len);
    }

    uint8_t crcBytes[4];
    crcBytes[0] = (uint8_t)(crc & 0xFF);
    crcBytes[1] = (uint8_t)((crc >> 8) & 0xFF);
    crcBytes[2] = (uint8_t)((crc >> 16) & 0xFF);
    crcBytes[3] = (uint8_t)((crc >> 24) & 0xFF);

    bool ok = (t->writeBytes(hdr, 8) == 8);
    if (ok && len > 0 && payload) {
        ok = (t->writeBytes(payload, len) == len);
    }
    if (ok) {
        ok = (t->writeBytes(crcBytes, 4) == 4);
    }
    return ok;
}

bool EfmProtocol::sendFrame(EfmTransport* t, uint8_t flags, uint8_t cmdId, uint16_t seqId,
                            const uint8_t* payload, size_t len, bool allowCompress) {
    if (!t) return false;
    uint8_t modFlags = flags & 0x0F;
    const uint8_t* sendPtr = payload;
    size_t sendLen = len;

    txLock();
    if (allowCompress && !t->isLoopback() && _compBuf && len >= 64 && efm_hal_compression_supported()) {
        size_t compLen = 0;
        if (efm_hal_compress(payload, len, _compBuf, _bufCap, &compLen) && compLen < len) {
            sendPtr = _compBuf;
            sendLen = compLen;
            modFlags |= EFM_FLAG_COMPRESSED;
        }
    }
    bool ok = sendRawFrameLocked(t, modFlags, cmdId, seqId, sendPtr, sendLen);
    txUnlock();
    return ok;
}

bool EfmProtocol::sendLogFrame(uint8_t level, uint8_t channel, const uint8_t* text, size_t len) {
    if (!_initialized || !text || len == 0) return false;
    EfmTransport* t = _cmdTransport ? _cmdTransport : _transports.activeTransport();
    if (!t || !t->isConnected()) return false;

    const size_t maxChunk = 224;
    size_t sentOff = 0;
    while (sentOff < len) {
        size_t chunk = len - sentOff;
        if (chunk > maxChunk) chunk = maxChunk;

        uint8_t payloadBuf[2 + 224];
        size_t payloadLen = 2 + chunk;
        payloadBuf[0] = level;
        payloadBuf[1] = channel;
        memcpy(payloadBuf + 2, text + sentOff, chunk);

        txLock();
        uint16_t seq = _logSeq++;
        bool ok = sendRawFrameLocked(t, 0, EFM_CMD_LOG_TEXT, seq, payloadBuf, payloadLen);
        txUnlock();
        if (!ok) return false;

        sentOff += chunk;
    }
    return true;
}

bool EfmProtocol::sendNack(EfmTransport* t, uint8_t cmdId, uint16_t seqId, EfmErrCode code, const char* msg) {
    uint8_t buf[160];
    BinWriter w(buf, sizeof(buf));
    w.writeU8((uint8_t)code);
    w.writeStr16(msg ? msg : errCodeToMsg(code));
    return sendFrame(t, EFM_FLAG_IS_NACK, cmdId, seqId, buf, w.pos, false);
}

bool EfmProtocol::sendProgress(uint64_t done, uint64_t total) {
    if (!_cmdTransport) return false;
    uint8_t buf[16];
    BinWriter w(buf, sizeof(buf));
    w.writeU64(done);
    w.writeU64(total);
    return sendFrame(_cmdTransport, EFM_FLAG_IS_ACK | EFM_FLAG_HAS_MORE,
                     EFM_CMD_PROGRESS, _activeOpSeq, buf, w.pos, false);
}

bool EfmProtocol::pollRxFrame(EfmTransport* t, uint8_t& outFlags, uint8_t& outCmd, uint16_t& outSeq,
                              const uint8_t*& outPayload, size_t& outLen) {
    if (!t || !_rxBuf) return false;

    if (_rxState != RX_MAGIC_0 && (millis() - _lastRxByteMs > 1500UL)) {
        resetRx();
    }

    for (;;) {
        if (_wirePos >= _wireLen) {
            if (t->available() <= 0) break;
            int r = t->readBytes(_wireBuf, sizeof(_wireBuf));
            if (r <= 0) break;
            _wirePos = 0;
            _wireLen = (size_t)r;
            _lastRxByteMs = millis();
        }

        while (_wirePos < _wireLen) {
            uint8_t b = _wireBuf[_wirePos++];
            switch (_rxState) {
                case RX_MAGIC_0:
                    if (b == EFM_FRAME_MAGIC_0) {
                        _rxState = RX_MAGIC_1;
                    }
                    break;

                case RX_MAGIC_1:
                    if (b == EFM_FRAME_MAGIC_1) {
                        _hdrPos = 0;
                        _rxState = RX_HEADER;
                    } else if (b != EFM_FRAME_MAGIC_0) {
                        _rxState = RX_MAGIC_0;
                    }
                    break;

                case RX_HEADER:
                    _hdrBuf[_hdrPos++] = b;
                    if (_hdrPos == 6) {
                        uint8_t ver = (_hdrBuf[0] >> 4) & 0x0F;
                        _rxFlags = _hdrBuf[0] & 0x0F;
                        _rxCmd = _hdrBuf[1];
                        _rxSeq = (uint16_t)_hdrBuf[2] | ((uint16_t)_hdrBuf[3] << 8);
                        _rxLen = (uint16_t)_hdrBuf[4] | ((uint16_t)_hdrBuf[5] << 8);
                        if (ver != EFM_PROTO_VER_MAJOR) {
                            resetRx();
                        } else if (_rxLen > _bufCap) {
                            sendNack(t, _rxCmd, _rxSeq, EFM_ERR_INVALID_ARGS, "Payload too large");
                            resetRx();
                        } else if (_rxLen == 0) {
                            _crcPos = 0;
                            _rxState = RX_CRC;
                        } else {
                            _rxPayloadPos = 0;
                            _rxState = RX_PAYLOAD;
                        }
                    }
                    break;

                case RX_PAYLOAD: {
                    _rxBuf[_rxPayloadPos++] = b;
                    size_t availInWire = _wireLen - _wirePos;
                    size_t need = _rxLen - _rxPayloadPos;
                    if (availInWire > 0 && need > 0) {
                        size_t take = availInWire < need ? availInWire : need;
                        memcpy(_rxBuf + _rxPayloadPos, _wireBuf + _wirePos, take);
                        _rxPayloadPos += take;
                        _wirePos += take;
                    }
                    if (_rxPayloadPos >= _rxLen) {
                        _crcPos = 0;
                        _rxState = RX_CRC;
                    }
                    break;
                }

                case RX_CRC:
                    _crcBuf[_crcPos++] = b;
                    if (_crcPos == 4) {
                        uint32_t rxCrc = (uint32_t)_crcBuf[0]
                                       | ((uint32_t)_crcBuf[1] << 8)
                                       | ((uint32_t)_crcBuf[2] << 16)
                                       | ((uint32_t)_crcBuf[3] << 24);
                        uint32_t calc = efm_crc32_update(0, _hdrBuf, 6);
                        if (_rxLen > 0) {
                            calc = efm_crc32_update(calc, _rxBuf, _rxLen);
                        }
                        resetRx();

                        if (calc != rxCrc) {
                            sendNack(t, _rxCmd, _rxSeq, EFM_ERR_BAD_CRC, "CRC mismatch");
                            continue;
                        }

                        outFlags = _rxFlags;
                        outCmd = _rxCmd;
                        outSeq = _rxSeq;
                        if (_rxFlags & EFM_FLAG_COMPRESSED) {
                            size_t decLen = 0;
                            if (!_decompBuf || !efm_hal_decompress(_rxBuf, _rxLen, _decompBuf, _bufCap, &decLen)) {
                                sendNack(t, _rxCmd, _rxSeq, EFM_ERR_INVALID_ARGS, "Decompress failed");
                                continue;
                            }
                            outPayload = _decompBuf;
                            outLen = decLen;
                        } else {
                            outPayload = _rxBuf;
                            outLen = _rxLen;
                        }
                        return true;
                    }
                    break;
            }
        }
    }
    return false;
}

bool EfmProtocol::checkAbortFromWire() {
    if (_abortRequested) return true;
    if (!_cmdTransport) return false;
    uint8_t fl, cmd;
    uint16_t seq;
    const uint8_t* p = nullptr;
    size_t len = 0;
    while (pollRxFrame(_cmdTransport, fl, cmd, seq, p, len)) {
        if (cmd == EFM_CMD_ABORT) {
            _abortRequested = true;
            sendFrame(_cmdTransport, EFM_FLAG_IS_ACK, EFM_CMD_ABORT, seq, nullptr, 0, false);
            return true;
        }
    }
    return false;
}

void EfmProtocol::poll() {
    _transports.poll();
    EfmTransport* t = _transports.selectActiveTransport();
    if (!t) return;

    for (int burst = 0; burst < 16; ++burst) {
        uint8_t flags = 0, cmd = 0;
        uint16_t seq = 0;
        const uint8_t* p = nullptr;
        size_t len = 0;
        if (!pollRxFrame(t, flags, cmd, seq, p, len)) break;
        dispatchFrame(t, flags, cmd, seq, p, len);
    }

    if (_dlSessActive) {
        stepDownload();
    }
}

void EfmProtocol::dispatchFrame(EfmTransport* t, uint8_t flags, uint8_t cmd, uint16_t seq,
                                const uint8_t* payload, size_t len) {
    _cmdTransport = t;
    _activeOpSeq = seq;
    _abortRequested = false;

    if (cmd == EFM_CMD_ABORT) {
        handleAbort(t, seq);
        return;
    }

    if (cmd == EFM_CMD_DOWNLOAD_DATA && _dlSessActive) {
        handleDownloadFlow(flags, seq, payload, len);
        return;
    }

    switch (cmd) {
        case EFM_CMD_HELLO:             handleHello(t, seq, payload, len); break;
        case EFM_CMD_PING:              handlePing(t, seq, payload, len); break;
        case EFM_CMD_SET_TIME:          handleSetTime(t, seq, payload, len); break;
        case EFM_CMD_LIST_DRIVES:       handleListDrives(t, seq); break;
        case EFM_CMD_DISK_INFO:         handleDiskInfo(t, seq, payload, len); break;
        case EFM_CMD_LIST_DIR:          handleListDir(t, seq, payload, len); break;
        case EFM_CMD_MKDIR:             handleMkdir(t, seq, payload, len); break;
        case EFM_CMD_DELETE:            handleDelete(t, seq, payload, len); break;
        case EFM_CMD_RENAME_MOVE:       handleRenameMove(t, seq, payload, len); break;
        case EFM_CMD_COPY:              handleCopy(t, seq, payload, len); break;
        case EFM_CMD_UPLOAD_START:      handleUploadStart(t, seq, payload, len); break;
        case EFM_CMD_UPLOAD_DATA:       handleUploadData(t, seq, payload, len); break;
        case EFM_CMD_UPLOAD_FINISH:     handleUploadFinish(t, seq, payload, len); break;
        case EFM_CMD_DOWNLOAD_START:    handleDownloadStart(t, seq, payload, len); break;
        case EFM_CMD_DELTA_HASHES:      handleDeltaHashes(t, seq, payload, len); break;
        case EFM_CMD_DELTA_PATCH_START: handleDeltaPatchStart(t, seq, payload, len); break;
        case EFM_CMD_DELTA_PATCH_OP:    handleDeltaPatchOp(t, seq, payload, len); break;
        case EFM_CMD_DELTA_PATCH_FINISH:handleDeltaPatchFinish(t, seq); break;
        case EFM_CMD_SEARCH:            handleSearch(t, seq, payload, len); break;
        case EFM_CMD_HASH:              handleHash(t, seq, payload, len); break;
        case EFM_CMD_READ_TAIL:         handleReadTail(t, seq, payload, len); break;
        case EFM_CMD_OTA_FLASH:         handleOtaFlash(t, seq, payload, len); break;
        case EFM_CMD_DIAG_INFO:         handleDiagInfo(t, seq); break;
        case EFM_CMD_UNMOUNT:           handleUnmount(t, seq, payload, len); break;
        case EFM_CMD_REMOUNT:           handleRemount(t, seq, payload, len); break;
        case EFM_CMD_CONSOLE_IN:        handleConsoleIn(t, seq, payload, len); break;
        default:
            sendNack(t, cmd, seq, EFM_ERR_UNKNOWN_CMD, nullptr);
            break;
    }
}

void EfmProtocol::handleHello(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len) {
    _deltaPatcher.abort(_storage);
    if (_uploadSessActive) {
        _storage.abortUpload();
        clearUploadSlots();
        _uploadSessActive = false;
    }
    if (_dlSessActive) {
        _storage.endDownload();
        clearDownloadSlots();
        _dlSessActive = false;
    }

    BinReader r(p, len);
    uint8_t cMaj = 2, cMin = 0, prefWin = 0;
    uint16_t prefMax = 0;
    if (len >= 5) {
        r.readU8(cMaj);
        r.readU8(cMin);
        r.readU16(prefMax);
        r.readU8(prefWin);
    }
    (void)cMaj;
    (void)cMin;

    uint16_t maxP = t->maxPayload();
    if (maxP > _bufCap) maxP = (uint16_t)_bufCap;
    if (prefMax > 0 && prefMax < maxP) {
        maxP = prefMax < 256 ? 256 : prefMax;
    }
    _negotiatedMaxPayload = maxP;

    uint8_t win = t->windowSize();
    if (win > EFM_MAX_WINDOW_CAP) win = EFM_MAX_WINDOW_CAP;
    if (prefWin > 0 && prefWin < win) win = prefWin;
    if (win == 0) win = 1;
    _negotiatedWindow = win;

    uint32_t caps = efm_hal_capabilities(_storage.isLittleFs(), _storage.isSpiffs());

    BinWriter w(_txBuf, _bufCap);
    w.writeU8(EFM_PROTO_VER_MAJOR);
    w.writeU8(EFM_PROTO_VER_MINOR);
    w.writeU16(_negotiatedMaxPayload);
    w.writeU8(_negotiatedWindow);
    w.writeU32(caps);
    w.writeStr16(EFM_BOARD_NAME);
    w.writeStr16(EFM_FW_VERSION);

    uint8_t drvCount = 0;
    if (_storage.isSdMounted()) ++drvCount;
    if (_storage.isFlashMounted()) ++drvCount;
    w.writeU8(drvCount);
    if (_storage.isSdMounted()) w.writeStr16("sd0:");
    if (_storage.isFlashMounted()) w.writeStr16("flash:");

    sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_HELLO, seq, _txBuf, w.pos, false);
}

void EfmProtocol::handlePing(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len) {
    sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_PING, seq, p, len, false);
}

void EfmProtocol::handleSetTime(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len) {
    BinReader r(p, len);
    int64_t ts = 0;
    if (!r.readI64(ts)) {
        sendNack(t, EFM_CMD_SET_TIME, seq, EFM_ERR_INVALID_ARGS, nullptr);
        return;
    }
    efm_hal_set_time(ts);
    BinWriter w(_txBuf, _bufCap);
    w.writeI64(efm_hal_get_time());
    sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_SET_TIME, seq, _txBuf, w.pos, false);
}

void EfmProtocol::handleAbort(EfmTransport* t, uint16_t seq) {
    _abortRequested = true;
    _deltaPatcher.abort(_storage);
    if (_uploadSessActive) {
        _storage.abortUpload();
        clearUploadSlots();
        _uploadSessActive = false;
    }
    if (_dlSessActive) {
        _storage.endDownload();
        clearDownloadSlots();
        _dlSessActive = false;
    }
    sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_ABORT, seq, nullptr, 0, false);
}

void EfmProtocol::handleConsoleIn(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len) {
    BinReader r(p, len);
    String line;
    if (!r.readStr16(line)) {
        sendNack(t, EFM_CMD_CONSOLE_IN, seq, EFM_ERR_INVALID_ARGS, nullptr);
        return;
    }
    sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_CONSOLE_IN, seq, nullptr, 0, false);
    if (_consoleCb) {
        _consoleCb(line.c_str(), _consoleUser);
    }
}

void EfmProtocol::handleListDrives(EfmTransport* t, uint16_t seq) {
    EfmDriveInfo sd{}, fl{};
    _storage.getDriveInfo(EFM_DRIVE_SD0, sd);
    bool hasFlash = _storage.getDriveInfo(EFM_DRIVE_FLASH, fl) || _storage.isLittleFs() || _storage.isSpiffs();

    uint8_t count = hasFlash ? 2 : 1;
    BinWriter w(_txBuf, _bufCap);
    w.writeU8(count);
    w.writeStr16(sd.name);
    w.writeStr16(sd.fsType);
    w.writeU8(sd.mounted ? 1 : 0);
    w.writeU64(sd.totalBytes);
    w.writeU64(sd.usedBytes);

    if (hasFlash) {
        w.writeStr16(fl.name);
        w.writeStr16(fl.fsType);
        w.writeU8(fl.mounted ? 1 : 0);
        w.writeU64(fl.totalBytes);
        w.writeU64(fl.usedBytes);
    }
    sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_LIST_DRIVES, seq, _txBuf, w.pos, false);
}

void EfmProtocol::handleDiskInfo(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len) {
    String drvStr = "sd0:";
    if (len >= 2) {
        BinReader r(p, len);
        r.readStr16(drvStr);
    }
    EfmDrive d = EFM_DRIVE_SD0;
    if (drvStr.startsWith("flash:") || drvStr == "flash") {
        d = EFM_DRIVE_FLASH;
    }
    EfmDriveInfo info{};
    _storage.getDriveInfo(d, info);
    uint64_t freeB = (info.totalBytes >= info.usedBytes) ? (info.totalBytes - info.usedBytes) : 0;

    BinWriter w(_txBuf, _bufCap);
    w.writeStr16(info.name);
    w.writeStr16(info.fsType);
    w.writeU8(info.mounted ? 1 : 0);
    w.writeU64(info.totalBytes);
    w.writeU64(info.usedBytes);
    w.writeU64(freeB);
    sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_DISK_INFO, seq, _txBuf, w.pos, false);
}

struct ListDirCtx {
    EfmProtocol* proto;
    EfmTransport* t;
    uint16_t seq;
    uint8_t* buf;
    size_t cap;
    size_t pos;
    uint16_t count;
};

static bool listDirEntryCb(const EfmDirEntry& e, void* user) {
    ListDirCtx* ctx = (ListDirCtx*)user;
    size_t nameLen = e.name.length();
    size_t needed = 2 + nameLen + 1 + 8 + 8;
    if (ctx->pos + needed > ctx->cap) {
        ctx->buf[0] = (uint8_t)(ctx->count & 0xFF);
        ctx->buf[1] = (uint8_t)((ctx->count >> 8) & 0xFF);
        ctx->proto->sendFrame(ctx->t, EFM_FLAG_IS_ACK | EFM_FLAG_HAS_MORE,
                              EFM_CMD_LIST_DIR, ctx->seq, ctx->buf, ctx->pos, true);
        ctx->pos = 2;
        ctx->count = 0;
    }
    if (ctx->pos + needed > ctx->cap) {
        return true;
    }
    BinWriter w(ctx->buf + ctx->pos, ctx->cap - ctx->pos);
    w.writeStr16(e.name.c_str());
    w.writeU8(e.isDir ? 1 : 0);
    w.writeU64(e.size);
    w.writeI64(e.mtime);
    ctx->pos += w.pos;
    ctx->count++;
    return true;
}

void EfmProtocol::handleListDir(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len) {
    BinReader r(p, len);
    String path;
    if (!r.readStr16(path)) {
        sendNack(t, EFM_CMD_LIST_DIR, seq, EFM_ERR_INVALID_ARGS, nullptr);
        return;
    }
    ListDirCtx ctx{this, t, seq, _txBuf, _negotiatedMaxPayload, 2, 0};
    EfmErrCode err = _storage.listDir(path.c_str(), listDirEntryCb, &ctx);
    if (err != EFM_ERR_OK) {
        sendNack(t, EFM_CMD_LIST_DIR, seq, err, nullptr);
        return;
    }
    _txBuf[0] = (uint8_t)(ctx.count & 0xFF);
    _txBuf[1] = (uint8_t)((ctx.count >> 8) & 0xFF);
    sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_LIST_DIR, seq, _txBuf, ctx.pos, true);
}

void EfmProtocol::handleMkdir(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len) {
    BinReader r(p, len);
    String path;
    uint8_t rec = 1;
    if (!r.readStr16(path)) {
        sendNack(t, EFM_CMD_MKDIR, seq, EFM_ERR_INVALID_ARGS, nullptr);
        return;
    }
    if (r.pos < r.len) r.readU8(rec);
    EfmErrCode err = _storage.mkdirPath(path.c_str(), rec != 0);
    if (err != EFM_ERR_OK) {
        sendNack(t, EFM_CMD_MKDIR, seq, err, nullptr);
        return;
    }
    sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_MKDIR, seq, nullptr, 0, false);
}

void EfmProtocol::handleDelete(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len) {
    BinReader r(p, len);
    String path;
    uint8_t rec = 1;
    if (!r.readStr16(path)) {
        sendNack(t, EFM_CMD_DELETE, seq, EFM_ERR_INVALID_ARGS, nullptr);
        return;
    }
    if (r.pos < r.len) r.readU8(rec);
    uint32_t deleted = 0;
    EfmErrCode err = _storage.deletePath(path.c_str(), rec != 0, &deleted, progressBridge, abortCheckBridge, this);
    if (err != EFM_ERR_OK) {
        sendNack(t, EFM_CMD_DELETE, seq, err, nullptr);
        return;
    }
    BinWriter w(_txBuf, _bufCap);
    w.writeU32(deleted);
    sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_DELETE, seq, _txBuf, w.pos, false);
}

void EfmProtocol::handleRenameMove(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len) {
    BinReader r(p, len);
    String src, dst;
    if (!r.readStr16(src) || !r.readStr16(dst)) {
        sendNack(t, EFM_CMD_RENAME_MOVE, seq, EFM_ERR_INVALID_ARGS, nullptr);
        return;
    }
    EfmErrCode err = _storage.renameMove(src.c_str(), dst.c_str(), progressBridge, abortCheckBridge, this);
    if (err != EFM_ERR_OK) {
        sendNack(t, EFM_CMD_RENAME_MOVE, seq, err, nullptr);
        return;
    }
    sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_RENAME_MOVE, seq, nullptr, 0, false);
}

void EfmProtocol::handleCopy(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len) {
    BinReader r(p, len);
    String src, dst;
    if (!r.readStr16(src) || !r.readStr16(dst)) {
        sendNack(t, EFM_CMD_COPY, seq, EFM_ERR_INVALID_ARGS, nullptr);
        return;
    }
    uint64_t bytes = 0;
    uint32_t items = 0;
    EfmErrCode err = _storage.copyPath(src.c_str(), dst.c_str(), &bytes, &items, progressBridge, abortCheckBridge, this);
    if (err != EFM_ERR_OK) {
        sendNack(t, EFM_CMD_COPY, seq, err, nullptr);
        return;
    }
    BinWriter w(_txBuf, _bufCap);
    w.writeU64(bytes);
    w.writeU32(items);
    sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_COPY, seq, _txBuf, w.pos, false);
}

// =============================================================================
// Sliding-Window Upload Handlers
// =============================================================================
void EfmProtocol::handleUploadStart(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len) {
    BinReader r(p, len);
    String path;
    uint64_t totalSize = 0, offset = 0;
    uint8_t flags = 0;
    if (!r.readStr16(path) || !r.readU64(totalSize) || !r.readU64(offset) || !r.readU8(flags)) {
        sendNack(t, EFM_CMD_UPLOAD_START, seq, EFM_ERR_INVALID_ARGS, nullptr);
        return;
    }

    if (_uploadSessActive) {
        _storage.abortUpload();
        clearUploadSlots();
        _uploadSessActive = false;
    }
    if (_dlSessActive) {
        _storage.endDownload();
        clearDownloadSlots();
        _dlSessActive = false;
    }

    bool atomic = (flags & 0x04) != 0;
    uint64_t acceptedOffset = 0;
    EfmErrCode err = _storage.beginUpload(path.c_str(), offset, (flags & 0x01) != 0, atomic, &acceptedOffset);
    if (err != EFM_ERR_OK) {
        sendNack(t, EFM_CMD_UPLOAD_START, seq, err, nullptr);
        return;
    }

    _uploadChunkSize = (_negotiatedMaxPayload > 8) ? (_negotiatedMaxPayload - 8) : 256;
    _uploadWindow = _negotiatedWindow;
    if (_uploadWindow > EFM_MAX_WINDOW_CAP) _uploadWindow = EFM_MAX_WINDOW_CAP;
    _uploadExpectedOffset = acceptedOffset;
    _uploadSessActive = true;

    for (size_t i = 0; i < EFM_MAX_WINDOW_CAP; ++i) {
        _uploadSlots[i].occupied = false;
    }

    BinWriter w(_txBuf, _bufCap);
    w.writeU64(acceptedOffset);
    w.writeU16(_uploadChunkSize);
    w.writeU8(_uploadWindow);
    sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_UPLOAD_START, seq, _txBuf, w.pos, false);
}

void EfmProtocol::handleUploadData(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len) {
    if (!_uploadSessActive || len < 8) {
        sendNack(t, EFM_CMD_UPLOAD_DATA, seq, EFM_ERR_INVALID_ARGS, nullptr);
        return;
    }
    BinReader r(p, len);
    uint64_t offset = 0;
    r.readU64(offset);
    const uint8_t* data = p + 8;
    size_t dataLen = len - 8;

    if (offset < _uploadExpectedOffset) {
        BinWriter w(_txBuf, _bufCap);
        w.writeU16(seq);
        w.writeU64(_uploadExpectedOffset);
        sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_UPLOAD_DATA, seq, _txBuf, w.pos, false);
        return;
    }

    if (offset == _uploadExpectedOffset) {
        EfmErrCode err = _storage.writeUploadChunk(offset, data, dataLen);
        if (err != EFM_ERR_OK) {
            sendNack(t, EFM_CMD_UPLOAD_DATA, seq, err, nullptr);
            return;
        }
        _uploadExpectedOffset += dataLen;

        bool progressed = true;
        while (progressed) {
            progressed = false;
            for (uint8_t i = 0; i < _uploadWindow; ++i) {
                if (_uploadSlots[i].occupied && _uploadSlots[i].offset == _uploadExpectedOffset) {
                    EfmErrCode ferr = _storage.writeUploadChunk(_uploadSlots[i].offset, _uploadSlots[i].buf, _uploadSlots[i].len);
                    if (ferr != EFM_ERR_OK) {
                        sendNack(t, EFM_CMD_UPLOAD_DATA, seq, ferr, nullptr);
                        return;
                    }
                    _uploadExpectedOffset += _uploadSlots[i].len;
                    _uploadSlots[i].occupied = false;
                    progressed = true;
                    break;
                }
            }
        }
    } else {
        uint64_t windowSpan = (uint64_t)_uploadWindow * (uint64_t)_uploadChunkSize;
        if (offset >= _uploadExpectedOffset + windowSpan || dataLen > _bufCap) {
            sendNack(t, EFM_CMD_UPLOAD_DATA, seq, EFM_ERR_INVALID_ARGS, "Offset outside sliding window");
            return;
        }
        int freeIdx = -1;
        bool already = false;
        for (uint8_t i = 0; i < _uploadWindow; ++i) {
            if (_uploadSlots[i].occupied && _uploadSlots[i].offset == offset) {
                already = true;
                break;
            }
            if (!_uploadSlots[i].occupied && freeIdx < 0) {
                freeIdx = (int)i;
            }
        }
        if (!already) {
            if (freeIdx < 0) {
                sendNack(t, EFM_CMD_UPLOAD_DATA, seq, EFM_ERR_BUSY, "Reorder window full");
                return;
            }
            if (!_uploadSlots[freeIdx].buf) {
                _uploadSlots[freeIdx].buf = (uint8_t*)efm_hal_alloc_prefer_psram(_uploadChunkSize + 16);
                if (!_uploadSlots[freeIdx].buf) {
                    sendNack(t, EFM_CMD_UPLOAD_DATA, seq, EFM_ERR_NO_SPACE, "No slot memory");
                    return;
                }
            }
            memcpy(_uploadSlots[freeIdx].buf, data, dataLen);
            _uploadSlots[freeIdx].seq = seq;
            _uploadSlots[freeIdx].offset = offset;
            _uploadSlots[freeIdx].len = dataLen;
            _uploadSlots[freeIdx].occupied = true;
        }
    }

    BinWriter w(_txBuf, _bufCap);
    w.writeU16(seq);
    w.writeU64(_uploadExpectedOffset);
    sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_UPLOAD_DATA, seq, _txBuf, w.pos, false);
}

void EfmProtocol::handleUploadFinish(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len) {
    if (!_uploadSessActive) {
        sendNack(t, EFM_CMD_UPLOAD_FINISH, seq, EFM_ERR_INVALID_ARGS, nullptr);
        return;
    }
    BinReader r(p, len);
    uint64_t expSize = 0;
    uint8_t hasCrc = 0;
    uint32_t expCrc = 0;
    if (!r.readU64(expSize) || !r.readU8(hasCrc) || !r.readU32(expCrc)) {
        sendNack(t, EFM_CMD_UPLOAD_FINISH, seq, EFM_ERR_INVALID_ARGS, nullptr);
        return;
    }

    clearUploadSlots();
    _uploadSessActive = false;

    uint64_t finalSize = 0;
    uint32_t actualCrc = 0;
    EfmErrCode err = _storage.finishUpload(expSize, hasCrc != 0, expCrc, &finalSize, &actualCrc);
    if (err != EFM_ERR_OK) {
        sendNack(t, EFM_CMD_UPLOAD_FINISH, seq, err, nullptr);
        return;
    }

    BinWriter w(_txBuf, _bufCap);
    w.writeU64(finalSize);
    w.writeU32(actualCrc);
    sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_UPLOAD_FINISH, seq, _txBuf, w.pos, false);
}

// =============================================================================
// Sliding-Window Download Handlers
// =============================================================================
void EfmProtocol::handleDownloadStart(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len) {
    BinReader r(p, len);
    String path;
    uint64_t offset = 0;
    uint8_t flags = 0;
    if (!r.readStr16(path) || !r.readU64(offset) || !r.readU8(flags)) {
        sendNack(t, EFM_CMD_DOWNLOAD_START, seq, EFM_ERR_INVALID_ARGS, nullptr);
        return;
    }

    if (_uploadSessActive) {
        _storage.abortUpload();
        clearUploadSlots();
        _uploadSessActive = false;
    }
    if (_dlSessActive) {
        _storage.endDownload();
        clearDownloadSlots();
        _dlSessActive = false;
    }

    uint64_t totalSize = 0;
    EfmErrCode err = _storage.beginDownload(path.c_str(), offset, &totalSize);
    if (err != EFM_ERR_OK) {
        sendNack(t, EFM_CMD_DOWNLOAD_START, seq, err, nullptr);
        return;
    }

    _dlChunkSize = (_negotiatedMaxPayload > 8) ? (_negotiatedMaxPayload - 8) : 256;
    _dlWindow = _negotiatedWindow;
    if (_dlWindow > EFM_MAX_WINDOW_CAP) _dlWindow = EFM_MAX_WINDOW_CAP;
    _dlTotalSize = totalSize;
    _dlBaseOffset = offset;
    _dlNextSendOffset = offset;
    _dlNextSeq = 0;
    _dlAllowCompress = (flags & 0x01) != 0;
    clearDownloadSlots();

    BinWriter w(_txBuf, _bufCap);
    w.writeU64(totalSize);
    w.writeU64(offset);
    w.writeU16(_dlChunkSize);
    w.writeU8(_dlWindow);
    sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_DOWNLOAD_START, seq, _txBuf, w.pos, false);

    if (offset >= totalSize) {
        BinWriter ew(_txBuf, _bufCap);
        ew.writeU64(totalSize);
        sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_DOWNLOAD_DATA, 0, _txBuf, ew.pos, false);
        _storage.endDownload();
        _dlSessActive = false;
    } else {
        _dlSessActive = true;
    }
}

void EfmProtocol::handleDownloadFlow(uint8_t flags, uint16_t seq, const uint8_t* p, size_t len) {
    BinReader r(p, len);
    uint64_t off = 0;
    if (len >= 8) r.readU64(off);

    if (flags & EFM_FLAG_IS_ACK) {
        for (uint8_t i = 0; i < _dlWindow; ++i) {
            if (_dlSlots[i].active && (_dlSlots[i].seq == seq || (len >= 8 && _dlSlots[i].offset == off))) {
                _dlSlots[i].acked = true;
                break;
            }
        }
        bool advanced = true;
        while (advanced) {
            advanced = false;
            for (uint8_t i = 0; i < _dlWindow; ++i) {
                if (_dlSlots[i].active && _dlSlots[i].acked && _dlSlots[i].offset == _dlBaseOffset) {
                    _dlBaseOffset += _dlSlots[i].len;
                    _dlSlots[i].active = false;
                    _dlSlots[i].acked = false;
                    advanced = true;
                    break;
                }
            }
        }
    } else if (flags & EFM_FLAG_IS_NACK) {
        for (uint8_t i = 0; i < _dlWindow; ++i) {
            if (_dlSlots[i].active && (_dlSlots[i].seq == seq || (len >= 8 && _dlSlots[i].offset == off))) {
                _dlSlots[i].needsResend = true;
                break;
            }
        }
    }
}

void EfmProtocol::stepDownload() {
    if (!_dlSessActive || !_cmdTransport) return;

    uint32_t now = millis();
    uint8_t activeCount = 0;
    int freeIdx = -1;

    for (uint8_t i = 0; i < _dlWindow; ++i) {
        if (_dlSlots[i].active) {
            ++activeCount;
            if (!_dlSlots[i].acked && (_dlSlots[i].needsResend || (now - _dlSlots[i].lastSentMs > 2000UL))) {
                if (_dlSlots[i].retries >= 6) {
                    sendNack(_cmdTransport, EFM_CMD_DOWNLOAD_DATA, _dlSlots[i].seq, EFM_ERR_IO, "Download retry limit");
                    _storage.endDownload();
                    clearDownloadSlots();
                    _dlSessActive = false;
                    return;
                }
                BinWriter w(_txBuf, _bufCap);
                w.writeU64(_dlSlots[i].offset);
                w.writeBytes(_dlSlots[i].buf, _dlSlots[i].len);
                sendFrame(_cmdTransport, EFM_FLAG_IS_ACK | EFM_FLAG_HAS_MORE,
                          EFM_CMD_DOWNLOAD_DATA, _dlSlots[i].seq, _txBuf, w.pos, _dlAllowCompress);
                _dlSlots[i].lastSentMs = millis();
                _dlSlots[i].retries++;
                _dlSlots[i].needsResend = false;
                return;
            }
        } else if (freeIdx < 0) {
            freeIdx = (int)i;
        }
    }

    if (activeCount == 0 && _dlNextSendOffset >= _dlTotalSize) {
        BinWriter ew(_txBuf, _bufCap);
        ew.writeU64(_dlTotalSize);
        sendFrame(_cmdTransport, EFM_FLAG_IS_ACK, EFM_CMD_DOWNLOAD_DATA, _dlNextSeq, _txBuf, ew.pos, false);
        _storage.endDownload();
        clearDownloadSlots();
        _dlSessActive = false;
        return;
    }

    if (freeIdx >= 0 && activeCount < _dlWindow && _dlNextSendOffset < _dlTotalSize) {
        if (!_dlSlots[freeIdx].buf) {
            _dlSlots[freeIdx].buf = (uint8_t*)efm_hal_alloc_prefer_psram(_dlChunkSize + 16);
            if (!_dlSlots[freeIdx].buf) {
                sendNack(_cmdTransport, EFM_CMD_DOWNLOAD_DATA, _dlNextSeq, EFM_ERR_NO_SPACE, "No TX slot memory");
                _storage.endDownload();
                clearDownloadSlots();
                _dlSessActive = false;
                return;
            }
        }

        uint64_t rem = _dlTotalSize - _dlNextSendOffset;
        size_t toRead = (rem > _dlChunkSize) ? _dlChunkSize : (size_t)rem;
        size_t actualRead = 0;
        EfmErrCode err = _storage.readDownloadChunk(_dlNextSendOffset, _dlSlots[freeIdx].buf, toRead, &actualRead);
        if (err != EFM_ERR_OK || actualRead == 0) {
            sendNack(_cmdTransport, EFM_CMD_DOWNLOAD_DATA, _dlNextSeq, err != EFM_ERR_OK ? err : EFM_ERR_IO, nullptr);
            _storage.endDownload();
            clearDownloadSlots();
            _dlSessActive = false;
            return;
        }

        uint16_t cseq = _dlNextSeq++;
        _dlSlots[freeIdx].active = true;
        _dlSlots[freeIdx].acked = false;
        _dlSlots[freeIdx].needsResend = false;
        _dlSlots[freeIdx].seq = cseq;
        _dlSlots[freeIdx].offset = _dlNextSendOffset;
        _dlSlots[freeIdx].len = actualRead;
        _dlSlots[freeIdx].lastSentMs = millis();
        _dlSlots[freeIdx].retries = 0;

        BinWriter w(_txBuf, _bufCap);
        w.writeU64(_dlNextSendOffset);
        w.writeBytes(_dlSlots[freeIdx].buf, actualRead);
        sendFrame(_cmdTransport, EFM_FLAG_IS_ACK | EFM_FLAG_HAS_MORE,
                  EFM_CMD_DOWNLOAD_DATA, cseq, _txBuf, w.pos, _dlAllowCompress);

        _dlNextSendOffset += actualRead;
    }
}

struct SearchCtx {
    EfmProtocol* proto;
    EfmTransport* t;
    uint16_t seq;
    uint8_t* buf;
    size_t cap;
    size_t pos;
    uint16_t count;
};

static bool searchMatchCb(const String& fullPath, bool isDir, uint64_t size, int64_t mtime, void* user) {
    SearchCtx* ctx = (SearchCtx*)user;
    size_t needed = 2 + fullPath.length() + 1 + 8 + 8;
    if (ctx->pos + needed + 5 > ctx->cap) {
        ctx->buf[0] = (uint8_t)(ctx->count & 0xFF);
        ctx->buf[1] = (uint8_t)((ctx->count >> 8) & 0xFF);
        ctx->proto->sendFrame(ctx->t, EFM_FLAG_IS_ACK | EFM_FLAG_HAS_MORE,
                              EFM_CMD_SEARCH, ctx->seq, ctx->buf, ctx->pos, true);
        ctx->pos = 2;
        ctx->count = 0;
    }
    if (ctx->pos + needed + 5 > ctx->cap) return true;

    BinWriter w(ctx->buf + ctx->pos, ctx->cap - ctx->pos);
    w.writeStr16(fullPath.c_str());
    w.writeU8(isDir ? 1 : 0);
    w.writeU64(size);
    w.writeI64(mtime);
    ctx->pos += w.pos;
    ctx->count++;
    return true;
}

void EfmProtocol::handleSearch(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len) {
    BinReader r(p, len);
    String root, substr, ext;
    uint64_t minS = 0, maxS = 0xFFFFFFFFFFFFFFFFULL;
    uint32_t maxRes = 0;
    if (!r.readStr16(root) || !r.readStr16(substr) || !r.readStr16(ext) ||
        !r.readU64(minS) || !r.readU64(maxS) || !r.readU32(maxRes)) {
        sendNack(t, EFM_CMD_SEARCH, seq, EFM_ERR_INVALID_ARGS, nullptr);
        return;
    }

    SearchCtx ctx{this, t, seq, _txBuf, _negotiatedMaxPayload, 2, 0};
    uint32_t totalMatched = 0;
    bool truncated = false;
    EfmErrCode err = _storage.search(
        root.c_str(), substr.c_str(), ext.c_str(), minS, maxS, maxRes,
        &totalMatched, &truncated, searchMatchCb, &ctx, abortCheckBridge, this
    );
    if (err != EFM_ERR_OK) {
        sendNack(t, EFM_CMD_SEARCH, seq, err, nullptr);
        return;
    }

    _txBuf[0] = (uint8_t)(ctx.count & 0xFF);
    _txBuf[1] = (uint8_t)((ctx.count >> 8) & 0xFF);
    BinWriter tail(_txBuf + ctx.pos, _bufCap - ctx.pos);
    tail.writeU32(totalMatched);
    tail.writeU8(truncated ? 1 : 0);
    sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_SEARCH, seq, _txBuf, ctx.pos + tail.pos, true);
}

void EfmProtocol::handleHash(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len) {
    BinReader r(p, len);
    String path;
    uint8_t algo = 0;
    if (!r.readStr16(path) || !r.readU8(algo)) {
        sendNack(t, EFM_CMD_HASH, seq, EFM_ERR_INVALID_ARGS, nullptr);
        return;
    }

    uint8_t digest[32];
    uint8_t digestLen = 0;
    uint64_t fileSize = 0;
    EfmErrCode err = _storage.computeHash(
        path.c_str(), algo, digest, &digestLen, &fileSize,
        progressBridge, abortCheckBridge, this
    );
    if (err != EFM_ERR_OK) {
        sendNack(t, EFM_CMD_HASH, seq, err, nullptr);
        return;
    }

    BinWriter w(_txBuf, _bufCap);
    w.writeU8(algo);
    w.writeU8(digestLen);
    w.writeBytes(digest, digestLen);
    w.writeU64(fileSize);
    sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_HASH, seq, _txBuf, w.pos, false);
}

void EfmProtocol::handleReadTail(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len) {
    BinReader r(p, len);
    String path;
    uint64_t offset = 0;
    uint32_t maxBytes = 0;
    if (!r.readStr16(path) || !r.readU64(offset) || !r.readU32(maxBytes)) {
        sendNack(t, EFM_CMD_READ_TAIL, seq, EFM_ERR_INVALID_ARGS, nullptr);
        return;
    }

    const size_t hdrBytes = 17;
    size_t cap = (_negotiatedMaxPayload > hdrBytes) ? (_negotiatedMaxPayload - hdrBytes) : 256;
    if (maxBytes == 0 || maxBytes > cap) maxBytes = (uint32_t)cap;

    size_t readLen = 0;
    uint64_t fsize = 0, actualOff = 0;
    bool truncated = false;
    EfmErrCode err = _storage.readTail(
        path.c_str(), offset, maxBytes, _txBuf + hdrBytes,
        &readLen, &fsize, &actualOff, &truncated
    );
    if (err != EFM_ERR_OK) {
        sendNack(t, EFM_CMD_READ_TAIL, seq, err, nullptr);
        return;
    }

    BinWriter w(_txBuf, hdrBytes);
    w.writeU64(fsize);
    w.writeU64(actualOff);
    w.writeU8(truncated ? 1 : 0);
    sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_READ_TAIL, seq, _txBuf, hdrBytes + readLen, true);
}

void EfmProtocol::handleOtaFlash(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len) {
    BinReader r(p, len);
    String path;
    uint8_t flags = 0;
    if (!r.readStr16(path) || !r.readU8(flags)) {
        sendNack(t, EFM_CMD_OTA_FLASH, seq, EFM_ERR_INVALID_ARGS, nullptr);
        return;
    }
    bool rebootAfter = (flags & 0x01) != 0;

    uint64_t flashedBytes = 0;
    uint64_t tmpOff = 0;
    uint8_t dummy = 0;
    size_t dummyRead = 0;
    bool dummyTrunc = false;
    _storage.readTail(path.c_str(), 0, 0, &dummy, &dummyRead, &flashedBytes, &tmpOff, &dummyTrunc);

    EfmErrCode err = _storage.otaFlash(path.c_str(), rebootAfter, progressBridge, abortCheckBridge, this);
    if (err != EFM_ERR_OK) {
        sendNack(t, EFM_CMD_OTA_FLASH, seq, err, nullptr);
        return;
    }

    BinWriter w(_txBuf, _bufCap);
    w.writeU64(flashedBytes);
    w.writeU8(rebootAfter ? 1 : 0);
    sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_OTA_FLASH, seq, _txBuf, w.pos, false);
    t->flush();

    if (rebootAfter) {
        delay(200);
        efm_hal_restart();
    }
}

void EfmProtocol::handleDiagInfo(EfmTransport* t, uint16_t seq) {
    char ipBuf[32];
    _transports.getWifiIp(ipBuf, sizeof(ipBuf));

    BinWriter w(_txBuf, _bufCap);
    w.writeStr16(efm_hal_arch_name());
    w.writeStr16(efm_hal_chip_model());
    w.writeU32(efm_hal_cpu_mhz());
    w.writeU8(efm_hal_core_count());
    w.writeU32(efm_hal_heap_total());
    w.writeU32(efm_hal_heap_free());
    w.writeU32(efm_hal_psram_total());
    w.writeU32(efm_hal_psram_free());
    w.writeU8(_storage.isSdMounted() ? 1 : 0);
    w.writeStr16(_storage.sdCardTypeStr());
    w.writeU32(_storage.sdSpiHz());
    w.writeStr16(_storage.sdFsTypeStr());
    w.writeStr16(_storage.flashFsTypeStr());
    w.writeU64((uint64_t)millis());
    w.writeU8(_transports.isWifiConnected() ? 1 : 0);
    w.writeStr16(ipBuf);
    sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_DIAG_INFO, seq, _txBuf, w.pos, false);
}

void EfmProtocol::handleUnmount(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len) {
    String drvStr = "sd0:";
    if (len >= 2) {
        BinReader r(p, len);
        r.readStr16(drvStr);
    }
    EfmDrive d = drvStr.startsWith("flash") ? EFM_DRIVE_FLASH : EFM_DRIVE_SD0;
    EfmErrCode err = _storage.unmountDrive(d);
    if (err != EFM_ERR_OK) {
        sendNack(t, EFM_CMD_UNMOUNT, seq, err, nullptr);
        return;
    }
    sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_UNMOUNT, seq, nullptr, 0, false);
}

void EfmProtocol::handleRemount(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len) {
    String drvStr = "sd0:";
    if (len >= 2) {
        BinReader r(p, len);
        r.readStr16(drvStr);
    }
    EfmDrive d = drvStr.startsWith("flash") ? EFM_DRIVE_FLASH : EFM_DRIVE_SD0;
    EfmErrCode err = _storage.remountDrive(d);
    if (err != EFM_ERR_OK) {
        sendNack(t, EFM_CMD_REMOUNT, seq, err, nullptr);
        return;
    }
    BinWriter w(_txBuf, _bufCap);
    w.writeU8(_storage.isSdMounted() ? 1 : 0);
    w.writeStr16(_storage.sdCardTypeStr());
    sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_REMOUNT, seq, _txBuf, w.pos, false);
}

// =============================================================================
// v3.0 Delta Sync, Signed OTA, SD Health/Raw, NVS & Partition Handlers
// =============================================================================
struct DeltaHashEmitCtx {
    EfmProtocol* proto;
    EfmTransport* t;
    uint16_t seq;
    uint8_t* txBuf;
    size_t bufCap;
};

static bool delta_hash_batch_cb(uint64_t totalFileSize, uint32_t blockSize,
                                uint32_t startIdx, const EfmDeltaBlockHash* items,
                                size_t count, bool hasMore, void* user) {
    DeltaHashEmitCtx* c = (DeltaHashEmitCtx*)user;
    BinWriter w(c->txBuf, c->bufCap);
    w.writeU64(totalFileSize);
    w.writeU32(blockSize);
    w.writeU32(startIdx);
    w.writeU16((uint16_t)count);
    for (size_t i = 0; i < count; ++i) {
        w.writeU32(items[i].blockLen);
        w.writeU32(items[i].crc32);
        w.writeBytes(items[i].shaPrefix, 8);
    }
    uint8_t fl = EFM_FLAG_IS_ACK | (hasMore ? EFM_FLAG_HAS_MORE : 0);
    return c->proto->sendFrame(c->t, fl, EFM_CMD_DELTA_HASHES, c->seq, c->txBuf, w.pos, true);
}

void EfmProtocol::handleDeltaHashes(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len) {
    BinReader r(p, len);
    String path;
    uint32_t blockSize = 4096;
    if (!r.readStr16(path) || !r.readU32(blockSize)) {
        sendNack(t, EFM_CMD_DELTA_HASHES, seq, EFM_ERR_INVALID_ARGS, nullptr);
        return;
    }
    if (blockSize == 0) blockSize = 4096;
    size_t maxPerBatch = (_negotiatedMaxPayload > 64) ? (_negotiatedMaxPayload - 32) / 16 : 16;
    if (maxPerBatch > 256) maxPerBatch = 256;
    if (maxPerBatch < 8) maxPerBatch = 8;

    DeltaHashEmitCtx ctx{ this, t, seq, _txBuf, _bufCap };
    EfmErrCode err = efm_delta_stream_hashes(_storage, path.c_str(), blockSize, maxPerBatch, delta_hash_batch_cb, &ctx);
    if (err != EFM_ERR_OK) {
        sendNack(t, EFM_CMD_DELTA_HASHES, seq, err, nullptr);
    }
}

void EfmProtocol::handleDeltaPatchStart(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len) {
    BinReader r(p, len);
    String path;
    uint64_t newSize = 0;
    uint32_t expectedCrc = 0;
    if (!r.readStr16(path) || !r.readU64(newSize) || !r.readU32(expectedCrc)) {
        sendNack(t, EFM_CMD_DELTA_PATCH_START, seq, EFM_ERR_INVALID_ARGS, nullptr);
        return;
    }
    if (_uploadSessActive) {
        _storage.abortUpload();
        clearUploadSlots();
        _uploadSessActive = false;
    }
    if (_dlSessActive) {
        _storage.endDownload();
        clearDownloadSlots();
        _dlSessActive = false;
    }
    EfmErrCode err = _deltaPatcher.begin(_storage, path.c_str(), newSize, expectedCrc);
    if (err != EFM_ERR_OK) {
        sendNack(t, EFM_CMD_DELTA_PATCH_START, seq, err, nullptr);
        return;
    }
    uint8_t ack = 1;
    sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_DELTA_PATCH_START, seq, &ack, 1, false);
}

void EfmProtocol::handleDeltaPatchOp(EfmTransport* t, uint16_t seq, const uint8_t* p, size_t len) {
    BinReader r(p, len);
    uint16_t opCount = 0;
    if (!r.readU16(opCount)) {
        sendNack(t, EFM_CMD_DELTA_PATCH_OP, seq, EFM_ERR_INVALID_ARGS, nullptr);
        return;
    }
    for (uint16_t i = 0; i < opCount; ++i) {
        uint8_t opType = 0;
        if (!r.readU8(opType)) {
            sendNack(t, EFM_CMD_DELTA_PATCH_OP, seq, EFM_ERR_INVALID_ARGS, nullptr);
            return;
        }
        if (opType == 0) {
            uint64_t oldOff = 0;
            uint32_t cpLen = 0;
            if (!r.readU64(oldOff) || !r.readU32(cpLen)) {
                sendNack(t, EFM_CMD_DELTA_PATCH_OP, seq, EFM_ERR_INVALID_ARGS, nullptr);
                return;
            }
            EfmErrCode err = _deltaPatcher.applyCopyOld(_storage, oldOff, cpLen);
            if (err != EFM_ERR_OK) {
                sendNack(t, EFM_CMD_DELTA_PATCH_OP, seq, err, nullptr);
                return;
            }
        } else if (opType == 1) {
            uint32_t litLen = 0;
            if (!r.readU32(litLen) || (r.pos + litLen > r.len)) {
                sendNack(t, EFM_CMD_DELTA_PATCH_OP, seq, EFM_ERR_INVALID_ARGS, nullptr);
                return;
            }
            EfmErrCode err = _deltaPatcher.applyLiteral(_storage, r.data + r.pos, litLen);
            r.pos += litLen;
            if (err != EFM_ERR_OK) {
                sendNack(t, EFM_CMD_DELTA_PATCH_OP, seq, err, nullptr);
                return;
            }
        } else {
            sendNack(t, EFM_CMD_DELTA_PATCH_OP, seq, EFM_ERR_INVALID_ARGS, "Unknown delta op");
            return;
        }
    }
    uint8_t ackBuf[8];
    BinWriter w(ackBuf, sizeof(ackBuf));
    w.writeU64(_deltaPatcher.stagedBytes());
    sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_DELTA_PATCH_OP, seq, ackBuf, w.pos, false);
}

void EfmProtocol::handleDeltaPatchFinish(EfmTransport* t, uint16_t seq) {
    uint64_t finalSz = 0;
    uint32_t actualCrc = 0;
    EfmErrCode err = _deltaPatcher.finish(_storage, &finalSz, &actualCrc);
    if (err != EFM_ERR_OK) {
        sendNack(t, EFM_CMD_DELTA_PATCH_FINISH, seq, err, nullptr);
        return;
    }
    BinWriter w(_txBuf, _bufCap);
    w.writeU64(finalSz);
    w.writeU32(actualCrc);
    sendFrame(t, EFM_FLAG_IS_ACK, EFM_CMD_DELTA_PATCH_FINISH, seq, _txBuf, w.pos, false);
}
