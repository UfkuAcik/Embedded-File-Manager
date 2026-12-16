#include "efm_config.h"
#include "efm_zlib_soft.h"
#include <string.h>

#if EFM_ENABLE_COMPRESSION && (!defined(EFM_ARCH_ESP32) || !__has_include(<rom/miniz.h>))

namespace {

static uint32_t adler32_calc(const uint8_t* data, size_t len) {
    uint32_t s1 = 1;
    uint32_t s2 = 0;
    const uint32_t MOD = 65521U;
    size_t i = 0;
    while (i < len) {
        size_t blk = len - i;
        if (blk > 5552U) blk = 5552U;
        for (size_t j = 0; j < blk; ++j) {
            s1 += data[i + j];
            s2 += s1;
        }
        s1 %= MOD;
        s2 %= MOD;
        i += blk;
    }
    return (s2 << 16) | s1;
}

static uint16_t bit_reverse(uint16_t code, uint8_t bits) {
    uint16_t r = 0;
    for (uint8_t i = 0; i < bits; ++i) {
        r = (uint16_t)((r << 1) | (code & 1U));
        code >>= 1;
    }
    return r;
}

struct BitWriter {
    uint8_t* buf;
    size_t cap;
    size_t pos;
    uint32_t bitBuf;
    uint8_t bitCount;
    bool overflow;

    BitWriter(uint8_t* b, size_t c, size_t startPos)
        : buf(b), cap(c), pos(startPos), bitBuf(0), bitCount(0), overflow(false) {}

    void putBits(uint32_t val, uint8_t nbits) {
        if (overflow) return;
        bitBuf |= (val << bitCount);
        bitCount += nbits;
        while (bitCount >= 8) {
            if (pos >= cap) {
                overflow = true;
                return;
            }
            buf[pos++] = (uint8_t)(bitBuf & 0xFFU);
            bitBuf >>= 8;
            bitCount -= 8;
        }
    }

    void putCode(uint16_t msbCode, uint8_t nbits) {
        putBits(bit_reverse(msbCode, nbits), nbits);
    }

    void alignByte() {
        if (overflow) return;
        if (bitCount > 0) {
            if (pos >= cap) {
                overflow = true;
                return;
            }
            buf[pos++] = (uint8_t)(bitBuf & 0xFFU);
            bitBuf = 0;
            bitCount = 0;
        }
    }
};

struct BitReader {
    const uint8_t* buf;
    size_t len;
    size_t pos;
    uint32_t bitBuf;
    uint8_t bitCount;

    BitReader(const uint8_t* b, size_t l, size_t startPos)
        : buf(b), len(l), pos(startPos), bitBuf(0), bitCount(0) {}

    bool ensure(uint8_t nbits) {
        while (bitCount < nbits) {
            if (pos >= len) return false;
            bitBuf |= ((uint32_t)buf[pos++]) << bitCount;
            bitCount += 8;
        }
        return true;
    }

    bool readBits(uint8_t nbits, uint32_t& out) {
        if (nbits == 0) {
            out = 0;
            return true;
        }
        if (!ensure(nbits)) return false;
        out = bitBuf & ((1UL << nbits) - 1UL);
        bitBuf >>= nbits;
        bitCount -= nbits;
        return true;
    }

    void alignByte() {
        uint8_t drop = (uint8_t)(bitCount & 7U);
        bitBuf >>= drop;
        bitCount -= drop;
    }

    bool readAlignedBytes(uint8_t* dst, size_t n) {
        alignByte();
        while (n > 0 && bitCount >= 8) {
            *dst++ = (uint8_t)(bitBuf & 0xFFU);
            bitBuf >>= 8;
            bitCount -= 8;
            --n;
        }
        if (pos + n > len) return false;
        if (n > 0) {
            memcpy(dst, buf + pos, n);
            pos += n;
        }
        return true;
    }
};

struct HuffTree {
    uint16_t counts[16];
    uint16_t symbols[288];
    uint8_t maxLen;

    bool build(const uint8_t* lengths, size_t numSyms) {
        if (numSyms > 288) return false;
        memset(counts, 0, sizeof(counts));
        maxLen = 0;
        for (size_t i = 0; i < numSyms; ++i) {
            if (lengths[i] > 15) return false;
            ++counts[lengths[i]];
            if (lengths[i] > maxLen) maxLen = lengths[i];
        }
        if (counts[0] == numSyms) return true;

        int left = 1;
        for (int len = 1; len <= 15; ++len) {
            left <<= 1;
            left -= counts[len];
            if (left < 0) return false;
        }

        uint16_t offs[16];
        offs[0] = 0;
        offs[1] = 0;
        for (int len = 1; len < 15; ++len) {
            offs[len + 1] = (uint16_t)(offs[len] + counts[len]);
        }

        for (size_t sym = 0; sym < numSyms; ++sym) {
            uint8_t l = lengths[sym];
            if (l != 0) {
                symbols[offs[l]++] = (uint16_t)sym;
            }
        }
        return true;
    }

    bool decode(BitReader& br, uint16_t& outSym) const {
        int code = 0;
        int first = 0;
        int index = 0;
        for (int len = 1; len <= 15; ++len) {
            uint32_t bit = 0;
            if (!br.readBits(1, bit)) return false;
            code |= (int)bit;
            int count = (int)counts[len];
            if (code - count < first) {
                outSym = symbols[index + (code - first)];
                return true;
            }
            index += count;
            first += count;
            first <<= 1;
            code <<= 1;
        }
        return false;
    }
};

static void emit_fixed_lit(BitWriter& bw, uint16_t sym) {
    if (sym <= 143) {
        bw.putCode((uint16_t)(0x30U + sym), 8);
    } else if (sym <= 255) {
        bw.putCode((uint16_t)(0x190U + (sym - 144U)), 9);
    } else if (sym <= 279) {
        bw.putCode((uint16_t)(sym - 256U), 7);
    } else {
        bw.putCode((uint16_t)(0xC0U + (sym - 280U)), 8);
    }
}

static const uint16_t kLenBase[29] = {
    3, 4, 5, 6, 7, 8, 9, 10,
    11, 13, 15, 17, 19, 23, 27, 31,
    35, 43, 51, 59, 67, 83, 99, 115,
    131, 163, 195, 227, 258
};
static const uint8_t kLenExtra[29] = {
    0, 0, 0, 0, 0, 0, 0, 0,
    1, 1, 1, 1, 2, 2, 2, 2,
    3, 3, 3, 3, 4, 4, 4, 4,
    5, 5, 5, 5, 0
};
static const uint16_t kDistBase[30] = {
    1, 2, 3, 4, 5, 7, 9, 13,
    17, 25, 33, 49, 65, 97, 129, 193,
    257, 385, 513, 769, 1025, 1537, 2049, 3073,
    4097, 6145, 8193, 12289, 16385, 24577
};
static const uint8_t kDistExtra[30] = {
    0, 0, 0, 0, 1, 1, 2, 2,
    3, 3, 4, 4, 5, 5, 6, 6,
    7, 7, 8, 8, 9, 9, 10, 10,
    11, 11, 12, 12, 13, 13
};

static void emit_match(BitWriter& bw, uint16_t matchLen, uint16_t matchDist) {
    uint8_t lIdx = 28;
    for (uint8_t i = 0; i < 29; ++i) {
        if (i == 28 || matchLen < kLenBase[i + 1]) {
            lIdx = i;
            break;
        }
    }
    emit_fixed_lit(bw, (uint16_t)(257U + lIdx));
    if (kLenExtra[lIdx] > 0) {
        bw.putBits((uint32_t)(matchLen - kLenBase[lIdx]), kLenExtra[lIdx]);
    }

    uint8_t dIdx = 29;
    for (uint8_t i = 0; i < 30; ++i) {
        if (i == 29 || matchDist < kDistBase[i + 1]) {
            dIdx = i;
            break;
        }
    }
    bw.putCode(dIdx, 5);
    if (kDistExtra[dIdx] > 0) {
        bw.putBits((uint32_t)(matchDist - kDistBase[dIdx]), kDistExtra[dIdx]);
    }
}

}  // namespace

bool efm_zlib_soft_compress(const uint8_t* src, size_t srcLen, uint8_t* dst, size_t dstCap, size_t* outLen) {
    if (!src || !dst || !outLen || srcLen == 0 || dstCap < 8) return false;

    // zlib RFC 1950 header: CMF=0x78 (Deflate, 32K), FLG=0x01
    dst[0] = 0x78;
    dst[1] = 0x01;

    BitWriter bw(dst, dstCap, 2);
    bw.putBits(1, 1);  // BFINAL = 1
    bw.putBits(1, 2);  // BTYPE = 01 (fixed Huffman)

    uint16_t hashHead[2048];
    memset(hashHead, 0xFF, sizeof(hashHead));

    size_t pos = 0;
    while (pos < srcLen) {
        if (bw.overflow || bw.pos + 6 >= dstCap) {
            return false;
        }
        uint16_t bestLen = 0;
        uint16_t bestDist = 0;
        if (pos + 3 <= srcLen) {
            uint32_t h = (((uint32_t)src[pos] << 10) ^ ((uint32_t)src[pos + 1] << 5) ^ (uint32_t)src[pos + 2]) & 2047U;
            uint16_t cand = hashHead[h];
            hashHead[h] = (uint16_t)(pos & 0xFFFFU);
            if (cand != 0xFFFFU && pos > cand) {
                size_t realCand = pos - ((pos - cand) & 0xFFFFU);
                size_t dist = pos - realCand;
                if (dist >= 1 && dist <= 32768U && realCand < pos) {
                    size_t maxM = srcLen - pos;
                    if (maxM > 258U) maxM = 258U;
                    size_t m = 0;
                    while (m < maxM && src[realCand + m] == src[pos + m]) {
                        ++m;
                    }
                    if (m >= 3) {
                        bestLen = (uint16_t)m;
                        bestDist = (uint16_t)dist;
                    }
                }
            }
        }

        if (bestLen >= 3) {
            emit_match(bw, bestLen, bestDist);
            // Update hash entries for covered positions (truncated to fast stride on long runs)
            size_t stepEnd = pos + bestLen;
            if (bestLen <= 32) {
                for (size_t k = pos + 1; k + 3 <= srcLen && k < stepEnd; ++k) {
                    uint32_t h = (((uint32_t)src[k] << 10) ^ ((uint32_t)src[k + 1] << 5) ^ (uint32_t)src[k + 2]) & 2047U;
                    hashHead[h] = (uint16_t)(k & 0xFFFFU);
                }
            }
            pos = stepEnd;
        } else {
            emit_fixed_lit(bw, src[pos]);
            ++pos;
        }
    }

    emit_fixed_lit(bw, 256);  // End of block
    bw.alignByte();
    if (bw.overflow || bw.pos + 4 > dstCap) {
        return false;
    }

    uint32_t adl = adler32_calc(src, srcLen);
    dst[bw.pos++] = (uint8_t)((adl >> 24) & 0xFFU);
    dst[bw.pos++] = (uint8_t)((adl >> 16) & 0xFFU);
    dst[bw.pos++] = (uint8_t)((adl >> 8) & 0xFFU);
    dst[bw.pos++] = (uint8_t)(adl & 0xFFU);

    if (bw.pos >= srcLen) {
        return false;
    }
    *outLen = bw.pos;
    return true;
}

bool efm_zlib_soft_decompress(const uint8_t* src, size_t srcLen, uint8_t* dst, size_t dstCap, size_t* outLen) {
    if (!src || !dst || !outLen || srcLen < 6 || dstCap == 0) return false;

    uint8_t cmf = src[0];
    uint8_t flg = src[1];
    if ((cmf & 0x0FU) != 8U || (flg & 0x20U) != 0U) return false;
    if ((((uint16_t)cmf << 8) | flg) % 31U != 0U) return false;

    BitReader br(src, srcLen - 4, 2);
    size_t outPos = 0;

    static const uint8_t kClOrder[19] = {
        16, 17, 18, 0, 8, 7, 9, 6, 10, 5, 11, 4, 12, 3, 13, 2, 14, 1, 15
    };

    uint32_t bfinal = 0;
    do {
        uint32_t btype = 0;
        if (!br.readBits(1, bfinal) || !br.readBits(2, btype)) return false;

        if (btype == 0) {
            uint8_t hdr[4];
            if (!br.readAlignedBytes(hdr, 4)) return false;
            uint16_t blen = (uint16_t)hdr[0] | ((uint16_t)hdr[1] << 8);
            uint16_t nlen = (uint16_t)hdr[2] | ((uint16_t)hdr[3] << 8);
            if ((uint16_t)(blen ^ 0xFFFFU) != nlen) return false;
            if (outPos + blen > dstCap) return false;
            if (blen > 0 && !br.readAlignedBytes(dst + outPos, blen)) return false;
            outPos += blen;
        } else if (btype == 1 || btype == 2) {
            HuffTree litTree, distTree;
            if (btype == 1) {
                uint8_t litLens[288];
                uint8_t distLens[32];
                for (int i = 0; i <= 143; ++i) litLens[i] = 8;
                for (int i = 144; i <= 255; ++i) litLens[i] = 9;
                for (int i = 256; i <= 279; ++i) litLens[i] = 7;
                for (int i = 280; i <= 287; ++i) litLens[i] = 8;
                for (int i = 0; i < 32; ++i) distLens[i] = 5;
                if (!litTree.build(litLens, 288) || !distTree.build(distLens, 32)) return false;
            } else {
                uint32_t hlitRaw = 0, hdistRaw = 0, hclenRaw = 0;
                if (!br.readBits(5, hlitRaw) || !br.readBits(5, hdistRaw) || !br.readBits(4, hclenRaw)) return false;
                size_t hlit = (size_t)hlitRaw + 257U;
                size_t hdist = (size_t)hdistRaw + 1U;
                size_t hclen = (size_t)hclenRaw + 4U;
                if (hlit > 286U || hdist > 30U || hclen > 19U) return false;

                uint8_t clLens[19];
                memset(clLens, 0, sizeof(clLens));
                for (size_t i = 0; i < hclen; ++i) {
                    uint32_t v = 0;
                    if (!br.readBits(3, v)) return false;
                    clLens[kClOrder[i]] = (uint8_t)v;
                }
                HuffTree clTree;
                if (!clTree.build(clLens, 19)) return false;

                uint8_t allLens[286 + 30];
                memset(allLens, 0, sizeof(allLens));
                size_t totalLens = hlit + hdist;
                size_t idx = 0;
                while (idx < totalLens) {
                    uint16_t sym = 0;
                    if (!clTree.decode(br, sym)) return false;
                    if (sym < 16) {
                        allLens[idx++] = (uint8_t)sym;
                    } else {
                        uint32_t rep = 0;
                        uint8_t fillVal = 0;
                        if (sym == 16) {
                            if (idx == 0 || !br.readBits(2, rep)) return false;
                            rep += 3;
                            fillVal = allLens[idx - 1];
                        } else if (sym == 17) {
                            if (!br.readBits(3, rep)) return false;
                            rep += 3;
                        } else if (sym == 18) {
                            if (!br.readBits(7, rep)) return false;
                            rep += 11;
                        } else {
                            return false;
                        }
                        if (idx + rep > totalLens) return false;
                        for (uint32_t r = 0; r < rep; ++r) {
                            allLens[idx++] = fillVal;
                        }
                    }
                }
                if (!litTree.build(allLens, hlit) || !distTree.build(allLens + hlit, hdist)) return false;
            }

            while (true) {
                uint16_t sym = 0;
                if (!litTree.decode(br, sym)) return false;
                if (sym < 256U) {
                    if (outPos >= dstCap) return false;
                    dst[outPos++] = (uint8_t)sym;
                } else if (sym == 256U) {
                    break;
                } else if (sym <= 285U) {
                    uint8_t lIdx = (uint8_t)(sym - 257U);
                    uint32_t extra = 0;
                    if (kLenExtra[lIdx] > 0 && !br.readBits(kLenExtra[lIdx], extra)) return false;
                    size_t matchLen = (size_t)kLenBase[lIdx] + (size_t)extra;

                    uint16_t dSym = 0;
                    if (!distTree.decode(br, dSym) || dSym >= 30U) return false;
                    uint32_t dExtra = 0;
                    if (kDistExtra[dSym] > 0 && !br.readBits(kDistExtra[dSym], dExtra)) return false;
                    size_t dist = (size_t)kDistBase[dSym] + (size_t)dExtra;
                    if (dist == 0 || dist > outPos || outPos + matchLen > dstCap) return false;

                    for (size_t k = 0; k < matchLen; ++k) {
                        dst[outPos] = dst[outPos - dist];
                        ++outPos;
                    }
                } else {
                    return false;
                }
            }
        } else {
            return false;
        }
    } while (!bfinal);

    const uint8_t* adlPtr = src + (srcLen - 4);
    uint32_t expectedAdler = ((uint32_t)adlPtr[0] << 24)
                           | ((uint32_t)adlPtr[1] << 16)
                           | ((uint32_t)adlPtr[2] << 8)
                           | (uint32_t)adlPtr[3];
    if (adler32_calc(dst, outPos) != expectedAdler) {
        return false;
    }
    *outLen = outPos;
    return true;
}

#endif
