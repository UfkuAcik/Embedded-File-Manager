#include "efm_transport.h"
#include <string.h>

#if EFM_ENABLE_WIFI
  #if defined(EFM_ARCH_ESP32)
    #include <WiFi.h>
    #include <ESPmDNS.h>
  #elif defined(EFM_ARCH_ESP8266)
    #include <ESP8266WiFi.h>
    #include <ESP8266mDNS.h>
  #elif defined(ARDUINO_RASPBERRY_PI_PICO_W) || defined(ARDUINO_RASPBERRY_PI_PICO_2W) || defined(PICO_CYW43_SUPPORTED)
    #include <WiFi.h>
    #include <LEAmDNS.h>
  #endif
#endif

#if EFM_ENABLE_BT_SPP
  #include <BluetoothSerial.h>
#endif

#if EFM_ENABLE_BLE
  #include <BLEDevice.h>
  #include <BLEServer.h>
  #include <BLEUtils.h>
  #include <BLE2902.h>
#endif

static size_t streamWriteAll(Stream* s, const uint8_t* buf, size_t len) {
    if (!s || !buf || len == 0) return 0;
    size_t sent = 0;
    uint32_t lastProgress = millis();
    while (sent < len) {
        size_t chunk = len - sent;
        if (chunk > 1024) chunk = 1024;
        size_t w = s->write(buf + sent, chunk);
        if (w > 0) {
            sent += w;
            lastProgress = millis();
        } else {
            if (millis() - lastProgress > 4000UL) break;
            delay(1);
        }
    }
    return sent;
}

// =============================================================================
// 1. Serial / Native USB CDC / Arbitrary Stream Transport
// =============================================================================
class EfmSerialTransport : public EfmTransport {
public:
    void begin(Stream* s, uint32_t baud) {
        _stream = s ? s : &Serial;
        if (_stream == &Serial) {
#if defined(EFM_ARCH_ESP32)
            Serial.setRxBufferSize(EFM_UART_RX_BUF);
#endif
            Serial.begin(baud);
        }
    }

    const char* name() const override {
#if EFM_ENABLE_NATIVE_USB
        return "native_usb";
#else
        return "serial";
#endif
    }

    uint16_t maxPayload() const override {
#if defined(EFM_ARCH_AVR)
        return 520;
#elif defined(EFM_ARCH_ESP32)
        if (efm_hal_has_psram()) return 8200; // 8192 B data + 8 B offset
        return 4104;
#elif defined(PICO_RP2350)
        return 8200; // 8192 B data + 8 B offset inside 520 KB SRAM
#else
        return 4104;
#endif
    }

    uint8_t windowSize() const override {
#if defined(EFM_ARCH_ESP32)
        return efm_hal_has_psram() ? 4 : 1;
#elif defined(PICO_RP2350)
        return 4;
#elif defined(EFM_ARCH_RP2040)
        return 2;
#else
        return 1;
#endif
    }

    bool isConnected() override {
#if defined(EFM_ARCH_RP2040)
        return (_stream == &Serial) ? (bool)Serial : (_stream != nullptr);
#else
        return _stream != nullptr;
#endif
    }

    int available() override {
        return _stream ? _stream->available() : 0;
    }

    int readBytes(uint8_t* buf, size_t maxLen) override {
        if (!_stream) return 0;
        int avail = _stream->available();
        if (avail <= 0 || maxLen == 0) return 0;
        size_t n = (size_t)avail < maxLen ? (size_t)avail : maxLen;
        return (int)_stream->readBytes(buf, n);
    }

    size_t writeBytes(const uint8_t* buf, size_t len) override {
#if defined(EFM_ARCH_RP2040)
        if (_stream == &Serial && !Serial) return 0;
#endif
        return streamWriteAll(_stream, buf, len);
    }

    void flush() override {
        if (_stream) _stream->flush();
    }

private:
    Stream* _stream = &Serial;
};

// =============================================================================
// 2. Wi-Fi TCP + mDNS Transport
// =============================================================================
#if EFM_ENABLE_WIFI
class EfmWifiTransport : public EfmTransport {
public:
    EfmWifiTransport() : _server(EFM_WIFI_PORT), _begun(false), _serverStarted(false), _mdnsStarted(false) {}

    void begin(const char* boardName, bool sdMounted, bool lfsMounted, bool enabled) {
        _boardName = boardName ? boardName : EFM_BOARD_NAME;
        _sdMounted = sdMounted;
        _lfsMounted = lfsMounted;
        if (!enabled || strlen(EFM_WIFI_SSID) == 0) {
            return;
        }
        WiFi.mode(WIFI_STA);
        WiFi.begin(EFM_WIFI_SSID, EFM_WIFI_PASS);
        _begun = true;
    }

    void poll() override {
        if (!_begun) return;
        if (WiFi.status() == WL_CONNECTED) {
            if (!_serverStarted) {
                _server.begin();
#if defined(EFM_ARCH_ESP32)
                _server.setNoDelay(true);
#endif
                _serverStarted = true;
            }
            if (!_mdnsStarted) {
                if (MDNS.begin(EFM_MDNS_HOSTNAME)) {
                    MDNS.addService("efm", "tcp", EFM_WIFI_PORT);
                    MDNS.addServiceTxt("efm", "tcp", "ver", "2.6");
                    MDNS.addServiceTxt("efm", "tcp", "board", _boardName);
                    String drives = _sdMounted ? "sd0:" : "";
                    if (_lfsMounted) {
                        if (drives.length() > 0) drives += ",";
                        drives += "flash:";
                    }
                    MDNS.addServiceTxt("efm", "tcp", "drives", drives.c_str());
                    _mdnsStarted = true;
                }
            }
#if defined(EFM_ARCH_ESP8266) || defined(ARDUINO_RASPBERRY_PI_PICO_W) || defined(ARDUINO_RASPBERRY_PI_PICO_2W) || defined(PICO_CYW43_SUPPORTED)
            if (_mdnsStarted) MDNS.update();
#endif
#if defined(EFM_ARCH_RP2040)
            WiFiClient incoming = _server.accept();
#else
            WiFiClient incoming = _server.available();
#endif
            if (incoming) {
                if (_client && _client.connected()) {
                    _client.stop();
                }
                _client = incoming;
                _client.setNoDelay(true);
            }
        }
    }

    const char* name() const override { return "wifi_tcp"; }

    uint16_t maxPayload() const override {
#if defined(EFM_ARCH_ESP32)
        return 16392;
#else
        return 4104;
#endif
    }

    uint8_t windowSize() const override {
#if defined(EFM_ARCH_ESP32)
        return efm_hal_has_psram() ? 6 : 2;
#else
        return 1;
#endif
    }

    bool isConnected() override {
        return _client && _client.connected();
    }

    int available() override {
        if (!isConnected()) return 0;
        return _client.available();
    }

    int readBytes(uint8_t* buf, size_t maxLen) override {
        int avail = available();
        if (avail <= 0 || maxLen == 0) return 0;
        size_t n = (size_t)avail < maxLen ? (size_t)avail : maxLen;
        return _client.read(buf, n);
    }

    size_t writeBytes(const uint8_t* buf, size_t len) override {
        if (!isConnected()) return 0;
        return streamWriteAll(&_client, buf, len);
    }

    void flush() override {
        if (isConnected()) _client.flush();
    }

    bool wifiUp() const { return _begun && WiFi.status() == WL_CONNECTED; }

    void copyIp(char* out, size_t len) const {
        if (!out || len == 0) return;
        if (wifiUp()) {
            String ip = WiFi.localIP().toString();
            strncpy(out, ip.c_str(), len - 1);
            out[len - 1] = '\0';
        } else {
            strncpy(out, "0.0.0.0", len - 1);
            out[len - 1] = '\0';
        }
    }

private:
    WiFiServer _server;
    WiFiClient _client;
    const char* _boardName = EFM_BOARD_NAME;
    bool _sdMounted = false;
    bool _lfsMounted = false;
    bool _begun;
    bool _serverStarted;
    bool _mdnsStarted;
};
#endif

// =============================================================================
// 3. Bluetooth Classic SPP Transport
// =============================================================================
#if EFM_ENABLE_BT_SPP
class EfmBtSppTransport : public EfmTransport {
public:
    void begin(bool enabled, const char* btName) {
        if (!enabled) return;
        _started = static_cast<bool>(_bt.begin(btName ? btName : EFM_BT_NAME));
    }

    const char* name() const override { return "bt_spp"; }
    uint16_t maxPayload() const override { return 4104; }
    uint8_t windowSize() const override { return 2; }

    bool isConnected() override {
        return _started && _bt.hasClient();
    }

    int available() override {
        if (!_started) return 0;
        return _bt.available();
    }

    int readBytes(uint8_t* buf, size_t maxLen) override {
        int avail = available();
        if (avail <= 0 || maxLen == 0) return 0;
        size_t n = (size_t)avail < maxLen ? (size_t)avail : maxLen;
        return (int)_bt.readBytes(buf, n);
    }

    size_t writeBytes(const uint8_t* buf, size_t len) override {
        if (!_started) return 0;
        return streamWriteAll(&_bt, buf, len);
    }

    void flush() override {
        if (_started) _bt.flush();
    }

private:
    BluetoothSerial _bt;
    bool _started = false;
};
#endif

// =============================================================================
// 4. BLE Nordic UART Service (NUS) Transport
// =============================================================================
#if EFM_ENABLE_BLE
#define EFM_NUS_SERVICE_UUID "6E400001-B5A3-F393-E0A9-E50E24DCCA9E"
#define EFM_NUS_RX_UUID      "6E400002-B5A3-F393-E0A9-E50E24DCCA9E"
#define EFM_NUS_TX_UUID      "6E400003-B5A3-F393-E0A9-E50E24DCCA9E"

class EfmBleTransport : public EfmTransport, public BLEServerCallbacks, public BLECharacteristicCallbacks {
public:
    void begin(bool enabled, const char* btName) {
        if (!enabled) return;
        _rxBuf = (uint8_t*)efm_hal_alloc_prefer_psram(RX_CAP);
        _rxHead = 0;
        _rxTail = 0;
        BLEDevice::init(btName ? btName : EFM_BT_NAME);
        BLEDevice::setMTU(247);
        _server = BLEDevice::createServer();
        _server->setCallbacks(this);
        BLEService* svc = _server->createService(EFM_NUS_SERVICE_UUID);
        _txChar = svc->createCharacteristic(EFM_NUS_TX_UUID, BLECharacteristic::PROPERTY_NOTIFY);
        _txChar->addDescriptor(new BLE2902());
        BLECharacteristic* rxChar = svc->createCharacteristic(
            EFM_NUS_RX_UUID,
            BLECharacteristic::PROPERTY_WRITE | BLECharacteristic::PROPERTY_WRITE_NR
        );
        rxChar->setCallbacks(this);
        svc->start();
        BLEAdvertising* adv = BLEDevice::getAdvertising();
        adv->addServiceUUID(EFM_NUS_SERVICE_UUID);
        adv->setScanResponse(true);
        BLEDevice::startAdvertising();
    }

    void onConnect(BLEServer* s) override {
        (void)s;
        _connected = true;
    }

    void onDisconnect(BLEServer* s) override {
        (void)s;
        _connected = false;
        BLEDevice::startAdvertising();
    }

    void onWrite(BLECharacteristic* pChar) override {
        std::string val = pChar->getValue();
        if (val.empty() || !_rxBuf) return;
        portENTER_CRITICAL(&_mux);
        for (size_t i = 0; i < val.size(); ++i) {
            size_t next = (_rxHead + 1) % RX_CAP;
            if (next != _rxTail) {
                _rxBuf[_rxHead] = (uint8_t)val[i];
                _rxHead = next;
            }
        }
        portEXIT_CRITICAL(&_mux);
    }

    const char* name() const override { return "ble_nus"; }
    uint16_t maxPayload() const override { return 520; }
    uint8_t windowSize() const override { return 1; }
    bool isConnected() override { return _connected; }

    int available() override {
        if (!_rxBuf) return 0;
        portENTER_CRITICAL(&_mux);
        int count = (int)((_rxHead + RX_CAP - _rxTail) % RX_CAP);
        portEXIT_CRITICAL(&_mux);
        return count;
    }

    int readBytes(uint8_t* buf, size_t maxLen) override {
        if (!_rxBuf || maxLen == 0) return 0;
        size_t readN = 0;
        portENTER_CRITICAL(&_mux);
        while (readN < maxLen && _rxTail != _rxHead) {
            buf[readN++] = _rxBuf[_rxTail];
            _rxTail = (_rxTail + 1) % RX_CAP;
        }
        portEXIT_CRITICAL(&_mux);
        return (int)readN;
    }

    size_t writeBytes(const uint8_t* buf, size_t len) override {
        if (!_connected || !_txChar || !buf) return 0;
        uint16_t mtu = _server ? _server->getPeerMTU(_server->getConnId()) : 23;
        size_t maxNotify = (mtu > 23) ? (mtu - 3) : 20;
        if (maxNotify > 244) maxNotify = 244;
        size_t sent = 0;
        while (sent < len && _connected) {
            size_t n = len - sent;
            if (n > maxNotify) n = maxNotify;
            _txChar->setValue((uint8_t*)(buf + sent), n);
            _txChar->notify();
            sent += n;
            delay(4);
        }
        return sent;
    }

    void flush() override {}

private:
    static const size_t RX_CAP = 8192;
    uint8_t* _rxBuf = nullptr;
    volatile size_t _rxHead = 0;
    volatile size_t _rxTail = 0;
    portMUX_TYPE _mux = portMUX_INITIALIZER_UNLOCKED;
    BLEServer* _server = nullptr;
    BLECharacteristic* _txChar = nullptr;
    volatile bool _connected = false;
};
#endif

// =============================================================================
// Transport Manager
// =============================================================================
static EfmSerialTransport g_serialTransport;
#if EFM_ENABLE_WIFI
static EfmWifiTransport g_wifiTransport;
#endif
#if EFM_ENABLE_BT_SPP
static EfmBtSppTransport g_btSppTransport;
#endif
#if EFM_ENABLE_BLE
static EfmBleTransport g_bleTransport;
#endif

EfmTransportManager::EfmTransportManager() : _active(&g_serialTransport) {}

void EfmTransportManager::begin(
    const char* boardName,
    bool sdMounted,
    bool lfsMounted,
    Stream* serialStream,
    uint32_t serialBaud,
    bool enableWifi,
    bool enableBt,
    const char* btName
) {
    g_serialTransport.begin(serialStream, serialBaud);
#if EFM_ENABLE_WIFI
    g_wifiTransport.begin(boardName, sdMounted, lfsMounted, enableWifi);
#else
    (void)boardName; (void)sdMounted; (void)lfsMounted; (void)enableWifi;
#endif
#if EFM_ENABLE_BT_SPP
    g_btSppTransport.begin(enableBt, btName);
#else
    (void)enableBt; (void)btName;
#endif
#if EFM_ENABLE_BLE
    g_bleTransport.begin(enableBt, btName);
#endif
    _active = &g_serialTransport;
}

void EfmTransportManager::poll() {
#if EFM_ENABLE_WIFI
    g_wifiTransport.poll();
#endif
}

EfmTransport* EfmTransportManager::selectActiveTransport() {
    if (g_serialTransport.available() > 0) {
        _active = &g_serialTransport;
    }
#if EFM_ENABLE_WIFI
    else if (g_wifiTransport.available() > 0) {
        _active = &g_wifiTransport;
    }
#endif
#if EFM_ENABLE_BT_SPP
    else if (g_btSppTransport.available() > 0) {
        _active = &g_btSppTransport;
    }
#endif
#if EFM_ENABLE_BLE
    else if (g_bleTransport.available() > 0) {
        _active = &g_bleTransport;
    }
#endif
    return _active;
}

bool EfmTransportManager::isWifiConnected() const {
#if EFM_ENABLE_WIFI
    return g_wifiTransport.wifiUp();
#else
    return false;
#endif
}

void EfmTransportManager::getWifiIp(char* outBuf, size_t outLen) const {
#if EFM_ENABLE_WIFI
    g_wifiTransport.copyIp(outBuf, outLen);
#else
    if (outBuf && outLen > 0) {
        strncpy(outBuf, "0.0.0.0", outLen - 1);
        outBuf[outLen - 1] = '\0';
    }
#endif
}
