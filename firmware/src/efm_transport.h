#pragma once

#include "efm_config.h"
#include "efm_hal.h"
#include <stdint.h>
#include <stddef.h>

class EfmTransport {
public:
    virtual ~EfmTransport() {}
    virtual const char* name() const = 0;
    virtual uint16_t maxPayload() const = 0;
    virtual uint8_t windowSize() const = 0;
    virtual bool isConnected() = 0;
    virtual int available() = 0;
    virtual int readBytes(uint8_t* buf, size_t maxLen) = 0;
    virtual size_t writeBytes(const uint8_t* buf, size_t len) = 0;
    virtual void flush() = 0;
    virtual bool isLoopback() const { return false; }
    virtual void poll() {}
};

class EfmTransportManager {
public:
    EfmTransportManager();
    void begin(
        const char* boardName,
        bool sdMounted,
        bool lfsMounted,
        Stream* serialStream = nullptr,
        uint32_t serialBaud = EFM_UART_BAUD,
        bool enableWifi = true,
        bool enableBt = true,
        const char* btName = EFM_BT_NAME
    );
    void poll();
    EfmTransport* selectActiveTransport();
    EfmTransport* activeTransport() const { return _active; }
    bool isWifiConnected() const;
    void getWifiIp(char* outBuf, size_t outLen) const;
private:
    EfmTransport* _active;
};
