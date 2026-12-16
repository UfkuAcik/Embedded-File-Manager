#pragma once

#include <stddef.h>
#include <stdint.h>

// Portable RFC 1950 (zlib) + RFC 1951 (deflate/inflate) software codec
// for non-ESP32 targets (e.g., Raspberry Pi Pico 2 W / RP2350).

bool efm_zlib_soft_compress(const uint8_t* src, size_t srcLen, uint8_t* dst, size_t dstCap, size_t* outLen);
bool efm_zlib_soft_decompress(const uint8_t* src, size_t srcLen, uint8_t* dst, size_t dstCap, size_t* outLen);
