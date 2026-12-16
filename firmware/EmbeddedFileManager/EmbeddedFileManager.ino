#include <EmbeddedFileManager.h>

#if defined(EFM_PIO_SKETCH_APP_WITH_LOGS)
  #include "../examples/EmbeddedAppWithLogs/EmbeddedAppWithLogs.ino"
#else
EFMServer efm;

void setup() {
    EFMConfig cfg;
    efm.begin(Serial, cfg);
#if defined(EFM_ARCH_ESP32)
    efm.startTask(0, 1, 8192);
#endif
}

void loop() {
#if !defined(EFM_ARCH_ESP32)
    efm.poll();
#else
    delay(1000);
#endif
}
#endif
