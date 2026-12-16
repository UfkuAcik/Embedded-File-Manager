#include "efm_sd_backends.h"

#if EFM_SD_BACKEND_SDFAT_EXFAT && __has_include(<SdFat.h>)
  #include <SdFat.h>
  #define EFM_HAS_SDFAT_HEADER 1
#else
  #define EFM_HAS_SDFAT_HEADER 0
#endif

const char* efm_sd_backend_name() {
#if EFM_SD_BACKEND_SD_MMC_4BIT
    return "SD_MMC-4bit";
#elif EFM_SD_BACKEND_SD_MMC_1BIT
    return "SD_MMC-1bit";
#elif EFM_SD_BACKEND_SDFAT_EXFAT
    return "SdFat-exFAT";
#else
    return "SPI";
#endif
}

bool efm_sd_has_mmc_backend() {
#if defined(EFM_ARCH_ESP32) && (EFM_SD_BACKEND_SD_MMC_1BIT || EFM_SD_BACKEND_SD_MMC_4BIT)
    return true;
#else
    return false;
#endif
}

bool efm_sd_has_exfat_backend() {
#if EFM_SD_BACKEND_SDFAT_EXFAT && EFM_HAS_SDFAT_HEADER
    return true;
#else
    return false;
#endif
}
