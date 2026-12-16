#pragma once

#include "efm_config.h"

// Optional alternative SD backend helpers (SPI default, SD_MMC 1/4-bit, SdFat exFAT)
const char* efm_sd_backend_name();
bool efm_sd_has_mmc_backend();
bool efm_sd_has_exfat_backend();
