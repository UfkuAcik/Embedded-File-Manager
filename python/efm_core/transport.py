"""Transport abstractions for USB Serial, Native USB, Wi-Fi TCP+mDNS, Bluetooth/BLE, and In-Memory testing."""

from __future__ import annotations

import asyncio
import queue
import socket
import struct
import threading
import time
from dataclasses import dataclass
from typing import Callable, List, Optional

import serial
import serial.tools.list_ports

from .protocol import (
    CRC_STRUCT,
    HEADER_STRUCT,
    CmdId,
    EfmProtocolError,
    FLAG_IS_NACK,
    crc32_ieee,
    encode_frame,
)


@dataclass
class SerialPortInfo:
    device: str
    description: str
    hwid: str
    vid: Optional[int]
    pid: Optional[int]
    is_bluetooth: bool
    is_native_usb: bool
    likely_efm: bool


@dataclass
class DiscoveredNetworkDevice:
    name: str
    host: str
    port: int
    board: str = ""
    drives: str = ""
    version: str = ""


@dataclass
class DiscoveredBleDevice:
    name: str
    address: str
    rssi: int = 0


def list_serial_ports() -> List[SerialPortInfo]:
    """Enumerate available serial ports with chip/interface heuristics."""
    results: List[SerialPortInfo] = []
    for p in serial.tools.list_ports.comports():
        desc = p.description or ""
        hwid = p.hwid or ""
        desc_l = desc.lower()
        hwid_l = hwid.lower()
        is_bt = ("bluetooth" in desc_l) or ("bthenum" in hwid_l)
        # Espressif VID 0x303A, RP2040 VID 0x2E8A, Teensy VID 0x16C0, STM32 VID 0x0483
        native_vids = {0x303A, 0x2E8A, 0x16C0, 0x0483}
        is_native = (p.vid in native_vids) or ("usb serial device" in desc_l and "ch340" not in desc_l)
        uart_vids = {0x1A86, 0x10C4, 0x0403, 0x067B}
        likely = (p.vid in (native_vids | uart_vids)) or any(
            kw in desc_l for kw in ("ch340", "cp210", "ftdi", "esp32", "usb-serial", "cdc", "pico")
        )
        results.append(
            SerialPortInfo(
                device=p.device,
                description=desc,
                hwid=hwid,
                vid=p.vid,
                pid=p.pid,
                is_bluetooth=is_bt,
                is_native_usb=is_native,
                likely_efm=likely and not is_bt,
            )
        )
    results.sort(key=lambda x: (not x.likely_efm, x.is_bluetooth, x.device))
    return results


class BaseTransport:
    """Common synchronous transport interface used by EfmClient."""

    def __init__(self, timeout: float = 2.0):
        self._timeout = float(timeout)

    @property
    def timeout(self) -> float:
        return self._timeout

    @timeout.setter
    def timeout(self, value: float) -> None:
        self._timeout = max(0.01, float(value))
        self._apply_timeout(self._timeout)

    def settimeout(self, timeout: float) -> None:
        self.timeout = timeout

    def _apply_timeout(self, timeout: float) -> None:
        pass

    @property
    def is_open(self) -> bool:
        return False

    @property
    def label(self) -> str:
        return "transport"

    def open(self) -> None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def read(self, n: int) -> bytes:
        raise NotImplementedError

    def read_exact(self, n: int, timeout: Optional[float] = None) -> bytes:
        """Read exactly n bytes or raise TimeoutError / ConnectionError."""
        if n == 0:
            return b""
        t_lim = self._timeout if timeout is None else max(0.01, float(timeout))
        deadline = time.monotonic() + t_lim
        buf = bytearray()
        while len(buf) < n:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"Timed out waiting for {n} bytes (got {len(buf)})")
            chunk = self.read(n - len(buf))
            if chunk:
                buf.extend(chunk)
            else:
                time.sleep(0.001)
        return bytes(buf)

    def readline(self, timeout: Optional[float] = None) -> bytes:
        """Read until newline or timeout (provided for interface completeness)."""
        t_lim = self._timeout if timeout is None else max(0.01, float(timeout))
        deadline = time.monotonic() + t_lim
        buf = bytearray()
        while time.monotonic() < deadline:
            ch = self.read(1)
            if ch:
                buf.extend(ch)
                if ch == b"\n":
                    break
            else:
                time.sleep(0.002)
        return bytes(buf)

    def write(self, data: bytes) -> int:
        raise NotImplementedError

    def flush(self) -> None:
        pass

    def reset_input_buffer(self) -> None:
        pass


class SerialTransport(BaseTransport):
    """UART USB-to-Serial and Native USB CDC transport."""

    def __init__(
        self,
        port: str,
        baudrate: int = 921600,
        native_usb: bool = False,
        reset_on_connect: bool = False,
        timeout: float = 2.0,
    ):
        super().__init__(timeout=timeout)
        self.port = port
        self.baudrate = int(baudrate)
        self.native_usb = bool(native_usb)
        self.reset_on_connect = bool(reset_on_connect)
        self._ser: Optional[serial.Serial] = None

    @property
    def is_open(self) -> bool:
        return self._ser is not None and self._ser.is_open

    @property
    def label(self) -> str:
        mode = "NativeUSB" if self.native_usb else f"{self.baudrate}"
        return f"{self.port} ({mode})"

    def _apply_timeout(self, timeout: float) -> None:
        if self._ser is not None and self._ser.is_open:
            self._ser.timeout = min(0.015, timeout)

    def _detect_native_usb(self) -> bool:
        if self.native_usb:
            return True
        target = self.port.strip().lower()
        for pinfo in serial.tools.list_ports.comports():
            if (pinfo.device or "").strip().lower() == target:
                desc_l = (pinfo.description or "").lower()
                return (pinfo.vid in {0x2E8A, 0x303A, 0x16C0, 0x0483}) or (
                    "usb serial device" in desc_l and "ch340" not in desc_l
                )
        return False

    def open(self) -> None:
        if self.is_open:
            return
        is_native = self._detect_native_usb()
        ser = serial.Serial()
        ser.port = self.port
        # Never set 1200 baud on Native USB CDC (triggers RP2040/RP2350 BOOTSEL reset on DTR drop)
        ser.baudrate = 115200 if (is_native and self.baudrate == 1200) else self.baudrate
        ser.timeout = min(0.015, self._timeout)
        ser.write_timeout = 5.0
        if is_native:
            # TinyUSB CDC requires DTR=True for SerialUSB::write() without triggering RTS reset
            ser.dtr = True
            ser.rts = False
        else:
            # Avoid inadvertent board resets on UART-to-Serial bridges
            ser.dtr = False
            ser.rts = False
        ser.open()

        if self.reset_on_connect and not is_native:
            ser.dtr = False
            ser.rts = True
            time.sleep(0.1)
            ser.rts = False
            time.sleep(0.5)
        else:
            time.sleep(0.08)

        try:
            ser.reset_input_buffer()
        except serial.SerialException:
            pass
        self._ser = ser

    def close(self) -> None:
        if self._ser is not None:
            try:
                self._ser.close()
            except Exception:
                pass
            self._ser = None

    def read(self, n: int) -> bytes:
        if not self._ser or not self._ser.is_open:
            raise ConnectionError("Serial port closed")
        waiting = self._ser.in_waiting
        if waiting > 0:
            return self._ser.read(min(n, waiting))
        return self._ser.read(1)

    def read_exact(self, n: int, timeout: Optional[float] = None) -> bytes:
        if not self._ser or not self._ser.is_open:
            raise ConnectionError("Serial port closed")
        if n == 0:
            return b""
        t_lim = self._timeout if timeout is None else max(0.01, float(timeout))
        deadline = time.monotonic() + t_lim
        buf = bytearray()
        while len(buf) < n:
            if not self._ser or not self._ser.is_open:
                raise ConnectionError("Serial port disconnected")
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"Serial timeout waiting for {n} bytes (got {len(buf)})")
            waiting = self._ser.in_waiting
            need = n - len(buf)
            if waiting > 0:
                chunk = self._ser.read(min(need, waiting))
            else:
                self._ser.timeout = min(0.15, rem)
                chunk = self._ser.read(need)
            if chunk:
                buf.extend(chunk)
        return bytes(buf)

    def write(self, data: bytes) -> int:
        if not self._ser or not self._ser.is_open:
            raise ConnectionError("Serial port closed")
        total = 0
        view = memoryview(data)
        while total < len(data):
            w = self._ser.write(view[total:])
            if not w:
                raise ConnectionError("Serial write returned 0 bytes")
            total += w
        return total

    def flush(self) -> None:
        if self._ser and self._ser.is_open:
            self._ser.flush()

    def reset_input_buffer(self) -> None:
        if self._ser and self._ser.is_open:
            self._ser.reset_input_buffer()


class TCPTransport(BaseTransport):
    """Wi-Fi TCP transport with guaranteed read_exact loop, TCP_NODELAY, and keepalive."""

    def __init__(self, host: str, port: int = 8080, timeout: float = 3.0):
        super().__init__(timeout=timeout)
        self.host = host.strip()
        self.port = int(port)
        self._sock: Optional[socket.socket] = None

    @property
    def is_open(self) -> bool:
        return self._sock is not None

    @property
    def label(self) -> str:
        return f"tcp://{self.host}:{self.port}"

    def _apply_timeout(self, timeout: float) -> None:
        if self._sock is not None:
            self._sock.settimeout(min(0.02, timeout))

    def open(self) -> None:
        if self._sock is not None:
            return
        sock = socket.create_connection((self.host, self.port), timeout=max(3.0, self._timeout))
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        sock.settimeout(min(0.02, self._timeout))
        self._sock = sock

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None

    def read(self, n: int) -> bytes:
        if self._sock is None:
            raise ConnectionError("TCP socket closed")
        try:
            data = self._sock.recv(n)
        except socket.timeout:
            return b""
        except OSError as exc:
            raise ConnectionError(f"TCP read error: {exc}") from exc
        if data == b"":
            raise ConnectionError("TCP peer closed connection")
        return data

    def read_exact(self, n: int, timeout: Optional[float] = None) -> bytes:
        if self._sock is None:
            raise ConnectionError("TCP socket closed")
        if n == 0:
            return b""
        t_lim = self._timeout if timeout is None else max(0.01, float(timeout))
        deadline = time.monotonic() + t_lim
        buf = bytearray()
        while len(buf) < n:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"TCP timeout waiting for {n} bytes (got {len(buf)})")
            self._sock.settimeout(min(0.5, rem))
            try:
                chunk = self._sock.recv(n - len(buf))
            except socket.timeout:
                continue
            except OSError as exc:
                raise ConnectionError(f"TCP error: {exc}") from exc
            if chunk == b"":
                raise ConnectionError("TCP peer disconnected during read")
            buf.extend(chunk)
        return bytes(buf)

    def write(self, data: bytes) -> int:
        if self._sock is None:
            raise ConnectionError("TCP socket closed")
        try:
            self._sock.sendall(data)
            return len(data)
        except OSError as exc:
            raise ConnectionError(f"TCP write error: {exc}") from exc

    def flush(self) -> None:
        pass

    def reset_input_buffer(self) -> None:
        if self._sock is None:
            return
        old = self._sock.gettimeout()
        self._sock.settimeout(0.02)
        try:
            while True:
                chunk = self._sock.recv(4096)
                if not chunk:
                    break
        except (socket.timeout, BlockingIOError, OSError):
            pass
        finally:
            if self._sock is not None:
                self._sock.settimeout(old)


def _encode_dns_name(name: str) -> bytes:
    out = bytearray()
    for part in name.strip(".").split("."):
        b = part.encode("utf-8")
        out.append(len(b))
        out.extend(b)
    out.append(0)
    return bytes(out)


def _read_dns_name(pkt: bytes, off: int) -> tuple[str, int]:
    labels: list[str] = []
    jumped = False
    orig_off = off
    seen = set()
    while off < len(pkt):
        length = pkt[off]
        if length == 0:
            if not jumped:
                orig_off = off + 1
            break
        if (length & 0xC0) == 0xC0:
            if off + 1 >= len(pkt):
                break
            ptr = ((length & 0x3F) << 8) | pkt[off + 1]
            if ptr in seen:
                break
            seen.add(ptr)
            if not jumped:
                orig_off = off + 2
            jumped = True
            off = ptr
        else:
            off += 1
            labels.append(pkt[off : off + length].decode("utf-8", errors="replace"))
            off += length
    return ".".join(labels), orig_off


def discover_mdns_devices(timeout: float = 1.5) -> List[DiscoveredNetworkDevice]:
    """Discover `_efm._tcp.local.` devices using zeroconf if present or pure-Python UDP mDNS."""
    try:
        from zeroconf import ServiceBrowser, ServiceListener, Zeroconf  # type: ignore

        found: dict[str, DiscoveredNetworkDevice] = {}

        class _Listener(ServiceListener):
            def add_service(self, zc: Zeroconf, type_: str, name: str) -> None:
                info = zc.get_service_info(type_, name, timeout=500)
                if info and info.addresses:
                    ip = socket.inet_ntoa(info.addresses[0])
                    props = {
                        (k.decode(errors="ignore") if isinstance(k, bytes) else k): (
                            v.decode(errors="ignore") if isinstance(v, bytes) else str(v)
                        )
                        for k, v in (info.properties or {}).items()
                    }
                    found[name] = DiscoveredNetworkDevice(
                        name=name.split("._efm._tcp")[0],
                        host=ip,
                        port=info.port or 8080,
                        board=props.get("board", ""),
                        drives=props.get("drives", ""),
                        version=props.get("ver", ""),
                    )

            def update_service(self, zc: Zeroconf, type_: str, name: str) -> None:
                self.add_service(zc, type_, name)

            def remove_service(self, zc: Zeroconf, type_: str, name: str) -> None:
                pass

        zc = Zeroconf()
        try:
            ServiceBrowser(zc, "_efm._tcp.local.", _Listener())
            time.sleep(timeout)
        finally:
            zc.close()
        return list(found.values())
    except ImportError:
        pass
    except Exception:
        pass

    # Pure-Python mDNS PTR query fallback (no external dependencies required)
    results: dict[tuple[str, int], DiscoveredNetworkDevice] = {}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.settimeout(0.25)
        query = (
            struct.pack("!HHHHHH", 0, 0, 1, 0, 0, 0)
            + _encode_dns_name("_efm._tcp.local")
            + struct.pack("!HH", 12, 1)
        )
        sock.sendto(query, ("224.0.0.251", 5353))
        deadline = time.monotonic() + timeout
        srv_map: dict[str, tuple[str, int]] = {}
        a_map: dict[str, str] = {}
        txt_map: dict[str, dict[str, str]] = {}

        while time.monotonic() < deadline:
            try:
                pkt, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if len(pkt) < 12:
                continue
            _, _, qdcount, ancount, nscount, arcount = struct.unpack("!HHHHHH", pkt[:12])
            off = 12
            for _ in range(qdcount):
                _, off = _read_dns_name(pkt, off)
                off += 4
            for _ in range(ancount + nscount + arcount):
                if off >= len(pkt):
                    break
                rname, off = _read_dns_name(pkt, off)
                if off + 10 > len(pkt):
                    break
                rtype, _, _, rdlen = struct.unpack("!HHIH", pkt[off : off + 10])
                off += 10
                rdata_off = off
                off += rdlen
                if rtype == 1 and rdlen == 4:  # A
                    a_map[rname] = socket.inet_ntoa(pkt[rdata_off : rdata_off + 4])
                elif rtype == 33 and rdlen >= 6:  # SRV
                    _, _, srv_port = struct.unpack("!HHH", pkt[rdata_off : rdata_off + 6])
                    target, _ = _read_dns_name(pkt, rdata_off + 6)
                    srv_map[rname] = (target, srv_port)
                elif rtype == 16:  # TXT
                    pos = rdata_off
                    end = rdata_off + rdlen
                    kv: dict[str, str] = {}
                    while pos < end:
                        slen = pkt[pos]
                        pos += 1
                        item = pkt[pos : pos + slen].decode("utf-8", errors="replace")
                        pos += slen
                        if "=" in item:
                            k, v = item.split("=", 1)
                            kv[k] = v
                    txt_map[rname] = kv
            for svc_name, (target, port) in srv_map.items():
                if "_efm._tcp" not in svc_name:
                    continue
                ip = a_map.get(target, addr[0])
                props = txt_map.get(svc_name, {})
                results[(ip, port)] = DiscoveredNetworkDevice(
                    name=svc_name.split("._efm._tcp")[0],
                    host=ip,
                    port=port,
                    board=props.get("board", ""),
                    drives=props.get("drives", ""),
                    version=props.get("ver", ""),
                )
    except OSError:
        pass
    finally:
        sock.close()
    return list(results.values())


BLE_NUS_SERVICE = "6E400001-B5A3-F393-E0A9-E50E24DCCA9E"
BLE_NUS_RX_CHAR = "6E400002-B5A3-F393-E0A9-E50E24DCCA9E"
BLE_NUS_TX_CHAR = "6E400003-B5A3-F393-E0A9-E50E24DCCA9E"


def discover_ble_devices(timeout: float = 3.0) -> List[DiscoveredBleDevice]:
    """Discover BLE UART devices if `bleak` is installed, else return empty list."""
    try:
        from bleak import BleakScanner  # type: ignore

        async def _scan() -> List[DiscoveredBleDevice]:
            devs = await BleakScanner.discover(timeout=timeout, return_adv=True)
            out: list[DiscoveredBleDevice] = []
            for dev, adv in devs.values():
                uuids = [u.upper() for u in (adv.service_uuids or [])]
                name = dev.name or adv.local_name or "BLE Device"
                if BLE_NUS_SERVICE in uuids or "EFM" in name.upper() or "ESP32" in name.upper():
                    out.append(DiscoveredBleDevice(name=name, address=dev.address, rssi=adv.rssi or 0))
            return out

        return asyncio.run(_scan())
    except Exception:
        return []


class BluetoothTransport(BaseTransport):
    """Bluetooth Classic SPP (COM/RFCOMM via pyserial) and optional BLE NUS (`bleak`)."""

    def __init__(
        self,
        port: Optional[str] = None,
        ble_address: Optional[str] = None,
        baudrate: int = 115200,
        timeout: float = 3.0,
    ):
        super().__init__(timeout=timeout)
        self.port = port
        self.ble_address = ble_address
        self.baudrate = baudrate
        self._serial: Optional[SerialTransport] = None
        self._ble_rx = bytearray()
        self._ble_lock = threading.Lock()
        self._ble_thread: Optional[threading.Thread] = None
        self._ble_loop: Optional[asyncio.AbstractEventLoop] = None
        self._ble_client = None
        self._ble_ready = threading.Event()
        self._ble_err: Optional[Exception] = None
        self._ble_open = False

    @property
    def is_open(self) -> bool:
        if self._serial is not None:
            return self._serial.is_open
        return self._ble_open

    @property
    def label(self) -> str:
        if self.port:
            return f"bt://{self.port}"
        return f"ble://{self.ble_address}"

    def open(self) -> None:
        if self.port:
            self._serial = SerialTransport(
                self.port, baudrate=self.baudrate, native_usb=True, timeout=self._timeout
            )
            self._serial.open()
            return

        if not self.ble_address:
            raise ValueError("BluetoothTransport requires either `port` or `ble_address`")

        try:
            from bleak import BleakClient  # type: ignore
        except ImportError as exc:
            raise RuntimeError("BLE transport requires the `bleak` package to be installed") from exc

        self._ble_ready.clear()
        self._ble_err = None

        def _runner() -> None:
            async def _main() -> None:
                client = BleakClient(self.ble_address)
                await client.connect()
                self._ble_client = client

                def _on_notify(_sender: int, data: bytearray) -> None:
                    with self._ble_lock:
                        self._ble_rx.extend(data)

                await client.start_notify(BLE_NUS_TX_CHAR, _on_notify)
                self._ble_open = True
                self._ble_ready.set()
                while self._ble_open and client.is_connected:
                    await asyncio.sleep(0.05)
                if client.is_connected:
                    await client.disconnect()

            loop = asyncio.new_event_loop()
            self._ble_loop = loop
            asyncio.set_event_loop(loop)
            try:
                loop.run_until_complete(_main())
            except Exception as exc:
                self._ble_err = exc
                self._ble_ready.set()
            finally:
                self._ble_open = False
                loop.close()

        self._ble_thread = threading.Thread(target=_runner, daemon=True)
        self._ble_thread.start()
        self._ble_ready.wait(timeout=10.0)
        if self._ble_err:
            raise ConnectionError(f"BLE connect failed: {self._ble_err}") from self._ble_err
        if not self._ble_open:
            raise TimeoutError("Timed out connecting to BLE NUS device")

    def close(self) -> None:
        if self._serial is not None:
            self._serial.close()
            self._serial = None
        self._ble_open = False
        if self._ble_thread is not None:
            self._ble_thread.join(timeout=2.0)
            self._ble_thread = None

    def read(self, n: int) -> bytes:
        if self._serial is not None:
            return self._serial.read(n)
        if not self._ble_open:
            raise ConnectionError("BLE closed")
        with self._ble_lock:
            if not self._ble_rx:
                return b""
            out = bytes(self._ble_rx[:n])
            del self._ble_rx[:n]
            return out

    def write(self, data: bytes) -> int:
        if self._serial is not None:
            return self._serial.write(data)
        if not self._ble_open or self._ble_client is None or self._ble_loop is None:
            raise ConnectionError("BLE closed")

        async def _send() -> None:
            mtu = 180
            for off in range(0, len(data), mtu):
                await self._ble_client.write_gatt_char(BLE_NUS_RX_CHAR, data[off : off + mtu], response=False)

        fut = asyncio.run_coroutine_threadsafe(_send(), self._ble_loop)
        fut.result(timeout=max(5.0, self._timeout))
        return len(data)

    def flush(self) -> None:
        if self._serial is not None:
            self._serial.flush()

    def reset_input_buffer(self) -> None:
        if self._serial is not None:
            self._serial.reset_input_buffer()
        else:
            with self._ble_lock:
                self._ble_rx.clear()


class InMemoryTransport(BaseTransport):
    """In-memory byte stream connecting EfmClient directly to MockDevice (supports fault injection)."""

    def __init__(
        self,
        device,
        timeout: float = 2.0,
        boot_noise: bytes = b"",
    ):
        super().__init__(timeout=timeout)
        self.device = device
        self._boot_noise = boot_noise
        self._rx_buf = bytearray()
        self._rx_lock = threading.Lock()
        self._dev_lock = threading.RLock()
        self._open = False
        self.corrupt_next_tx_crc: int = 0
        self.drop_next_tx: int = 0
        self.on_tx_hook: Optional[Callable[[bytes], bytes]] = None

    @property
    def is_open(self) -> bool:
        return self._open

    @property
    def label(self) -> str:
        return "mock://in-memory"

    def open(self) -> None:
        self._open = True
        with self._rx_lock:
            self._rx_buf.clear()
            if self._boot_noise:
                self._rx_buf.extend(self._boot_noise)

    def close(self) -> None:
        self._open = False

    def _enqueue_from_device(self, wire_bytes: bytes) -> None:
        if self.drop_next_tx > 0:
            self.drop_next_tx -= 1
            return
        if self.corrupt_next_tx_crc > 0 and len(wire_bytes) >= 12:
            self.corrupt_next_tx_crc -= 1
            arr = bytearray(wire_bytes)
            arr[-1] ^= 0xFF
            wire_bytes = bytes(arr)
        with self._rx_lock:
            self._rx_buf.extend(wire_bytes)

    def write(self, data: bytes) -> int:
        if not self._open:
            raise ConnectionError("InMemoryTransport closed")
        if self.on_tx_hook is not None:
            data = self.on_tx_hook(data)
        with self._dev_lock:
            responses = self.device.feed_wire_bytes(data)
        for frame_bytes in responses:
            self._enqueue_from_device(frame_bytes)
        return len(data)

    def read(self, n: int) -> bytes:
        if not self._open:
            raise ConnectionError("InMemoryTransport closed")
        # Pump device state machine (e.g. sliding window download ticks & multiplexed logs)
        with self._dev_lock:
            tick_frames = self.device.tick()
        for frame_bytes in tick_frames:
            self._enqueue_from_device(frame_bytes)
        with self._rx_lock:
            if not self._rx_buf:
                return b""
            out = bytes(self._rx_buf[:n])
            del self._rx_buf[:n]
            return out

    def reset_input_buffer(self) -> None:
        with self._rx_lock:
            self._rx_buf.clear()
