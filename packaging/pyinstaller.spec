# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller specification for Embedded File Manager Desktop Suite."""

import os
from PyInstaller.utils.hooks import collect_submodules

spec_dir = os.path.dirname(os.path.abspath(SPEC))
repo_dir = os.path.abspath(os.path.join(spec_dir, ".."))
py_dir = os.path.join(repo_dir, "python")

hiddenimports = (
    collect_submodules("efm_core")
    + collect_submodules("efm_cli")
    + collect_submodules("efm_gui")
    + ["serial.tools.list_ports", "PIL.Image"]
)

a = Analysis(
    [os.path.join(py_dir, "efm_gui", "main.py")],
    pathex=[py_dir],
    binaries=[],
    datas=[
        (os.path.join(repo_dir, "web_client"), "web_client"),
    ],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="EmbeddedFileManager",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="EmbeddedFileManager",
)
