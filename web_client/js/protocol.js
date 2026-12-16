/**
 * Embedded File Manager Binary Protocol v2 (ES Module for Browser & Node.js)
 * Compatible bit-for-bit with firmware/src/efm_protocol.cpp and python/efm_core/protocol.py.
 */

export const FRAME_MAGIC_0 = 0xef;
export const FRAME_MAGIC_1 = 0x4d;
export const PROTO_VER_MAJOR = 2;

export const FLAG_IS_NACK = 0x01;
export const FLAG_IS_ACK = 0x02;
export const FLAG_HAS_MORE = 0x04;
export const FLAG_COMPRESSED = 0x08;

export const CmdId = Object.freeze({
  HELLO: 0x01,
  PING: 0x02,
  SET_TIME: 0x03,
  ABORT: 0x04,

  LIST_DRIVES: 0x10,
  DISK_INFO: 0x11,
  LIST_DIR: 0x12,
  MKDIR: 0x13,
  DELETE: 0x14,
  RENAME_MOVE: 0x15,
  COPY: 0x16,

  UPLOAD_START: 0x20,
  UPLOAD_DATA: 0x21,
  UPLOAD_FINISH: 0x22,
  DOWNLOAD_START: 0x23,
  DOWNLOAD_DATA: 0x24,
  DELTA_HASHES: 0x25,
  DELTA_PATCH_START: 0x26,
  DELTA_PATCH_OP: 0x27,
  DELTA_PATCH_FINISH: 0x28,

  SEARCH: 0x30,
  HASH: 0x31,
  READ_TAIL: 0x32,

  OTA_FLASH: 0x40,
  DIAG_INFO: 0x41,
  UNMOUNT: 0x43,
  REMOUNT: 0x44,

  LOG_TEXT: 0x50,
  CONSOLE_IN: 0x51,

  PROGRESS: 0x7e,
});

export const ErrCode = Object.freeze({
  OK: 0x00,
  UNKNOWN_CMD: 0x01,
  INVALID_ARGS: 0x02,
  BAD_CRC: 0x03,
  NOT_FOUND: 0x04,
  ALREADY_EXISTS: 0x05,
  NOT_DIR: 0x06,
  IS_DIR: 0x07,
  NO_SPACE: 0x08,
  IO: 0x09,
  NOT_MOUNTED: 0x0a,
  UNSUPPORTED: 0x0b,
  ABORTED: 0x0c,
  BUSY: 0x0d,
  OTA_FAILED: 0x0e,
  PERMISSION: 0x0f,
});

export const CapFlag = Object.freeze({
  PSRAM: 1 << 0,
  DUAL_CORE: 1 << 1,
  COMPRESSION: 1 << 2,
  WIFI: 1 << 3,
  BT_SPP: 1 << 4,
  BLE: 1 << 5,
  LITTLEFS: 1 << 6,
  SPIFFS: 1 << 7,
  OTA: 1 << 8,
  SHA256: 1 << 9,
  RTC: 1 << 10,
  NATIVE_USB: 1 << 11,
  STREAM_MUX: 1 << 12,
  ATOMIC_UPLOAD: 1 << 13,
  DELTA_SYNC: 1 << 16,
  SD_MMC: 1 << 21,
  EXFAT: 1 << 22,
});

const textEncoder = new TextEncoder();
const textDecoder = new TextDecoder("utf-8", { fatal: false });

const CRC_TABLE = (() => {
  const t = new Uint32Array(256);
  for (let i = 0; i < 256; i++) {
    let c = i;
    for (let k = 0; k < 8; k++) {
      c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    }
    t[i] = c >>> 0;
  }
  return t;
})();

export function crc32Ieee(bytes) {
  let c = 0xffffffff;
  for (let i = 0; i < bytes.length; i++) {
    c = CRC_TABLE[(c ^ bytes[i]) & 0xff] ^ (c >>> 8);
  }
  return (c ^ 0xffffffff) >>> 0;
}

export function concatBytes(...arrays) {
  let total = 0;
  for (const a of arrays) total += a.length;
  const out = new Uint8Array(total);
  let off = 0;
  for (const a of arrays) {
    out.set(a, off);
    off += a.length;
  }
  return out;
}

export function packStr16(str) {
  const raw = textEncoder.encode(str);
  const out = new Uint8Array(2 + raw.length);
  out[0] = raw.length & 0xff;
  out[1] = (raw.length >> 8) & 0xff;
  out.set(raw, 2);
  return out;
}

export function unpackStr16(buf, pos) {
  if (pos + 2 > buf.length) throw new Error("Truncated str16 length");
  const n = buf[pos] | (buf[pos + 1] << 8);
  pos += 2;
  if (pos + n > buf.length) throw new Error("Truncated str16 body");
  return [textDecoder.decode(buf.subarray(pos, pos + n)), pos + n];
}

export function readU64LE(buf, pos) {
  let lo =
    buf[pos] |
    (buf[pos + 1] << 8) |
    (buf[pos + 2] << 16) |
    ((buf[pos + 3] << 24) >>> 0);
  lo = lo >>> 0;
  let hi =
    buf[pos + 4] |
    (buf[pos + 5] << 8) |
    (buf[pos + 6] << 16) |
    ((buf[pos + 7] << 24) >>> 0);
  hi = hi >>> 0;
  return hi * 0x100000000 + lo;
}

export function writeU64LE(buf, pos, val) {
  const big = BigInt(val);
  const dv = new DataView(buf.buffer, buf.byteOffset + pos, 8);
  dv.setBigUint64(0, big, true);
}

async function readAllStream(stream) {
  const reader = stream.getReader();
  const chunks = [];
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    if (value) chunks.push(value);
  }
  return concatBytes(...chunks);
}

export async function zlibCompress(data) {
  if (typeof CompressionStream === "undefined") return null;
  try {
    const cs = new CompressionStream("deflate");
    const writer = cs.writable.getWriter();
    await writer.write(data);
    await writer.close();
    return await readAllStream(cs.readable);
  } catch {
    return null;
  }
}

export async function zlibDecompress(data) {
  if (typeof DecompressionStream === "undefined") {
    throw new Error("DecompressionStream('deflate') unavailable");
  }
  const ds = new DecompressionStream("deflate");
  const writer = ds.writable.getWriter();
  await writer.write(data);
  await writer.close();
  return await readAllStream(ds.readable);
}

export async function encodeFrame(
  cmd,
  seq,
  payload = new Uint8Array(0),
  {
    flags = 0,
    compress = false,
    minCompressLen = 64,
  } = {}
) {
  let body = payload;
  let compUsed = false;
  if (compress && payload.length >= minCompressLen) {
    const comp = await zlibCompress(payload);
    if (comp && comp.length < payload.length) {
      body = comp;
      compUsed = true;
    }
  }

  const baseFlags = (flags & 0x0f) | (compUsed ? FLAG_COMPRESSED : 0);
  const wireFlags = (PROTO_VER_MAJOR << 4) | baseFlags;
  const wireLen = body.length;

  const hdr = new Uint8Array(8);
  hdr[0] = FRAME_MAGIC_0;
  hdr[1] = FRAME_MAGIC_1;
  hdr[2] = wireFlags;
  hdr[3] = cmd & 0xff;
  hdr[4] = seq & 0xff;
  hdr[5] = (seq >> 8) & 0xff;
  hdr[6] = wireLen & 0xff;
  hdr[7] = (wireLen >> 8) & 0xff;

  const crcInput = concatBytes(hdr.subarray(2), body);
  const crc = crc32Ieee(crcInput);
  const crcBytes = new Uint8Array(4);
  new DataView(crcBytes.buffer).setUint32(0, crc, true);
  return concatBytes(hdr, body, crcBytes);
}

export function parseNackPayload(payload) {
  if (!payload || payload.length === 0) return [ErrCode.IO, "Unknown error"];
  const code = payload[0];
  let msg = "";
  if (payload.length >= 3) {
    try {
      [msg] = unpackStr16(payload, 1);
    } catch {
      msg = "";
    }
  }
  return [code, msg];
}

export class FrameStreamParser {
  constructor(maxPayload = 65535, onRawBytes = null) {
    this._buf = new Uint8Array(0);
    this.maxPayload = maxPayload;
    this.onRawBytes = onRawBytes;
  }

  feed(chunk) {
    if (chunk && chunk.length > 0) {
      this._buf = concatBytes(this._buf, chunk);
    }
  }

  clear() {
    this._buf = new Uint8Array(0);
  }

  async popFrame() {
    while (true) {
      let magicIdx = -1;
      for (let i = 0; i + 1 < this._buf.length; i++) {
        if (this._buf[i] === FRAME_MAGIC_0 && this._buf[i + 1] === FRAME_MAGIC_1) {
          magicIdx = i;
          break;
        }
      }

      if (magicIdx < 0) {
        if (this._buf.length > 0 && this._buf[this._buf.length - 1] === FRAME_MAGIC_0) {
          if (this._buf.length > 1) {
            if (this.onRawBytes) this.onRawBytes(this._buf.subarray(0, this._buf.length - 1));
            this._buf = this._buf.subarray(this._buf.length - 1);
          }
        } else {
          if (this._buf.length > 0 && this.onRawBytes) this.onRawBytes(this._buf);
          this._buf = new Uint8Array(0);
        }
        return null;
      }

      if (magicIdx > 0) {
        if (this.onRawBytes) this.onRawBytes(this._buf.subarray(0, magicIdx));
        this._buf = this._buf.subarray(magicIdx);
      }

      if (this._buf.length < 8) return null;

      const vf = this._buf[2];
      const cmd = this._buf[3];
      const seq = this._buf[4] | (this._buf[5] << 8);
      const plen = this._buf[6] | (this._buf[7] << 8);
      const ver = (vf >> 4) & 0x0f;
      const flags = vf & 0x0f;

      if (ver !== PROTO_VER_MAJOR || plen > this.maxPayload) {
        this._buf = this._buf.subarray(1);
        continue;
      }

      const totalLen = 8 + plen + 4;
      if (this._buf.length < totalLen) return null;

      const frameBytes = this._buf.slice(0, totalLen);
      this._buf = this._buf.subarray(totalLen);

      const crcRx = new DataView(frameBytes.buffer, 8 + plen, 4).getUint32(0, true);
      const crcCalc = crc32Ieee(frameBytes.subarray(2, 8 + plen));
      if (crcRx !== crcCalc) {
        throw new Error(`CRC mismatch: rx=0x${crcRx.toString(16)} calc=0x${crcCalc.toString(16)}`);
      }

      const rawPayload = frameBytes.slice(8, 8 + plen);
      const wasCompressed = Boolean(flags & FLAG_COMPRESSED);
      const payload = wasCompressed ? await zlibDecompress(rawPayload) : rawPayload;

      return {
        cmd,
        seq,
        flags,
        payload,
        wasCompressed,
        isAck: Boolean(flags & FLAG_IS_ACK),
        isNack: Boolean(flags & FLAG_IS_NACK),
        hasMore: Boolean(flags & FLAG_HAS_MORE),
      };
    }
  }
}

export class EfmWebClient {
  constructor(transport) {
    this.transport = transport;
    this.caps = null;
    this._seq = 1;
    this._rawBuf = new Uint8Array(0);
    this._parser = new FrameStreamParser(65535, (b) => this._handleRawBytes(b));
    this._rpcQueue = [];
    this._waiters = [];
    this._rxPumpActive = false;

    this.onLog = null;
    this.onDisconnect = null;
  }

  _nextSeq() {
    const s = this._seq;
    this._seq = (this._seq + 1) & 0xffff;
    if (this._seq === 0) this._seq = 1;
    return s;
  }

  _handleRawBytes(chunk) {
    this._rawBuf = concatBytes(this._rawBuf, chunk);
    while (true) {
      const nl = this._rawBuf.indexOf(10);
      if (nl >= 0) {
        const line = textDecoder.decode(this._rawBuf.subarray(0, nl)).replace(/\r$/, "");
        this._rawBuf = this._rawBuf.subarray(nl + 1);
        if (line && this.onLog) this.onLog({ text: line, level: 0, channel: 2 });
      } else {
        break;
      }
    }
  }

  _handleLogFrame(fr) {
    if (fr.payload.length < 2) return;
    const level = fr.payload[0];
    const channel = fr.payload[1];
    const text = textDecoder.decode(fr.payload.subarray(2)).replace(/[\r\n]+$/, "");
    if (text && this.onLog) this.onLog({ text, level, channel });
  }

  _pushRpc(item) {
    if (this._waiters.length > 0) {
      const w = this._waiters.shift();
      w(item);
    } else {
      this._rpcQueue.push(item);
    }
  }

  async _nextRpcFrame(timeoutMs = 5000) {
    if (this._rpcQueue.length > 0) {
      const it = this._rpcQueue.shift();
      if (it instanceof Error) throw it;
      return it;
    }
    return await new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        const idx = this._waiters.indexOf(handler);
        if (idx >= 0) this._waiters.splice(idx, 1);
        reject(new Error("Timed out waiting for response frame"));
      }, timeoutMs);
      const handler = (it) => {
        clearTimeout(timer);
        if (it instanceof Error) reject(it);
        else resolve(it);
      };
      this._waiters.push(handler);
    });
  }

  async feedIncomingBytes(chunk) {
    this._parser.feed(chunk);
    while (true) {
      let fr;
      try {
        fr = await this._parser.popFrame();
      } catch (err) {
        this._pushRpc(err instanceof Error ? err : new Error(String(err)));
        continue;
      }
      if (!fr) break;
      if (fr.cmd === CmdId.LOG_TEXT) {
        this._handleLogFrame(fr);
      } else {
        this._pushRpc(fr);
      }
    }
  }

  async _send(cmd, seq, payload = new Uint8Array(0), { flags = 0, compress = false } = {}) {
    const useComp = compress && this.caps && (this.caps.caps & CapFlag.COMPRESSION);
    const wire = await encodeFrame(cmd, seq, payload, {
      flags,
      compress: Boolean(useComp),
    });
    await this.transport.write(wire);
  }

  async _waitCmd(expectedCmd, timeoutMs = 6000, allowMulti = false, onProgress = null) {
    const out = [];
    while (true) {
      const fr = await this._nextRpcFrame(timeoutMs);
      if (fr.cmd === CmdId.PROGRESS && fr.isAck) {
        if (onProgress && fr.payload.length >= 16) {
          onProgress(readU64LE(fr.payload, 0), readU64LE(fr.payload, 8));
        }
        continue;
      }
      if (fr.cmd !== expectedCmd) continue;
      if (fr.isNack) {
        const [code, msg] = parseNackPayload(fr.payload);
        throw new Error(`Device NACK 0x${code.toString(16)}: ${msg}`);
      }
      out.push(fr);
      if (allowMulti && fr.hasMore) continue;
      return out;
    }
  }

  async connect() {
    this._parser.clear();
    await this.transport.open((chunk) => {
      void this.feedIncomingBytes(chunk);
    }, () => {
      if (this.onDisconnect) this.onDisconnect();
    });

    const seq = this._nextSeq();
    const hp = new Uint8Array([2, 6, 0, 0, 0]);
    await this._send(CmdId.HELLO, seq, hp);
    const fr = (await this._waitCmd(CmdId.HELLO, 4000))[0];
    const p = fr.payload;
    const dv = new DataView(p.buffer, p.byteOffset, p.byteLength);
    let pos = 0;
    const protoMajor = p[pos++];
    const protoMinor = p[pos++];
    const maxPayload = dv.getUint16(pos, true); pos += 2;
    const windowSize = p[pos++];
    const caps = dv.getUint32(pos, true); pos += 4;
    let boardName, fwVersion;
    [boardName, pos] = unpackStr16(p, pos);
    [fwVersion, pos] = unpackStr16(p, pos);
    const drvCount = p[pos++];
    const drives = [];
    for (let i = 0; i < drvCount; i++) {
      let dn;
      [dn, pos] = unpackStr16(p, pos);
      drives.push(dn);
    }
    this._parser.maxPayload = Math.max(maxPayload, 1024);
    this.caps = { protoMajor, protoMinor, maxPayload, windowSize, caps, boardName, fwVersion, drives };
    return this.caps;
  }

  async close() {
    await this.transport.close();
  }

  async listDir(path) {
    const seq = this._nextSeq();
    await this._send(CmdId.LIST_DIR, seq, packStr16(path));
    const frames = await this._waitCmd(CmdId.LIST_DIR, 10000, true);
    const entries = [];
    for (const fr of frames) {
      const p = fr.payload;
      const dv = new DataView(p.buffer, p.byteOffset, p.byteLength);
      const cnt = dv.getUint16(0, true);
      let pos = 2;
      for (let i = 0; i < cnt; i++) {
        let name;
        [name, pos] = unpackStr16(p, pos);
        const isDir = p[pos++] !== 0;
        const size = readU64LE(p, pos); pos += 8;
        pos += 8; // mtime
        entries.push({ name, isDir, size });
      }
    }
    return entries;
  }

  async mkdir(path) {
    const seq = this._nextSeq();
    await this._send(CmdId.MKDIR, seq, concatBytes(packStr16(path), new Uint8Array([1])));
    await this._waitCmd(CmdId.MKDIR, 6000);
  }

  async deletePath(path) {
    const seq = this._nextSeq();
    await this._send(CmdId.DELETE, seq, concatBytes(packStr16(path), new Uint8Array([1])));
    await this._waitCmd(CmdId.DELETE, 30000);
  }

  async renameMove(src, dst) {
    const seq = this._nextSeq();
    await this._send(CmdId.RENAME_MOVE, seq, concatBytes(packStr16(src), packStr16(dst)));
    await this._waitCmd(CmdId.RENAME_MOVE, 15000);
  }

  async uploadBytes(remotePath, dataBytes, onProgress = null, atomic = true) {
    const startP = new Uint8Array(17);
    writeU64LE(startP, 0, dataBytes.length);
    writeU64LE(startP, 8, 0);
    startP[16] = 0x01 | (atomic ? 0x04 : 0x00);
    const sseq = this._nextSeq();
    await this._send(CmdId.UPLOAD_START, sseq, concatBytes(packStr16(remotePath), startP));
    const sr = (await this._waitCmd(CmdId.UPLOAD_START, 10000))[0].payload;
    const chunkSize = new DataView(sr.buffer, sr.byteOffset, sr.byteLength).getUint16(8, true) || 2048;

    let off = 0;
    while (off < dataBytes.length) {
      const piece = dataBytes.subarray(off, Math.min(dataBytes.length, off + chunkSize));
      const hdr = new Uint8Array(8);
      writeU64LE(hdr, 0, off);
      const dseq = this._nextSeq();
      await this._send(CmdId.UPLOAD_DATA, dseq, concatBytes(hdr, piece), { compress: true });
      await this._waitCmd(CmdId.UPLOAD_DATA, 10000);
      off += piece.length;
      if (onProgress) onProgress(off, dataBytes.length);
    }

    const finP = new Uint8Array(13);
    writeU64LE(finP, 0, dataBytes.length);
    finP[8] = 1;
    new DataView(finP.buffer).setUint32(9, crc32Ieee(dataBytes), true);
    const fseq = this._nextSeq();
    await this._send(CmdId.UPLOAD_FINISH, fseq, finP);
    await this._waitCmd(CmdId.UPLOAD_FINISH, 15000);
    if (onProgress) onProgress(dataBytes.length, dataBytes.length);
  }

  async downloadBytes(remotePath, onProgress = null) {
    const p = new Uint8Array(9);
    writeU64LE(p, 0, 0);
    p[8] = 0x01;
    const sseq = this._nextSeq();
    await this._send(CmdId.DOWNLOAD_START, sseq, concatBytes(packStr16(remotePath), p));
    const startFr = (await this._waitCmd(CmdId.DOWNLOAD_START, 10000))[0];
    const total = readU64LE(startFr.payload, 0);

    const out = new Uint8Array(total);
    let recvd = 0;
    while (true) {
      const fr = await this._nextRpcFrame(10000);
      if (fr.cmd !== CmdId.DOWNLOAD_DATA) continue;
      if (fr.isNack) {
        const [c, m] = parseNackPayload(fr.payload);
        throw new Error(`Download NACK 0x${c.toString(16)}: ${m}`);
      }
      if (!fr.hasMore) break;
      const off = readU64LE(fr.payload, 0);
      const chunk = fr.payload.subarray(8);
      out.set(chunk, off);
      recvd += chunk.length;
      const ackP = new Uint8Array(8);
      writeU64LE(ackP, 0, off);
      await this._send(CmdId.DOWNLOAD_DATA, fr.seq, ackP, { flags: FLAG_IS_ACK });
      if (onProgress) onProgress(Math.min(recvd, total), total);
    }
    return out;
  }

  async sendConsoleInput(line) {
    const seq = this._nextSeq();
    await this._send(CmdId.CONSOLE_IN, seq, packStr16(line));
  }

  async diagInfo() {
    const seq = this._nextSeq();
    await this._send(CmdId.DIAG_INFO, seq);
    const p = (await this._waitCmd(CmdId.DIAG_INFO, 6000))[0].payload;
    const dv = new DataView(p.buffer, p.byteOffset, p.byteLength);
    let pos = 0;
    let arch, chipModel, sdType, sdFs, flashFs, wifiIp;
    [arch, pos] = unpackStr16(p, pos);
    [chipModel, pos] = unpackStr16(p, pos);
    const cpuMhz = dv.getUint32(pos, true);
    const cores = p[pos + 4];
    const heapTotal = dv.getUint32(pos + 5, true);
    const heapFree = dv.getUint32(pos + 9, true);
    const psramTotal = dv.getUint32(pos + 13, true);
    const psramFree = dv.getUint32(pos + 17, true);
    const sdMounted = p[pos + 21] !== 0;
    pos += 22;
    [sdType, pos] = unpackStr16(p, pos);
    const sdSpiHz = dv.getUint32(pos, true); pos += 4;
    [sdFs, pos] = unpackStr16(p, pos);
    [flashFs, pos] = unpackStr16(p, pos);
    const uptimeMs = readU64LE(p, pos); pos += 8;
    const wifiConnected = p[pos++] !== 0;
    [wifiIp, pos] = unpackStr16(p, pos);
    return { arch, chipModel, cpuMhz, cores, heapTotal, heapFree, psramTotal, psramFree, sdMounted, sdType, sdSpiHz, sdFs, flashFs, uptimeMs, wifiConnected, wifiIp };
  }

  async otaFlash(remotePath, reboot = true, onProgress = null) {
    const seq = this._nextSeq();
    await this._send(CmdId.OTA_FLASH, seq, concatBytes(packStr16(remotePath), new Uint8Array([reboot ? 1 : 0])));
    const fr = (await this._waitCmd(CmdId.OTA_FLASH, 180000, false, onProgress))[0];
    return { flashedBytes: readU64LE(fr.payload, 0), rebooting: fr.payload[8] !== 0 };
  }
}
