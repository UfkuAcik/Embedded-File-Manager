"""Collapsible bottom Transfer Queue dock widget."""

from __future__ import annotations

from typing import Dict, Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QDockWidget,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..theme import format_size
from ..worker import TransferJob


def _fmt_eta(sec: float) -> str:
    if sec <= 0.1:
        return "-"
    s = int(sec)
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    return f"{m}m {s:02d}s"


class TransferQueueDock(QDockWidget):
    pause_clicked = pyqtSignal()
    resume_clicked = pyqtSignal()
    abort_clicked = pyqtSignal()

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__("Transfer Queue", parent)
        self.setAllowedAreas(Qt.DockWidgetArea.BottomDockWidgetArea | Qt.DockWidgetArea.TopDockWidgetArea)
        self._row_by_id: Dict[str, int] = {}
        self._jobs: Dict[str, TransferJob] = {}

        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(6, 4, 6, 4)
        layout.setSpacing(4)

        # Controls + Overall bar
        top = QHBoxLayout()
        self.btn_pause = QPushButton("⏸ Pause")
        self.btn_pause.clicked.connect(self.pause_clicked)
        self.btn_resume = QPushButton("▶ Resume")
        self.btn_resume.clicked.connect(self.resume_clicked)
        self.btn_abort = QPushButton("⛔ Abort")
        self.btn_abort.setObjectName("DangerBtn")
        self.btn_abort.clicked.connect(self.abort_clicked)
        self.btn_clear = QPushButton("Clear Finished")
        self.btn_clear.clicked.connect(self.clear_finished)

        self.overall_bar = QProgressBar()
        self.overall_bar.setMinimumWidth(180)
        self.lbl_summary = QLabel("Ready")

        top.addWidget(self.btn_pause)
        top.addWidget(self.btn_resume)
        top.addWidget(self.btn_abort)
        top.addWidget(self.btn_clear)
        top.addWidget(self.overall_bar, 1)
        top.addWidget(self.lbl_summary)
        layout.addLayout(top)

        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(
            ["File", "Direction", "Progress", "Status", "Speed", "ETA", "Compression"]
        )
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in range(1, 7):
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        self.table.setMaximumHeight(165)
        layout.addWidget(self.table)

        self.setWidget(body)

    def add_job(self, job: TransferJob) -> None:
        self._jobs[job.job_id] = job
        row = self.table.rowCount()
        self.table.insertRow(row)
        self._row_by_id[job.job_id] = row
        self.table.setItem(row, 0, QTableWidgetItem(job.dst if job.direction == "UPLOAD" else job.src))
        self.table.setItem(row, 1, QTableWidgetItem("⬆ Upload" if job.direction == "UPLOAD" else "⬇ Download"))
        for col in range(2, 7):
            self.table.setItem(row, col, QTableWidgetItem("-"))
        self.update_job(job)

    def update_job(self, job: TransferJob) -> None:
        self._jobs[job.job_id] = job
        row = self._row_by_id.get(job.job_id)
        if row is None:
            self.add_job(job)
            return

        tot = max(1, job.total_bytes)
        pct = min(100, int((job.done_bytes / tot) * 100)) if job.total_bytes > 0 else (100 if job.status == "Completed" else 0)
        prog_s = f"{pct}% ({format_size(job.done_bytes)} / {format_size(job.total_bytes)})"
        spd_s = f"{format_size(int(job.speed_bps))}/s" if job.speed_bps > 0 else "-"
        eta_s = _fmt_eta(job.eta_seconds)
        ratio_s = f"{job.compression_ratio * 100:.0f}%" if job.compression_ratio < 0.99 else "Raw (100%)"
        status_s = f"{job.status}" + (f": {job.error}" if job.error else "")

        self.table.item(row, 2).setText(prog_s)
        self.table.item(row, 3).setText(status_s)
        self.table.item(row, 4).setText(spd_s)
        self.table.item(row, 5).setText(eta_s)
        self.table.item(row, 6).setText(ratio_s)
        self._refresh_overall()

    def _refresh_overall(self) -> None:
        active_jobs = [j for j in self._jobs.values() if j.status in ("Queued", "Running", "Paused")]
        if not active_jobs:
            # Show 100% if all completed cleanly, else 0
            any_done = any(j.status == "Completed" for j in self._jobs.values())
            self.overall_bar.setValue(100 if any_done else 0)
            self.lbl_summary.setText("Completed" if any_done else "Ready")
            return
        tot = sum(max(1, j.total_bytes) for j in self._jobs.values() if j.status in ("Queued", "Running", "Paused", "Completed"))
        done = sum(j.done_bytes for j in self._jobs.values() if j.status in ("Queued", "Running", "Paused", "Completed"))
        pct = min(100, int((done / max(1, tot)) * 100))
        self.overall_bar.setValue(pct)
        running = next((j for j in active_jobs if j.status in ("Running", "Paused")), active_jobs[0])
        spd_s = f"{format_size(int(running.speed_bps))}/s" if running.speed_bps > 0 else "-"
        self.lbl_summary.setText(f"{len(active_jobs)} active | {spd_s} | ETA {_fmt_eta(running.eta_seconds)}")

    def clear_finished(self) -> None:
        keep = {jid: j for jid, j in self._jobs.items() if j.status in ("Queued", "Running", "Paused")}
        self._jobs = keep
        self._row_by_id.clear()
        self.table.setRowCount(0)
        for j in list(self._jobs.values()):
            self.add_job(j)
        self._refresh_overall()
