#include "EFMServer.h"
#include <stdarg.h>
#include <stdio.h>
#include <string.h>

#if defined(EFM_ARCH_ESP32)
  #include <esp_log.h>
#endif

// =============================================================================
// EfmLogStream (Line-Buffered Multiplexed Print Stream)
// =============================================================================
EfmLogStream::EfmLogStream(EfmProtocol* proto)
    : _proto(proto), _level(EFM_LOG_INFO), _linePos(0)
#if defined(EFM_ARCH_ESP32)
      , _lineMutex(nullptr)
#endif
{
    memset(_lineBuf, 0, sizeof(_lineBuf));
}

void EfmLogStream::bindProtocol(EfmProtocol* proto) {
    _proto = proto;
#if defined(EFM_ARCH_ESP32)
    if (!_lineMutex) {
        _lineMutex = xSemaphoreCreateMutex();
    }
#endif
}

void EfmLogStream::flushLineUnlocked() {
    if (_linePos == 0 || !_proto) return;
    _proto->sendLogFrame(_level, EFM_CHAN_APP, (const uint8_t*)_lineBuf, _linePos);
    _linePos = 0;
}

size_t EfmLogStream::write(uint8_t c) {
#if defined(EFM_ARCH_ESP32)
    if (_lineMutex) xSemaphoreTake(_lineMutex, portMAX_DELAY);
#endif
    if (_linePos < sizeof(_lineBuf)) {
        _lineBuf[_linePos++] = (char)c;
    }
    if (c == '\n' || _linePos >= sizeof(_lineBuf)) {
        flushLineUnlocked();
    }
#if defined(EFM_ARCH_ESP32)
    if (_lineMutex) xSemaphoreGive(_lineMutex);
#endif
    return 1;
}

size_t EfmLogStream::write(const uint8_t* buffer, size_t size) {
    if (!buffer || size == 0) return 0;
#if defined(EFM_ARCH_ESP32)
    if (_lineMutex) xSemaphoreTake(_lineMutex, portMAX_DELAY);
#endif
    for (size_t i = 0; i < size; ++i) {
        char c = (char)buffer[i];
        if (_linePos < sizeof(_lineBuf)) {
            _lineBuf[_linePos++] = c;
        }
        if (c == '\n' || _linePos >= sizeof(_lineBuf)) {
            flushLineUnlocked();
        }
    }
#if defined(EFM_ARCH_ESP32)
    if (_lineMutex) xSemaphoreGive(_lineMutex);
#endif
    return size;
}

void EfmLogStream::flush() {
#if defined(EFM_ARCH_ESP32)
    if (_lineMutex) xSemaphoreTake(_lineMutex, portMAX_DELAY);
#endif
    flushLineUnlocked();
#if defined(EFM_ARCH_ESP32)
    if (_lineMutex) xSemaphoreGive(_lineMutex);
#endif
}

void EfmLogStream::logf(uint8_t level, const char* fmt, ...) {
    if (!_proto || !fmt) return;
    char buf[220];
    va_list args;
    va_start(args, fmt);
    int n = vsnprintf(buf, sizeof(buf), fmt, args);
    va_end(args);
    if (n <= 0) return;
    size_t len = (size_t)n < sizeof(buf) ? (size_t)n : sizeof(buf) - 1;
    _proto->sendLogFrame(level, EFM_CHAN_APP, (const uint8_t*)buf, len);
}

// =============================================================================
// ESP-IDF vprintf Hook (for captureEspLogs)
// =============================================================================
#if defined(EFM_ARCH_ESP32)
static EfmProtocol* g_espHookProto = nullptr;
static vprintf_like_t g_prevVprintf = nullptr;
static TaskHandle_t volatile g_inHookTask = nullptr;

static int efmEspLogVprintf(const char* fmt, va_list args) {
    TaskHandle_t cur = xTaskGetCurrentTaskHandle();
    if (!g_espHookProto || g_inHookTask == cur) {
        return 0;
    }
    g_inHookTask = cur;
    char buf[220];
    int n = vsnprintf(buf, sizeof(buf), fmt, args);
    if (n > 0) {
        size_t len = (size_t)n < sizeof(buf) ? (size_t)n : sizeof(buf) - 1;
        uint8_t lvl = EFM_LOG_INFO;
        if (buf[0] == 'E' && buf[1] == ' ') lvl = EFM_LOG_ERROR;
        else if (buf[0] == 'W' && buf[1] == ' ') lvl = EFM_LOG_WARN;
        else if (buf[0] == 'D' && buf[1] == ' ') lvl = EFM_LOG_DEBUG;
        g_espHookProto->sendLogFrame(lvl, EFM_CHAN_ESP_IDF, (const uint8_t*)buf, len);
    }
    g_inHookTask = nullptr;
    return n > 0 ? n : 0;
}
#endif

// =============================================================================
// EFMServer
// =============================================================================
EFMServer::EFMServer()
    : log(&_protocol),
      _protocol(_storage, _transports),
      _begun(false)
#if defined(EFM_ARCH_ESP32)
      , _taskHandle(nullptr), _taskStop(false)
#endif
{}

bool EFMServer::begin(Stream& transport, const EFMConfig& cfg) {
    efm_hal_init();

    EfmStorageConfig scfg;
    scfg.sdCs = cfg.sdCs;
    scfg.sdMosi = cfg.sdMosi;
    scfg.sdMiso = cfg.sdMiso;
    scfg.sdSck = cfg.sdSck;
    scfg.sdSpiFreq = cfg.sdSpiFreq;
    scfg.autoMountSd = cfg.autoMountSd;
    scfg.autoMountFlash = cfg.autoMountFlash;
    _storage.begin(scfg);

    _transports.begin(
        EFM_BOARD_NAME,
        _storage.isSdMounted(),
        _storage.isFlashMounted(),
        &transport,
        cfg.baudrate,
        cfg.enableWifi,
        cfg.enableBt,
        cfg.btName
    );
    _protocol.begin();
    log.bindProtocol(&_protocol);
    _begun = true;
    return _storage.isSdMounted() || _storage.isFlashMounted();
}

#if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040)
void EFMServer::attachSD(fs::FS& sdFs) {
    _storage.attachExternalSd(&sdFs);
}

void EFMServer::attachFlash(fs::FS& flashFs) {
    _storage.attachExternalFlash(&flashFs);
}
#endif

void EFMServer::setStorageLockCallbacks(EfmLockFn lockFn, EfmLockFn unlockFn, void* user) {
    _storage.setStorageLockCallbacks(lockFn, unlockFn, user);
}

#if defined(EFM_ARCH_ESP32)
void EFMServer::setStorageMutex(SemaphoreHandle_t mutex) {
    _storage.setStorageMutex(mutex);
}
#endif

void EFMServer::onFileChanged(EfmFileChangedFn cb, void* user) {
    _storage.setFileChangedCallback(cb, user);
}

void EFMServer::onConsoleInput(EfmConsoleInputFn cb, void* user) {
    _protocol.setConsoleInputCallback(cb, user);
}

void EFMServer::captureEspLogs(bool enable) {
#if defined(EFM_ARCH_ESP32)
    if (enable) {
        g_espHookProto = &_protocol;
        vprintf_like_t prev = esp_log_set_vprintf(efmEspLogVprintf);
        if (prev != efmEspLogVprintf) {
            g_prevVprintf = prev;
        }
    } else if (g_espHookProto) {
        g_espHookProto = nullptr;
        if (g_prevVprintf) {
            esp_log_set_vprintf(g_prevVprintf);
            g_prevVprintf = nullptr;
        }
    }
#else
    (void)enable;
#endif
}

void EFMServer::poll() {
    if (!_begun) return;
    _protocol.poll();
}

#if defined(EFM_ARCH_ESP32)
void EFMServer::taskEntry(void* arg) {
    EFMServer* srv = (EFMServer*)arg;
    while (!srv->_taskStop) {
        srv->poll();
        vTaskDelay(pdMS_TO_TICKS(1));
    }
    srv->_taskHandle = nullptr;
    vTaskDelete(nullptr);
}
#endif

bool EFMServer::startTask(int core, int priority, size_t stackSize) {
#if defined(EFM_ARCH_ESP32)
    if (!_begun) return false;
    if (_taskHandle != nullptr) return true;
    _taskStop = false;
    BaseType_t rc = xTaskCreatePinnedToCore(
        taskEntry, "efm_server", (uint32_t)stackSize, this, (UBaseType_t)priority, &_taskHandle, core
    );
    return (rc == pdPASS);
#else
    (void)core; (void)priority; (void)stackSize;
    return false;
#endif
}

void EFMServer::stopTask() {
#if defined(EFM_ARCH_ESP32)
    if (_taskHandle != nullptr) {
        _taskStop = true;
        uint32_t t0 = millis();
        while (_taskHandle != nullptr && (millis() - t0 < 1000)) {
            delay(5);
        }
    }
#endif
}
