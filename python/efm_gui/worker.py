"""Background QThread worker, Transfer Queue engine, and Serial Hot-Plug Watchdog."""

from __future__ import annotations

import os
import queue
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from PyQt6.QtCore import QObject, QThread, QTimer, pyqtSignal

from efm_core import (
    BaseTransport,
    BluetoothTransport,
    DeviceCapabilities,
    DiagInfo,
    DriveInfo,
    EfmAbortedError,
    EfmClient,
    EfmCommandError,
    InMemoryTransport,
    LogMessage,
    MockDevice,
    SerialTransport,
    TCPTransport,
    TransferProgress,
    list_serial_ports,
)


@dataclass
class ConnectionSpec:
    kind: str  # "serial" | "tcp" | "bt" | "ble" | "mock"
    port: str = ""
    baudrate: int = 921600
    native_usb: bool = False
    host: str = ""
    tcp_port: int = 8080
    ble_address: str = ""
    mock_device: Optional[MockDevice] = None


@dataclass
class TransferJob:
    job_id: str
    direction: str  # "UPLOAD" | "DOWNLOAD"
    src: str
    dst: str
    total_bytes: int = 0
    done_bytes: int = 0
    speed_bps: float = 0.0
    eta_seconds: float = 0.0
    compression_ratio: float = 1.0
    status: str = "Queued"  # Queued, Running, Paused, Completed, Failed, Cancelled
    resume: bool = False
    atomic: bool = False
    error: str = ""


class _CommandWorker(QThread):
    connected_signal = pyqtSignal(object)  # DeviceCapabilities
    disconnected_signal = pyqtSignal(str)
    log_received_signal = pyqtSignal(object)  # LogMessage
    drives_signal = pyqtSignal(list)
    dir_loaded_signal = pyqtSignal(str, list)
    disk_info_signal = pyqtSignal(object)  # DriveInfo
    status_signal = pyqtSignal(str)
    error_signal = pyqtSignal(str)
    op_done_signal = pyqtSignal(str, str)  # op_name, message
    rpc_result_signal = pyqtSignal(str, bool, object)  # req_id, ok, result_or_err
    job_added_signal = pyqtSignal(object)
    job_updated_signal = pyqtSignal(object)

    def __init__(self, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._q: "queue.Queue[tuple[str, Any]]" = queue.Queue()
        self._running = True
        self._client: Optional[EfmClient] = None
        self._pause_event = threading.Event()
        self._pause_event.set()  # set = running, clear = paused
        self._abort_event = threading.Event()
        self._active_job_id: Optional[str] = None
        self._cancelled_jobs: set[str] = set()

    @property
    def client(self) -> Optional[EfmClient]:
        return self._client

    def post(self, kind: str, payload: Any = None) -> None:
        self._q.put((kind, payload))

    def pause_transfers(self) -> None:
        self._pause_event.clear()

    def resume_transfers(self) -> None:
        self._pause_event.set()

    def cancel_job(self, job_id: Optional[str] = None) -> None:
        if job_id is None or job_id == self._active_job_id:
            self._abort_event.set()
            if self._client is not None:
                self._client.request_abort()
        if job_id:
            self._cancelled_jobs.add(job_id)

    def stop_worker(self) -> None:
        self._running = False
        self._abort_event.set()
        if self._client is not None:
            self._client.request_abort()
        self._q.put(("__QUIT__", None))

    def _build_transport(self, spec: ConnectionSpec) -> BaseTransport:
        if spec.kind == "mock":
            dev = spec.mock_device if spec.mock_device is not None else MockDevice()
            return InMemoryTransport(dev, timeout=3.0)
        if spec.kind == "tcp":
            return TCPTransport(spec.host, port=spec.tcp_port, timeout=4.0)
        if spec.kind == "bt":
            return BluetoothTransport(port=spec.port, timeout=4.0)
        if spec.kind == "ble":
            return BluetoothTransport(ble_address=spec.ble_address, timeout=4.0)
        return SerialTransport(
            spec.port,
            baudrate=spec.baudrate,
            native_usb=spec.native_usb,
            reset_on_connect=False,
            timeout=4.0,
        )

    def run(self) -> None:
        while self._running:
            try:
                kind, payload = self._q.get(timeout=0.1)
            except queue.Empty:
                continue

            if kind == "__QUIT__":
                break

            try:
                if kind == "CONNECT":
                    self._do_connect(payload)
                elif kind == "DISCONNECT":
                    self._do_disconnect("Disconnected")
                elif kind == "RPC":
                    self._do_rpc(payload)
                elif kind == "TRANSFER":
                    self._do_transfer(payload)
            except Exception as exc:
                self.error_signal.emit(str(exc))

        self._do_disconnect("")

    def _do_connect(self, spec: ConnectionSpec) -> None:
        self._do_disconnect("")
        self.status_signal.emit(f"Connecting ({spec.kind})...")
        tr = self._build_transport(spec)
        cli = EfmClient(tr, default_timeout=4.0)
        cli.add_log_listener(lambda msg: self.log_received_signal.emit(msg))
        try:
            caps = cli.connect()
        except Exception as exc:
            try:
                cli.close()
            except Exception:
                pass
            self.disconnected_signal.emit(f"Connection failed: {exc}")
            return
        self._client = cli
        self.connected_signal.emit(caps)
        try:
            drives = cli.list_drives()
            self.drives_signal.emit(drives)
            if drives:
                d0 = next((d for d in drives if d.mounted), drives[0])
                self.disk_info_signal.emit(cli.disk_info(d0.name))
        except Exception:
            pass

    def _do_disconnect(self, reason: str) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None
        if reason:
            self.disconnected_signal.emit(reason)

    def _do_rpc(self, item: tuple[str, Callable[[EfmClient], Any]]) -> None:
        req_id, fn = item
        if self._client is None or not self._client.is_connected:
            self.rpc_result_signal.emit(req_id, False, ConnectionError("Not connected"))
            return
        try:
            res = fn(self._client)
            self.rpc_result_signal.emit(req_id, True, res)
        except (ConnectionError, OSError, TimeoutError) as exc:
            self.rpc_result_signal.emit(req_id, False, exc)
            # Check if link died for hot-plug detection
            if isinstance(exc, (ConnectionError, OSError)):
                self._do_disconnect(f"Connection lost: {exc}")
        except Exception as exc:
            self.rpc_result_signal.emit(req_id, False, exc)

    def _do_transfer(self, job: TransferJob) -> None:
        if job.job_id in self._cancelled_jobs:
            job.status = "Cancelled"
            self.job_updated_signal.emit(job)
            return
        if self._client is None or not self._client.is_connected:
            job.status = "Failed"
            job.error = "Device not connected"
            self.job_updated_signal.emit(job)
            return

        self._active_job_id = job.job_id
        self._abort_event.clear()
        job.status = "Running"
        self.job_updated_signal.emit(job)
        last_emit = [0.0]

        def _on_prog(tp: TransferProgress) -> None:
            job.done_bytes = tp.done_bytes
            job.total_bytes = max(job.total_bytes, tp.total_bytes)
            job.speed_bps = tp.speed_bps
            job.eta_seconds = tp.eta_seconds
            job.compression_ratio = tp.compression_ratio
            job.status = "Paused" if not self._pause_event.is_set() else "Running"
            now = time.monotonic()
            if now - last_emit[0] >= 0.08 or tp.done_bytes >= tp.total_bytes:
                last_emit[0] = now
                self.job_updated_signal.emit(job)

        try:
            if job.direction == "UPLOAD":
                resume_off = 0
                if job.resume and os.path.isfile(job.src):
                    try:
                        parent_r = job.dst.rsplit("/", 1)[0] or "/"
                        base_r = job.dst.rsplit("/", 1)[-1]
                        for entry in self._client.list_dir(parent_r):
                            if entry.name == base_r and not entry.is_dir:
                                resume_off = min(entry.size, os.path.getsize(job.src))
                                break
                    except Exception:
                        resume_off = 0
                tp = self._client.upload_file(
                    job.src,
                    job.dst,
                    resume_offset=resume_off,
                    compress=True,
                    progress_cb=_on_prog,
                    pause_event=self._pause_event,
                    abort_event=self._abort_event,
                    atomic=job.atomic,
                )
            else:
                tp = self._client.download_file(
                    job.src,
                    job.dst,
                    resume=job.resume,
                    compress=True,
                    progress_cb=_on_prog,
                    pause_event=self._pause_event,
                    abort_event=self._abort_event,
                )
            job.done_bytes = tp.total_bytes
            job.total_bytes = tp.total_bytes
            job.speed_bps = tp.speed_bps
            job.eta_seconds = 0.0
            job.compression_ratio = tp.compression_ratio
            job.status = "Completed"
            self.job_updated_signal.emit(job)
            self.op_done_signal.emit(job.direction, job.dst)
        except EfmAbortedError:
            job.status = "Cancelled"
            self.job_updated_signal.emit(job)
        except (ConnectionError, OSError) as exc:
            job.status = "Failed"
            job.error = str(exc)
            self.job_updated_signal.emit(job)
            self._do_disconnect(f"Connection lost: {exc}")
        except Exception as exc:
            job.status = "Failed"
            job.error = str(exc)
            self.job_updated_signal.emit(job)
        finally:
            self._active_job_id = None
            self._abort_event.clear()


class DeviceController(QObject):
    """UI-thread facade wrapping _CommandWorker, callbacks, Transfer Queue, and Hot-Plug Watchdog."""

    connected_signal = pyqtSignal(object)
    disconnected_signal = pyqtSignal(str)
    log_received_signal = pyqtSignal(object)  # LogMessage
    mount_state_changed = pyqtSignal(bool, str)
    watch_state_changed = pyqtSignal(bool, str)
    drives_signal = pyqtSignal(list)
    disk_info_signal = pyqtSignal(object)
    status_signal = pyqtSignal(str)
    error_signal = pyqtSignal(str)
    transfer_added_signal = pyqtSignal(object)
    transfer_updated_signal = pyqtSignal(object)
    transfer_finished_signal = pyqtSignal(str, str)

    def __init__(self, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._worker = _CommandWorker(self)
        self._callbacks: Dict[str, tuple[Callable[[Any], None], Optional[Callable[[Exception], None]]]] = {}
        self._last_spec: Optional[ConnectionSpec] = None
        self._user_disconnected = False
        self._auto_reconnect = True
        self._connecting = False
        self._caps: Optional[DeviceCapabilities] = None
        self.jobs: Dict[str, TransferJob] = {}
        self.mount_server: Optional[Any] = None
        self.mount_windows_letter: Optional[str] = None
        self.folder_watcher: Optional[Any] = None

        self._worker.connected_signal.connect(self._on_connected)
        self._worker.disconnected_signal.connect(self._on_disconnected)
        self._worker.log_received_signal.connect(self.log_received_signal)
        self._worker.drives_signal.connect(self.drives_signal)
        self._worker.disk_info_signal.connect(self.disk_info_signal)
        self._worker.status_signal.connect(self.status_signal)
        self._worker.error_signal.connect(self.error_signal)
        self._worker.rpc_result_signal.connect(self._on_rpc_result)
        self._worker.job_added_signal.connect(self.transfer_added_signal)
        self._worker.job_updated_signal.connect(self._on_job_updated)
        self._worker.op_done_signal.connect(self.transfer_finished_signal)
        self._worker.start()

        # Hot-plug Watchdog timer (checks every 1.5s when unexpectedly disconnected)
        self._watchdog = QTimer(self)
        self._watchdog.setInterval(1500)
        self._watchdog.timeout.connect(self._check_hotplug)
        self._watchdog.start()

    @property
    def is_connected(self) -> bool:
        return self._caps is not None

    @property
    def capabilities(self) -> Optional[DeviceCapabilities]:
        return self._caps

    def client(self) -> Optional[EfmClient]:
        return self._worker.client

    def send_console_input(self, line: str) -> None:
        cli = self._worker.client
        if cli is None or not cli.is_connected:
            return

        def _send() -> None:
            try:
                cli.send_console_input(line, wait_ack=False)
            except Exception as exc:
                self.error_signal.emit(f"Console input failed: {exc}")

        threading.Thread(target=_send, name="EFMConsoleSend", daemon=True).start()

    def stop_mount(self) -> None:
        srv = self.mount_server
        letter = self.mount_windows_letter
        self.mount_server = None
        self.mount_windows_letter = None
        if srv is not None:
            try:
                if letter and hasattr(srv, "unmount_windows"):
                    srv.unmount_windows(letter)
            except Exception:
                pass
            try:
                srv.stop()
            except Exception:
                pass
        self.mount_state_changed.emit(False, "")

    def stop_watch(self) -> None:
        w = self.folder_watcher
        self.folder_watcher = None
        if w is not None:
            try:
                w.stop()
            except Exception:
                pass
        self.watch_state_changed.emit(False, "")

    def set_auto_reconnect(self, enabled: bool) -> None:
        self._auto_reconnect = bool(enabled)

    def connect_device(self, spec: ConnectionSpec) -> None:
        self._last_spec = spec
        self._user_disconnected = False
        self._connecting = True
        self._worker.post("CONNECT", spec)

    def disconnect_device(self) -> None:
        self._user_disconnected = True
        self._connecting = False
        self._worker.post("DISCONNECT")

    def run_task(
        self,
        fn: Callable[[EfmClient], Any],
        on_success: Callable[[Any], None],
        on_error: Optional[Callable[[Exception], None]] = None,
    ) -> None:
        req_id = uuid.uuid4().hex
        self._callbacks[req_id] = (on_success, on_error)
        self._worker.post("RPC", (req_id, fn))

    def enqueue_upload(self, local_path: str, remote_path: str, resume: bool = False, atomic: bool = False) -> TransferJob:
        sz = os.path.getsize(local_path) if os.path.isfile(local_path) else 0
        job = TransferJob(
            job_id=uuid.uuid4().hex[:8],
            direction="UPLOAD",
            src=local_path,
            dst=remote_path,
            total_bytes=sz,
            resume=resume,
            atomic=atomic,
        )
        self.jobs[job.job_id] = job
        self.transfer_added_signal.emit(job)
        self._worker.post("TRANSFER", job)
        return job

    def enqueue_download(self, remote_path: str, local_path: str, total_bytes: int = 0, resume: bool = False) -> TransferJob:
        job = TransferJob(
            job_id=uuid.uuid4().hex[:8],
            direction="DOWNLOAD",
            src=remote_path,
            dst=local_path,
            total_bytes=total_bytes,
            resume=resume,
        )
        self.jobs[job.job_id] = job
        self.transfer_added_signal.emit(job)
        self._worker.post("TRANSFER", job)
        return job

    def pause_transfers(self) -> None:
        self._worker.pause_transfers()

    def resume_transfers(self) -> None:
        self._worker.resume_transfers()

    def abort_transfer(self, job_id: Optional[str] = None) -> None:
        self._worker.cancel_job(job_id)

    def request_abort_active(self) -> None:
        self._worker.cancel_job(None)

    def _on_connected(self, caps: DeviceCapabilities) -> None:
        self._connecting = False
        self._caps = caps
        self.status_signal.emit(f"Connected: {caps.board_name} (Proto {caps.proto_major}.{caps.proto_minor})")
        self.connected_signal.emit(caps)

    def _on_disconnected(self, reason: str) -> None:
        self._connecting = False
        self._caps = None
        self.stop_watch()
        self.stop_mount()
        self.status_signal.emit(reason or "Disconnected")
        self.disconnected_signal.emit(reason)

    def _on_rpc_result(self, req_id: str, ok: bool, payload: Any) -> None:
        cb = self._callbacks.pop(req_id, None)
        if not cb:
            return
        on_ok, on_err = cb
        if ok:
            on_ok(payload)
        else:
            if on_err is not None:
                on_err(payload)
            else:
                self.error_signal.emit(str(payload))

    def _on_job_updated(self, job: TransferJob) -> None:
        self.jobs[job.job_id] = job
        self.transfer_updated_signal.emit(job)

    def _check_hotplug(self) -> None:
        if not self._auto_reconnect or self._user_disconnected or self.is_connected or self._connecting:
            return
        if self._last_spec is None or self._last_spec.kind != "serial":
            return
        available = {p.device for p in list_serial_ports()}
        if self._last_spec.port in available:
            self.status_signal.emit(f"Hot-Plug: {self._last_spec.port} detected, reconnecting...")
            self._connecting = True
            self._worker.post("CONNECT", self._last_spec)

    def shutdown(self) -> None:
        self._watchdog.stop()
        self.stop_watch()
        self.stop_mount()
        self._worker.stop_worker()
        self._worker.wait(3000)
