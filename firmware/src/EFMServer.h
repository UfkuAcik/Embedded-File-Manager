#pragma once

#include "efm_config.h"
#include "efm_hal.h"
#include "efm_storage.h"
#include "efm_transport.h"
#include "efm_protocol.h"
#include <Print.h>

#if defined(EFM_ARCH_ESP32)
  #include <freertos/FreeRTOS.h>
  #include <freertos/task.h>
  #include <freertos/semphr.h>
#endif

struct EFMConfig {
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
    uint32_t baudrate = EFM_UART_BAUD;
    bool autoMountSd = true;
    bool autoMountFlash = true;
    bool enableWifi = true;
    bool enableBt = true;
    const char* btName = EFM_BT_NAME;
};

class EfmLogStream : public Print {
public:
    explicit EfmLogStream(EfmProtocol* proto = nullptr);
    void bindProtocol(EfmProtocol* proto);
    void setLevel(uint8_t level) { _level = level; }

    size_t write(uint8_t c) override;
    size_t write(const uint8_t* buffer, size_t size) override;
    void flush() override;

    void logf(uint8_t level, const char* fmt, ...);

private:
    EfmProtocol* _proto;
    uint8_t _level;
    char _lineBuf[208];
    size_t _linePos;
#if defined(EFM_ARCH_ESP32)
    SemaphoreHandle_t _lineMutex;
#endif
    void flushLineUnlocked();
};

class EFMServer {
public:
    EFMServer();

    EfmLogStream log;

    bool begin(Stream& transport = Serial, const EFMConfig& cfg = EFMConfig());

#if defined(EFM_ARCH_ESP32) || defined(EFM_ARCH_RP2040)
    void attachSD(fs::FS& sdFs);
    void attachFlash(fs::FS& flashFs);
#endif

    void setStorageLockCallbacks(EfmLockFn lockFn, EfmLockFn unlockFn, void* user = nullptr);
#if defined(EFM_ARCH_ESP32)
    void setStorageMutex(SemaphoreHandle_t mutex);
#endif

    void onFileChanged(EfmFileChangedFn cb, void* user = nullptr);
    void onConsoleInput(EfmConsoleInputFn cb, void* user = nullptr);
    void captureEspLogs(bool enable);

    void poll();
    bool startTask(int core = 0, int priority = 1, size_t stackSize = 8192);
    void stopTask();

    bool isSdMounted() const { return _storage.isSdMounted(); }
    bool isFlashMounted() const { return _storage.isFlashMounted(); }

    EfmStorage& storage() { return _storage; }
    EfmProtocol& protocol() { return _protocol; }

private:
    EfmStorage _storage;
    EfmTransportManager _transports;
    EfmProtocol _protocol;
    bool _begun;
#if defined(EFM_ARCH_ESP32)
    TaskHandle_t _taskHandle;
    volatile bool _taskStop;
    static void taskEntry(void* arg);
#endif
};
