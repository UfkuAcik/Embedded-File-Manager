import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  CapFlag,
  CmdId,
  EfmWebClient,
  ErrCode,
  FLAG_IS_ACK,
  FrameStreamParser,
  crc32Ieee,
  encodeFrame,
  packStr16,
} from "./protocol.js";

async function testCrcAndFrameRoundtrip() {
  assert.equal(crc32Ieee(new TextEncoder().encode("123456789")), 0xcbf43926);

  const wire = await encodeFrame(CmdId.PING, 7, new TextEncoder().encode("EFM2"), {
    flags: FLAG_IS_ACK,
  });
  const parser = new FrameStreamParser(65535);
  parser.feed(wire);
  const fr = await parser.popFrame();
  assert.ok(fr);
  assert.equal(fr.cmd, CmdId.PING);
  assert.equal(fr.seq, 7);
  assert.equal(fr.isAck, true);
  assert.equal(new TextDecoder().decode(fr.payload), "EFM2");
}

async function testCompressionRoundtrip() {
  const big = new Uint8Array(2048);
  big.fill(0x41);
  const wire = await encodeFrame(CmdId.UPLOAD_DATA, 11, big, { compress: true });
  assert.ok(wire.length < 300, `Expected zlib compression < 300B, got ${wire.length}`);
  const parser = new FrameStreamParser(65535);
  parser.feed(wire);
  const fr = await parser.popFrame();
  assert.equal(fr.wasCompressed, true);
  assert.deepEqual(fr.payload, big);
}

async function testConstantsAndDemux() {
  assert.equal(Object.keys(CmdId).length, 30);
  assert.equal(Object.keys(ErrCode).length, 16);
  assert.equal(Object.keys(CapFlag).length, 17);

  const logPayload = new Uint8Array([2, 0, ...new TextEncoder().encode("tick=99")]);
  const fLog = await encodeFrame(CmdId.LOG_TEXT, 1, logPayload);
  const fAck = await encodeFrame(CmdId.PING, 9, new TextEncoder().encode("OK"), {
    flags: FLAG_IS_ACK,
  });

  const logs = [];
  const client = new EfmWebClient({ open: async () => {}, write: async () => {}, close: async () => {} });
  client.onLog = (l) => logs.push(l);

  await client.feedIncomingBytes(new TextEncoder().encode("RAW_BOOT_OK\n"));
  await client.feedIncomingBytes(new Uint8Array([...fLog, ...fAck]));

  const rpcAck = await client._nextRpcFrame(1000);
  assert.equal(rpcAck.cmd, CmdId.PING);
  assert.equal(new TextDecoder().decode(rpcAck.payload), "OK");
  assert.equal(logs.length, 2);
  assert.equal(logs[0].text, "RAW_BOOT_OK");
  assert.equal(logs[1].text, "tick=99");
}

async function testHelloVersion26() {
  let sentHello = null;
  let client;
  const fakeTransport = {
    open: async () => {},
    close: async () => {},
    write: async (bytes) => {
      const p = new FrameStreamParser(65535);
      p.feed(bytes);
      sentHello = await p.popFrame();
      const resp = new Uint8Array([
        2, 6,
        0x00, 0x20, // max_payload = 8192
        4,          // window = 4
        0x04, 0x10, 0x01, 0x00, // COMPRESSION | STREAM_MUX | DELTA_SYNC
        ...packStr16("Mock-ESP32"),
        ...packStr16("5.0.0"),
        2,
        ...packStr16("sd0:"),
        ...packStr16("flash:"),
      ]);
      const ack = await encodeFrame(CmdId.HELLO, sentHello.seq, resp, { flags: FLAG_IS_ACK });
      queueMicrotask(() => {
        client.feedIncomingBytes(ack);
      });
    },
  };
  client = new EfmWebClient(fakeTransport);
  const caps = await client.connect();
  assert.equal(sentHello.cmd, CmdId.HELLO);
  assert.deepEqual(Array.from(sentHello.payload), [2, 6, 0, 0, 0]);
  assert.equal(caps.boardName, "Mock-ESP32");
  assert.equal(caps.fwVersion, "5.0.0");
  assert.deepEqual(caps.drives, ["sd0:", "flash:"]);
}

async function testPwaManifestAndSw() {
  const webRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
  const manifest = JSON.parse(fs.readFileSync(path.join(webRoot, "manifest.json"), "utf-8"));
  assert.equal(manifest.display, "standalone");
  assert.ok(Array.isArray(manifest.icons) && manifest.icons.length >= 2);
  for (const ic of manifest.icons) {
    assert.ok(fs.existsSync(path.join(webRoot, ic.src.replace(/^\.\//, ""))), `Missing icon ${ic.src}`);
  }

  const swSrc = fs.readFileSync(path.join(webRoot, "sw.js"), "utf-8");
  new Function(swSrc); // Syntax check
  const m = swSrc.match(/PRECACHE_ASSETS\s*=\s*\[([\s\S]*?)\]/);
  assert.ok(m, "Missing PRECACHE_ASSETS in sw.js");
  for (const item of m[1].matchAll(/"([^"]+)"/g)) {
    const rel = item[1];
    if (rel === "./") continue;
    assert.ok(fs.existsSync(path.join(webRoot, rel.replace(/^\.\//, ""))), `Missing precache asset ${rel}`);
  }
}

async function testUploadBytesStartAckOffset() {
  const sentFrames = [];
  const data = new Uint8Array(1200);
  for (let i = 0; i < data.length; i++) data[i] = i & 0xff;

  let client;
  const fakeTransport = {
    open: async () => {},
    close: async () => {},
    write: async (bytes) => {
      const p = new FrameStreamParser(65535);
      p.feed(bytes);
      const req = await p.popFrame();
      sentFrames.push(req);
      let respPayload = new Uint8Array(0);
      if (req.cmd === CmdId.UPLOAD_START) {
        respPayload = new Uint8Array(11);
        const dv = new DataView(respPayload.buffer);
        dv.setBigUint64(0, 0n, true);
        dv.setUint16(8, 512, true);
        respPayload[10] = 4;
      } else if (req.cmd === CmdId.UPLOAD_DATA) {
        respPayload = new Uint8Array(8);
        new DataView(respPayload.buffer).setBigUint64(0, BigInt(req.payload.subarray(8).length), true);
      } else if (req.cmd === CmdId.UPLOAD_FINISH) {
        respPayload = new Uint8Array(8);
        new DataView(respPayload.buffer).setBigUint64(0, BigInt(data.length), true);
      }
      const ack = await encodeFrame(req.cmd, req.seq, respPayload, { flags: FLAG_IS_ACK });
      queueMicrotask(() => {
        client.feedIncomingBytes(ack);
      });
    },
  };
  client = new EfmWebClient(fakeTransport);
  await client.uploadBytes("/__efm_test__/chunk_check.bin", data, null, true);

  const dataFrames = sentFrames.filter((f) => f.cmd === CmdId.UPLOAD_DATA);
  assert.equal(dataFrames.length, 3, "1200 bytes at chunkSize=512 should take 3 chunks (512+512+176)");
  assert.equal(dataFrames[0].payload.subarray(8).length, 512);
  assert.equal(dataFrames[1].payload.subarray(8).length, 512);
  assert.equal(dataFrames[2].payload.subarray(8).length, 176);
}

await testCrcAndFrameRoundtrip();
await testCompressionRoundtrip();
await testConstantsAndDemux();
await testHelloVersion26();
await testPwaManifestAndSw();
await testUploadBytesStartAckOffset();
console.log("WEB_CLIENT_PROTOCOL_TESTS_PASS");
