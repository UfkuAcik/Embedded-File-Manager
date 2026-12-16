"""Modern dark theme QSS and shared GUI helpers."""

from __future__ import annotations

DARK_QSS = """
QMainWindow, QDialog, QWidget {
    background-color: #1e1f22;
    color: #dfe1e5;
    font-family: "Segoe UI", "Inter", sans-serif;
    font-size: 13px;
}
QLabel {
    background-color: transparent;
}
QMenuBar {
    background-color: #2b2d30;
    color: #dfe1e5;
    border-bottom: 1px solid #393b40;
}
QMenuBar::item:selected, QMenu::item:selected {
    background-color: #2e436e;
}
QMenu {
    background-color: #2b2d30;
    border: 1px solid #43454a;
}
QToolBar {
    background-color: #2b2d30;
    border-bottom: 1px solid #393b40;
    spacing: 3px;
    padding: 3px 4px;
}
QToolBar QToolButton {
    padding: 4px 6px;
    border-radius: 4px;
}
QToolBar QToolButton:hover {
    background-color: #35373c;
}
QToolBar QToolButton:checked {
    background-color: #2e436e;
}
QFrame#PanelCard {
    background-color: #25262a;
    border: 1px solid #393b40;
    border-radius: 6px;
}
QGroupBox {
    background-color: #25262a;
    border: 1px solid #393b40;
    border-radius: 6px;
    margin-top: 14px;
    padding: 16px 10px 10px 10px;
}
QGroupBox::title {
    subcontrol-origin: margin;
    subcontrol-position: top left;
    top: 4px;
    left: 12px;
    padding: 0 6px;
    background-color: #1e1f22;
    color: #9da0a8;
    font-weight: 600;
}
QTreeWidget, QListWidget, QTableWidget, QPlainTextEdit, QTextEdit {
    background-color: #1e1f22;
    color: #dfe1e5;
    border: 1px solid #393b40;
    border-radius: 4px;
    selection-background-color: #2e436e;
    selection-color: #ffffff;
    alternate-background-color: #232428;
}
QHeaderView::section {
    background-color: #2b2d30;
    color: #bcbec4;
    padding: 5px 8px;
    border: none;
    border-right: 1px solid #393b40;
    border-bottom: 1px solid #393b40;
    font-weight: 600;
}
QPushButton {
    background-color: #35373c;
    color: #dfe1e5;
    padding: 5px 12px;
    border-radius: 4px;
    border: 1px solid #494b52;
}
QPushButton:hover {
    background-color: #43454a;
    border-color: #5b5e66;
}
QPushButton:pressed {
    background-color: #2e436e;
}
QPushButton:disabled {
    background-color: #26272b;
    color: #6b6e75;
    border-color: #33353a;
}
QPushButton[iconBtn="true"] {
    padding: 0px;
    min-width: 28px;
    min-height: 26px;
    font-size: 14px;
}
QPushButton#PrimaryBtn {
    background-color: #0e639c;
    border-color: #1177bb;
    color: #ffffff;
    font-weight: 600;
}
QPushButton#PrimaryBtn:hover {
    background-color: #1177bb;
}
QPushButton#DangerBtn {
    background-color: #8c2d2d;
    border-color: #a83838;
    color: #ffffff;
}
QPushButton#DangerBtn:hover {
    background-color: #a83838;
}
QComboBox, QLineEdit, QSpinBox {
    background-color: #2b2d30;
    color: #dfe1e5;
    padding: 4px 8px;
    border: 1px solid #43454a;
    border-radius: 4px;
}
QComboBox:focus, QLineEdit:focus, QSpinBox:focus {
    border-color: #3574f0;
}
QProgressBar {
    text-align: center;
    color: #ffffff;
    background-color: #2b2d30;
    border: 1px solid #393b40;
    border-radius: 4px;
    height: 18px;
}
QProgressBar::chunk {
    background-color: #3574f0;
    border-radius: 3px;
}
QStatusBar {
    background-color: #2b2d30;
    border-top: 1px solid #393b40;
    color: #bcbec4;
}
QSplitter::handle {
    background-color: #393b40;
    width: 3px;
    height: 3px;
}
QCheckBox {
    spacing: 6px;
}
QDockWidget::title {
    background-color: #2b2d30;
    color: #dfe1e5;
    padding: 5px 8px;
    border-bottom: 1px solid #393b40;
    font-weight: 600;
}
QTabBar::tab {
    background-color: #2b2d30;
    color: #9da0a8;
    padding: 6px 14px;
    border: 1px solid #393b40;
    border-bottom: none;
    margin-right: 2px;
}
QTabBar::tab:selected {
    background-color: #1e1f22;
    color: #ffffff;
    border-top: 2px solid #3574f0;
    font-weight: 600;
}
QTabBar::tab:hover:!selected {
    background-color: #35373c;
    color: #dfe1e5;
}
"""


def format_size(n: int) -> str:
    val = float(max(0, int(n)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0:
            return f"{int(val)} B" if unit == "B" else f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{val:.2f} PB"
