"""Top connection & drive selector bar (USB Serial / Native USB / Wi-Fi TCP + mDNS / Bluetooth + BLE)."""

from __future__ import annotations

from typing import Dict, List, Optional

from PyQt6.QtCore import QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QStackedWidget,
    QWidget,
)

from efm_core import (
    DiscoveredBleDevice,
    DiscoveredNetworkDevice,
    discover_ble_devices,
    discover_mdns_devices,
    list_serial_ports,
)
from ..worker import ConnectionSpec


class _ScanThread(QThread):
    mdns_done = pyqtSignal(list)
    ble_done = pyqtSignal(list)

    def __init__(self, mode: str, parent=None):
        super().__init__(parent)
        self.mode = mode

    def run(self) -> None:
        if self.mode == "mdns":
            self.mdns_done.emit(discover_mdns_devices(timeout=1.5))
        elif self.mode == "ble":
            self.ble_done.emit(discover_ble_devices(timeout=2.5))


class ConnectionBar(QWidget):
    connect_requested = pyqtSignal(object)  # ConnectionSpec
    disconnect_requested = pyqtSignal()
    drive_changed = pyqtSignal(str)
    unmount_requested = pyqtSignal(str)
    remount_requested = pyqtSignal(str)
    auto_reconnect_toggled = pyqtSignal(bool)

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._connected = False
        self._scan_thread: Optional[_ScanThread] = None
        self._port_native_map: Dict[str, bool] = {}

        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 4, 6, 4)
        layout.setSpacing(6)

        layout.addWidget(QLabel("Connection:"))
        self.combo_kind = QComboBox()
        self.combo_kind.addItems(["USB Serial", "Wi-Fi TCP", "Bluetooth"])
        self.combo_kind.currentIndexChanged.connect(self._on_kind_changed)
        layout.addWidget(self.combo_kind)

        self.stack = QStackedWidget()

        # Page 0: USB Serial
        w_serial = QWidget()
        ls = QHBoxLayout(w_serial)
        ls.setContentsMargins(0, 0, 0, 0)
        ls.setSpacing(4)
        self.combo_ports = QComboBox()
        self.combo_ports.setMinimumWidth(210)
        self.combo_ports.currentIndexChanged.connect(self._on_port_index_changed)
        self.btn_refresh_ports = QPushButton("↻")
        self.btn_refresh_ports.setProperty("iconBtn", True)
        self.btn_refresh_ports.setFixedSize(30, 26)
        self.btn_refresh_ports.setToolTip("Refresh COM Ports")
        self.btn_refresh_ports.clicked.connect(self.refresh_ports)
        self.combo_baud = QComboBox()
        self.combo_baud.addItems(["921600", "460800", "230400", "115200"])
        self.chk_native_usb = QCheckBox("Native USB")
        self.chk_native_usb.setToolTip("Skip DTR/RTS reset pulse for ESP32-S2/S3/C3, RP2040/RP2350, and Teensy CDC")
        ls.addWidget(self.combo_ports)
        ls.addWidget(self.btn_refresh_ports)
        ls.addWidget(self.combo_baud)
        ls.addWidget(self.chk_native_usb)
        self.stack.addWidget(w_serial)

        # Page 1: Wi-Fi TCP
        w_wifi = QWidget()
        lw = QHBoxLayout(w_wifi)
        lw.setContentsMargins(0, 0, 0, 0)
        lw.setSpacing(4)
        self.edit_host = QLineEdit("192.168.1.100")
        self.edit_host.setMinimumWidth(140)
        self.spin_tcp_port = QSpinBox()
        self.spin_tcp_port.setRange(1, 65535)
        self.spin_tcp_port.setValue(8080)
        self.btn_scan_mdns = QPushButton("Scan Network (mDNS)")
        self.btn_scan_mdns.clicked.connect(self._scan_mdns)
        lw.addWidget(QLabel("IP:"))
        lw.addWidget(self.edit_host)
        lw.addWidget(QLabel("Port:"))
        lw.addWidget(self.spin_tcp_port)
        lw.addWidget(self.btn_scan_mdns)
        self.stack.addWidget(w_wifi)

        # Page 2: Bluetooth SPP / BLE
        w_bt = QWidget()
        lb = QHBoxLayout(w_bt)
        lb.setContentsMargins(0, 0, 0, 0)
        lb.setSpacing(4)
        self.combo_bt = QComboBox()
        self.combo_bt.setEditable(True)
        self.combo_bt.setMinimumWidth(190)
        self.btn_scan_ble = QPushButton("Scan BLE / Ports")
        self.btn_scan_ble.clicked.connect(self._scan_bt_ble)
        lb.addWidget(self.combo_bt)
        lb.addWidget(self.btn_scan_ble)
        self.stack.addWidget(w_bt)

        layout.addWidget(self.stack)

        self.btn_connect = QPushButton("Connect")
        self.btn_connect.setObjectName("PrimaryBtn")
        self.btn_connect.clicked.connect(self._on_connect_clicked)
        layout.addWidget(self.btn_connect)

        self.chk_auto_reconnect = QCheckBox("Auto-Reconnect")
        self.chk_auto_reconnect.setChecked(True)
        self.chk_auto_reconnect.toggled.connect(self.auto_reconnect_toggled)
        layout.addWidget(self.chk_auto_reconnect)

        layout.addStretch(1)

        # Drive Controls
        layout.addWidget(QLabel("Drive:"))
        self.combo_drive = QComboBox()
        self.combo_drive.addItems(["sd0:", "flash:"])
        self.combo_drive.setEnabled(False)
        self.combo_drive.currentTextChanged.connect(self.drive_changed)
        layout.addWidget(self.combo_drive)

        self.btn_unmount = QPushButton("Safe Eject")
        self.btn_unmount.setEnabled(False)
        self.btn_unmount.clicked.connect(lambda: self.unmount_requested.emit(self.combo_drive.currentText()))
        layout.addWidget(self.btn_unmount)

        self.btn_remount = QPushButton("Remount")
        self.btn_remount.setEnabled(False)
        self.btn_remount.clicked.connect(lambda: self.remount_requested.emit(self.combo_drive.currentText()))
        layout.addWidget(self.btn_remount)

        self.refresh_ports()

    def _on_kind_changed(self, idx: int) -> None:
        self.stack.setCurrentIndex(idx)

    def refresh_ports(self) -> None:
        prev = self.combo_ports.currentData()
        self.combo_ports.blockSignals(True)
        self.combo_ports.clear()
        self.combo_bt.clear()
        self._port_native_map.clear()
        for p in list_serial_ports():
            label = f"{p.device} - {p.description}"
            if p.is_bluetooth:
                self.combo_bt.addItem(f"SPP: {label}", ("bt", p.device))
            else:
                self._port_native_map[p.device] = bool(p.is_native_usb)
                self.combo_ports.addItem(label, p.device)
        if prev:
            idx = self.combo_ports.findData(prev)
            if idx >= 0:
                self.combo_ports.setCurrentIndex(idx)
        self.combo_ports.blockSignals(False)
        self._on_port_index_changed()

    def _on_port_index_changed(self, _index: int = -1) -> None:
        port = self.combo_ports.currentData()
        self.chk_native_usb.setChecked(bool(self._port_native_map.get(port, False)))

    def _scan_mdns(self) -> None:
        self.btn_scan_mdns.setEnabled(False)
        self.btn_scan_mdns.setText("Scanning...")
        self._scan_thread = _ScanThread("mdns", self)
        self._scan_thread.mdns_done.connect(self._on_mdns_done)
        self._scan_thread.start()

    def _on_mdns_done(self, devs: List[DiscoveredNetworkDevice]) -> None:
        self.btn_scan_mdns.setEnabled(True)
        self.btn_scan_mdns.setText("Scan Network (mDNS)")
        if not devs:
            QMessageBox.information(self, "mDNS Scan", "No _efm._tcp device found on the network.")
            return
        d = devs[0]
        self.edit_host.setText(d.host)
        self.spin_tcp_port.setValue(d.port)
        QMessageBox.information(
            self,
            "mDNS Device Found",
            "\n".join(f"{x.name}: {x.host}:{x.port} ({x.board})" for x in devs),
        )

    def _scan_bt_ble(self) -> None:
        self.refresh_ports()
        self.btn_scan_ble.setEnabled(False)
        self.btn_scan_ble.setText("Scanning...")
        self._scan_thread = _ScanThread("ble", self)
        self._scan_thread.ble_done.connect(self._on_ble_done)
        self._scan_thread.start()

    def _on_ble_done(self, devs: List[DiscoveredBleDevice]) -> None:
        self.btn_scan_ble.setEnabled(True)
        self.btn_scan_ble.setText("Scan BLE / Ports")
        for b in devs:
            self.combo_bt.addItem(f"BLE: {b.name} [{b.address}]", ("ble", b.address))

    def _on_connect_clicked(self) -> None:
        if self._connected:
            self.disconnect_requested.emit()
            return

        kind_idx = self.combo_kind.currentIndex()
        if kind_idx == 0:
            port = self.combo_ports.currentData()
            if not port:
                QMessageBox.warning(self, "Connection", "No serial port selected!")
                return
            spec = ConnectionSpec(
                kind="serial",
                port=port,
                baudrate=int(self.combo_baud.currentText()),
                native_usb=self.chk_native_usb.isChecked(),
            )
        elif kind_idx == 1:
            host = self.edit_host.text().strip()
            if not host:
                QMessageBox.warning(self, "Connection", "IP / Hostname cannot be empty!")
                return
            spec = ConnectionSpec(kind="tcp", host=host, tcp_port=self.spin_tcp_port.value())
        else:
            data = self.combo_bt.currentData()
            if isinstance(data, tuple) and data[0] == "ble":
                spec = ConnectionSpec(kind="ble", ble_address=data[1])
            elif isinstance(data, tuple) and data[0] == "bt":
                spec = ConnectionSpec(kind="bt", port=data[1])
            else:
                raw = self.combo_bt.currentText().strip()
                if not raw:
                    QMessageBox.warning(self, "Connection", "Enter a Bluetooth port or BLE address!")
                    return
                if ":" in raw and len(raw) >= 17:
                    spec = ConnectionSpec(kind="ble", ble_address=raw)
                else:
                    spec = ConnectionSpec(kind="bt", port=raw)

        self.connect_requested.emit(spec)

    def set_connected_state(self, connected: bool, drives: Optional[List[str]] = None) -> None:
        self._connected = connected
        self.combo_kind.setEnabled(not connected)
        self.stack.setEnabled(not connected)
        self.btn_connect.setText("Disconnect" if connected else "Connect")
        self.btn_connect.setObjectName("DangerBtn" if connected else "PrimaryBtn")
        self.btn_connect.style().unpolish(self.btn_connect)
        self.btn_connect.style().polish(self.btn_connect)

        self.combo_drive.setEnabled(connected)
        self.btn_unmount.setEnabled(connected)
        self.btn_remount.setEnabled(connected)
        if connected and drives:
            cur = self.combo_drive.currentText()
            self.combo_drive.blockSignals(True)
            self.combo_drive.clear()
            self.combo_drive.addItems(drives)
            if cur in drives:
                self.combo_drive.setCurrentText(cur)
            self.combo_drive.blockSignals(False)
