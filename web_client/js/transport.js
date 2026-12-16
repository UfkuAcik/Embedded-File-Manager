/**
 * Browser Transports for Embedded File Manager: WebSerial API & WebBluetooth BLE NUS.
 */

const BLE_NUS_SERVICE = "6e400001-b5a3-f393-e0a9-e50e24dcca9e";
const BLE_NUS_RX_CHAR = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"; // Write
const BLE_NUS_TX_CHAR = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"; // Notify

export class WebSerialTransport {
  constructor(baudRate = 921600) {
    this.baudRate = baudRate;
    this.port = null;
    this._reader = null;
    this._writer = null;
    this._keepReading = false;
  }

  static isSupported() {
    return typeof navigator !== "undefined" && "serial" in navigator;
  }

  async open(onData, onDisconnect) {
    if (!WebSerialTransport.isSupported()) {
      throw new Error("This browser does not support WebSerial (use Chrome or Edge).");
    }
    this.port = await navigator.serial.requestPort();
    await this.port.open({ baudRate: this.baudRate, bufferSize: 16384 });
    // Skip DTR/RTS pulse cleanly where supported
    try {
      await this.port.setSignals({ dataTerminalReady: false, requestToSend: false });
    } catch {
      // ignore if unsupported by adapter
    }
    this._writer = this.port.writable.getWriter();
    this._reader = this.port.readable.getReader();
    this._keepReading = true;

    void (async () => {
      try {
        while (this._keepReading && this._reader) {
          const { value, done } = await this._reader.read();
          if (done) break;
          if (value && value.length > 0) onData(value);
        }
      } catch {
        // link closed
      } finally {
        if (this._keepReading && onDisconnect) onDisconnect();
      }
    })();
  }

  async write(bytes) {
    if (!this._writer) throw new Error("WebSerial port is not open");
    await this._writer.write(bytes);
  }

  async close() {
    this._keepReading = false;
    try {
      if (this._reader) await this._reader.cancel();
    } catch {}
    try {
      if (this._reader) this._reader.releaseLock();
    } catch {}
    try {
      if (this._writer) this._writer.releaseLock();
    } catch {}
    try {
      if (this.port) await this.port.close();
    } catch {}
    this._reader = null;
    this._writer = null;
    this.port = null;
  }
}

export class WebBluetoothTransport {
  constructor() {
    this.device = null;
    this.server = null;
    this.rxChar = null;
    this.txChar = null;
    this._onNotify = null;
  }

  static isSupported() {
    return typeof navigator !== "undefined" && "bluetooth" in navigator;
  }

  async open(onData, onDisconnect) {
    if (!WebBluetoothTransport.isSupported()) {
      throw new Error("This browser does not support WebBluetooth (use Chrome/Edge over HTTPS or localhost).");
    }
    this.device = await navigator.bluetooth.requestDevice({
      filters: [{ services: [BLE_NUS_SERVICE] }],
      optionalServices: [BLE_NUS_SERVICE],
    });
    this.device.addEventListener("gattserverdisconnected", () => {
      if (onDisconnect) onDisconnect();
    });
    this.server = await this.device.gatt.connect();
    const svc = await this.server.getPrimaryService(BLE_NUS_SERVICE);
    this.rxChar = await svc.getCharacteristic(BLE_NUS_RX_CHAR);
    this.txChar = await svc.getCharacteristic(BLE_NUS_TX_CHAR);
    this._onNotify = (evt) => {
      const val = evt.target.value;
      if (val) onData(new Uint8Array(val.buffer, val.byteOffset, val.byteLength));
    };
    this.txChar.addEventListener("characteristicvaluechanged", this._onNotify);
    await this.txChar.startNotifications();
  }

  async write(bytes) {
    if (!this.rxChar) throw new Error("BLE connection is not active");
    const mtuChunk = 180;
    for (let off = 0; off < bytes.length; off += mtuChunk) {
      const slice = bytes.subarray(off, Math.min(bytes.length, off + mtuChunk));
      if (this.rxChar.properties.writeWithoutResponse) {
        await this.rxChar.writeValueWithoutResponse(slice);
      } else {
        await this.rxChar.writeValueWithResponse(slice);
      }
    }
  }

  async close() {
    try {
      if (this.txChar && this._onNotify) {
        await this.txChar.stopNotifications();
        this.txChar.removeEventListener("characteristicvaluechanged", this._onNotify);
      }
    } catch {}
    try {
      if (this.device && this.device.gatt.connected) {
        this.device.gatt.disconnect();
      }
    } catch {}
    this.txChar = null;
    this.rxChar = null;
    this.server = null;
    this.device = null;
  }
}
