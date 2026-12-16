#include <EmbeddedFileManager.h>

EFMServer efm;

#if defined(EFM_ARCH_ESP32)
static SemaphoreHandle_t g_sdMutex = nullptr;
#endif
static volatile uint32_t g_tickCount = 0;

static void onFileChangedCb(const char* fullPath, EfmFileEvent event, void* user) {
    (void)user;
    efm.log.logf(
        EFM_LOG_INFO,
        "[HOT-RELOAD] File changed: %s (event=%u)\n",
        fullPath ? fullPath : "<null>",
        (unsigned)event
    );
}

static void onConsoleInputCb(const char* line, void* user) {
    (void)user;
    if (!line) return;

    while (*line == ' ' || *line == '\t') ++line;
    if (*line == '\0') return;

    if (strcmp(line, "status") == 0) {
        efm.log.logf(
            EFM_LOG_INFO,
            "[CONSOLE] status ok sd=%d flash=%d tick=%lu heap=%lu psram=%lu\n",
            efm.isSdMounted() ? 1 : 0,
            efm.isFlashMounted() ? 1 : 0,
            (unsigned long)g_tickCount,
            (unsigned long)efm_hal_heap_free(),
            (unsigned long)efm_hal_psram_free()
        );
    } else if (strcmp(line, "ping") == 0) {
        efm.log.logf(EFM_LOG_INFO, "[CONSOLE] pong\n");
    } else if (strcmp(line, "help") == 0) {
        efm.log.logf(EFM_LOG_INFO, "[CONSOLE] commands: status, ping, help, echo <text>\n");
    } else if (strncmp(line, "echo ", 5) == 0) {
        efm.log.logf(EFM_LOG_INFO, "[CONSOLE] echo: %s\n", line + 5);
    } else {
        efm.log.logf(EFM_LOG_WARN, "[CONSOLE] unknown cmd: %s\n", line);
    }
}

void setup() {
    EFMConfig cfg;

#if defined(EFM_ARCH_ESP32)
    g_sdMutex = xSemaphoreCreateMutex();
    if (g_sdMutex) {
        efm.setStorageMutex(g_sdMutex);
    }
#endif

    efm.begin(Serial, cfg);
    efm.onFileChanged(onFileChangedCb, nullptr);
    efm.onConsoleInput(onConsoleInputCb, nullptr);

#if defined(EFM_ARCH_ESP32)
    efm.captureEspLogs(true);
    efm.startTask(0, 1, 8192);
#endif

    efm.log.logf(
        EFM_LOG_SYSTEM,
        "[APP] EmbeddedAppWithLogs booted (FW %s, board=%s)\n",
        EFM_FW_VERSION,
        EFM_BOARD_NAME
    );
    if (efm.isSdMounted()) {
        efm.log.logf(
            EFM_LOG_INFO,
            "[APP] SD mounted: %s %s @ %lu Hz | Flash: %s\n",
            efm.storage().sdCardTypeStr(),
            efm.storage().sdFsTypeStr(),
            (unsigned long)efm.storage().sdSpiHz(),
            efm.storage().flashFsTypeStr()
        );
    } else {
#if EFM_SD_HAS_CUSTOM_PINS
        efm.log.logf(
            EFM_LOG_WARN,
            "[APP] SD mount FAILED (CS=%d MOSI=%d MISO=%d SCK=%d) | Flash: %s\n",
            (int)EFM_SD_CS,
            (int)EFM_SD_MOSI,
            (int)EFM_SD_MISO,
            (int)EFM_SD_SCK,
            efm.storage().flashFsTypeStr()
        );
#else
        efm.log.logf(
            EFM_LOG_WARN,
            "[APP] SD mount FAILED (CS=%d, default SPI) | Flash: %s\n",
            (int)EFM_SD_CS,
            efm.storage().flashFsTypeStr()
        );
#endif
    }
}

void loop() {
#if !defined(EFM_ARCH_ESP32)
    efm.poll();
    static uint32_t lastMs = 0;
    uint32_t now = millis();
    if ((uint32_t)(now - lastMs) >= 1000UL) {
        lastMs = now;
        ++g_tickCount;
        efm.log.logf(
            EFM_LOG_INFO,
            "[APP] tick=%lu heap=%lu psram=%lu sd=%d flash=%d\n",
            (unsigned long)g_tickCount,
            (unsigned long)efm_hal_heap_free(),
            (unsigned long)efm_hal_psram_free(),
            efm.isSdMounted() ? 1 : 0,
            efm.isFlashMounted() ? 1 : 0
        );
    }
#else
    delay(1000);
    ++g_tickCount;

    // Exercise shared storage mutex briefly to confirm lock safety under concurrent transfers
    if (g_sdMutex && xSemaphoreTake(g_sdMutex, pdMS_TO_TICKS(5)) == pdTRUE) {
        xSemaphoreGive(g_sdMutex);
    }

    efm.log.logf(
        EFM_LOG_INFO,
        "[APP] tick=%lu heap=%lu psram=%lu sd=%d flash=%d\n",
        (unsigned long)g_tickCount,
        (unsigned long)efm_hal_heap_free(),
        (unsigned long)efm_hal_psram_free(),
        efm.isSdMounted() ? 1 : 0,
        efm.isFlashMounted() ? 1 : 0
    );
#endif
}
