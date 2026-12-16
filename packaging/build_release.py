"""Release verification, manifest synchronization check, wheel & GUI binary builder."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXPECTED_VERSION = "5.0.0"


def check_manifests(expected_version: str = EXPECTED_VERSION) -> bool:
    checks = []

    # 1. python/pyproject.toml
    py_toml = (ROOT / "python" / "pyproject.toml").read_text(encoding="utf-8")
    m_py = re.search(r'(?m)^version\s*=\s*"([^"]+)"', py_toml)
    py_ver = m_py.group(1) if m_py else "MISSING"
    checks.append(("python/pyproject.toml", py_ver))

    # 2. firmware/library.properties
    lib_props = (ROOT / "firmware" / "library.properties").read_text(encoding="utf-8")
    m_lp = re.search(r"(?m)^version=([^\s]+)", lib_props)
    lp_ver = m_lp.group(1) if m_lp else "MISSING"
    checks.append(("firmware/library.properties", lp_ver))

    # 3. firmware/library.json
    lib_json = json.loads((ROOT / "firmware" / "library.json").read_text(encoding="utf-8"))
    checks.append(("firmware/library.json", str(lib_json.get("version", "MISSING"))))

    ok = True
    for name, found in checks:
        match = found == expected_version
        status = "OK" if match else f"MISMATCH (expected {expected_version})"
        print(f"  {name:34s} -> {found:10s} [{status}]")
        if not match:
            ok = False

    # Validate entry points in pyproject.toml
    for needle in ('efm = "efm_cli.main:main"', 'efm-gui = "efm_gui.main:main"'):
        if needle not in py_toml:
            print(f"  MISSING pyproject entry: {needle}")
            ok = False

    return ok


def build_wheel() -> None:
    subprocess.run([sys.executable, "-m", "build", str(ROOT / "python"), "--outdir", str(ROOT / "dist")], check=True)


def build_gui() -> None:
    subprocess.run(
        ["pyinstaller", "--noconfirm", "--distpath", str(ROOT / "dist"), "--workpath", str(ROOT / "build" / "pyinstaller"), str(ROOT / "packaging" / "pyinstaller.spec")],
        check=True,
    )


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="EFM release & manifest verification tool")
    ap.add_argument("--check-manifests", action="store_true", help="Verify all 3 package manifests share version 5.0.0")
    ap.add_argument("--expected", default=EXPECTED_VERSION)
    ap.add_argument("--build-wheel", action="store_true")
    ap.add_argument("--build-gui", action="store_true")
    args = ap.parse_args(argv)

    if args.check_manifests or (not args.build_wheel and not args.build_gui):
        print("Checking package manifests:")
        if not check_manifests(args.expected):
            return 1
    if args.build_wheel:
        build_wheel()
    if args.build_gui:
        build_gui()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
