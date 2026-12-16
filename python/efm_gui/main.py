"""PyQt6 application entry point (`efm-gui`)."""

from __future__ import annotations

import argparse
import sys
from typing import Optional

from PyQt6.QtWidgets import QApplication

from efm_core import MockDevice
from .main_window import MainWindow
from .theme import DARK_QSS


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="efm-gui", description="Embedded File Manager Desktop GUI")
    parser.add_argument("--mock", action="store_true", help="Start pre-connected to an in-memory MockDevice")
    args, qt_args = parser.parse_known_args(argv)

    app = QApplication([sys.argv[0]] + qt_args)
    app.setApplicationName("Embedded File Manager")
    app.setStyleSheet(DARK_QSS)

    mock_dev = MockDevice() if args.mock else None
    window = MainWindow(mock_device=mock_dev)
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
