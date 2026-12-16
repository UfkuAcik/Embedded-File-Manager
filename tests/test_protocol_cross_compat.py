"""Cross-layer protocol compatibility check (PROTOCOL.md <-> Arduino C++ <-> Python <-> Web JS)."""

from __future__ import annotations

import importlib
import os
import re
from typing import Dict

from efm_core.protocol import (
    CapFlag,
    CmdId,
    ErrCode,
    FLAG_COMPRESSED,
    FLAG_HAS_MORE,
    FLAG_IS_ACK,
    FLAG_IS_NACK,
)

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _read(rel: str) -> str:
    with open(os.path.join(ROOT, rel), "r", encoding="utf-8") as fh:
        return fh.read()


def _parse_int(expr: str) -> int:
    expr = expr.strip().strip("`").rstrip(",;").strip()
    m = re.match(r"^\(?\s*1U?L?\s*<<\s*(\d+)\s*\)?$", expr, re.IGNORECASE)
    if m:
        return 1 << int(m.group(1))
    m_num = re.match(r"^(0x[0-9a-fA-F]+|\d+)[uUlL]*$", expr)
    if m_num:
        return int(m_num.group(1), 0)
    raise ValueError(f"Unsupported constant expr: {expr!r}")


def _extract_c_enum_by_value(src: str, enum_name: str, prefix: str) -> Dict[int, str]:
    m = re.search(rf"(?:enum|typedef enum)\s+{re.escape(enum_name)}[^{{]*\{{(.*?)\}}", src, re.DOTALL)
    assert m, f"Enum {enum_name} not found"
    out: Dict[int, str] = {}
    for line in m.group(1).splitlines():
        line = line.split("//")[0].split("/*")[0].strip()
        if not line or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if k.startswith(prefix):
            out[_parse_int(v)] = k[len(prefix) :]
    return out


def _extract_c_defines_by_value(src: str, prefix: str) -> Dict[int, str]:
    out: Dict[int, str] = {}
    for m in re.finditer(rf"^\s*#define\s+({re.escape(prefix)}[A-Z0-9_]+)\s+(.+?)\s*$", src, re.MULTILINE):
        out[_parse_int(m.group(2))] = m.group(1)[len(prefix) :]
    return out


def _extract_js_object(src: str, obj_name: str) -> Dict[int, str]:
    m = re.search(rf"export const {re.escape(obj_name)}\s*=\s*Object\.freeze\(\{{(.*?)\}}\);", src, re.DOTALL)
    assert m, f"JS Object {obj_name} not found"
    out: Dict[int, str] = {}
    for line in m.group(1).splitlines():
        line = line.split("//")[0].strip().rstrip(",")
        if not line or ":" not in line:
            continue
        k, v = line.split(":", 1)
        out[_parse_int(v)] = k.strip()
    return out


def _extract_md_table(doc: str, section_heading: str, key_col: int, val_col: int) -> Dict[int, str]:
    idx = doc.find(section_heading)
    assert idx >= 0, f"Heading {section_heading!r} not found in PROTOCOL.md"
    sub = doc[idx:]
    next_h = re.search(r"\n##\s+", sub[len(section_heading) :])
    if next_h:
        sub = sub[: len(section_heading) + next_h.start()]

    out: Dict[int, str] = {}
    for line in sub.splitlines():
        s = line.strip()
        if not s.startswith("|") or s.startswith("|---") or s.startswith("| Value") or s.startswith("| Flag") or s.startswith("| Bit"):
            continue
        cells = [c.strip().strip("`") for c in s.strip("|").split("|")]
        if len(cells) <= max(key_col, val_col):
            continue
        name = cells[key_col]
        val = _parse_int(cells[val_col])
        out[val] = name
    return out


def test_cross_layer_flags_opcodes_errors_caps() -> None:
    doc = _read("docs/PROTOCOL.md")
    cpp_proto = _read("firmware/src/efm_protocol.h")
    cpp_stor = _read("firmware/src/efm_storage.h")
    cpp_hal = _read("firmware/src/efm_hal.h")
    js = _read("web_client/js/protocol.js")

    # 1. VERSION_FLAGS bits (4 flags)
    py_flags = {
        FLAG_IS_NACK: "IS_NACK",
        FLAG_IS_ACK: "IS_ACK",
        FLAG_HAS_MORE: "HAS_MORE",
        FLAG_COMPRESSED: "COMPRESSED",
    }
    cpp_flags = _extract_c_defines_by_value(cpp_proto, "EFM_FLAG_")
    js_flags = {
        _parse_int(m.group(2)): m.group(1)[len("FLAG_") :]
        for m in re.finditer(r"^\s*export const (FLAG_[A-Z0-9_]+)\s*=\s*(.+?);", js, re.MULTILINE)
    }
    doc_flags = {
        v: k[len("FLAG_") :] if k.startswith("FLAG_") else k
        for v, k in _extract_md_table(doc, "### Frame Flags", key_col=0, val_col=1).items()
    }
    assert len(py_flags) == 4
    assert cpp_flags == py_flags
    assert js_flags == py_flags
    assert doc_flags == py_flags

    # 2. Command opcodes (30 commands)
    py_cmds = {int(c): c.name for c in CmdId}
    cpp_cmds = _extract_c_enum_by_value(cpp_proto, "EfmCmdId", "EFM_CMD_")
    js_cmds = _extract_js_object(js, "CmdId")
    doc_cmds = _extract_md_table(doc, "## 2. Command Opcodes", key_col=1, val_col=0)
    assert len(py_cmds) == 30
    assert cpp_cmds == py_cmds
    assert js_cmds == py_cmds
    assert doc_cmds == py_cmds

    # 3. Error codes (16 error codes)
    py_errs = {int(e): e.name for e in ErrCode}
    cpp_errs = _extract_c_enum_by_value(cpp_stor, "EfmErrCode", "EFM_ERR_")
    js_errs = _extract_js_object(js, "ErrCode")
    doc_errs = _extract_md_table(doc, "## 3. Error Codes", key_col=1, val_col=0)
    assert len(py_errs) == 16
    assert cpp_errs == py_errs
    assert js_errs == py_errs
    assert doc_errs == py_errs

    # 4. Capability flags (17 capabilities)
    py_caps = {int(c): c.name for c in CapFlag}
    cpp_caps = _extract_c_defines_by_value(cpp_hal, "EFM_CAP_")
    js_caps = _extract_js_object(js, "CapFlag")
    doc_caps = _extract_md_table(doc, "## 4. Capability Bitmask", key_col=2, val_col=1)
    assert len(py_caps) == 17
    assert cpp_caps == py_caps
    assert js_caps == py_caps
    assert doc_caps == py_caps


def test_cli_lean_core_commands_and_help() -> None:
    import argparse

    cli_mod = importlib.import_module("efm_cli.main")
    parser = cli_mod.build_parser()
    top_help = parser.format_help()
    assert "Embedded File Manager" in top_help

    expected_cmds = {
        "discover", "info", "ls", "push", "pull", "sync", "rm", "mkdir",
        "mv", "cp", "search", "hash", "tail", "ota", "unmount", "remount",
        "monitor", "mount", "watch",
    }
    pruned_cmds = {
        "bench", "fleet", "nvs", "rpc", "factory", "keygen", "sign-ota", "raw",
        "sd-health", "part", "plot", "decode-crash", "i2c", "gpio", "adc", "rtos",
        "blackbox", "nodes", "ota-status", "ota-confirm", "relay", "stress", "delta-push",
    }

    sub_act = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    actual_cmds = set(sub_act.choices.keys())
    assert actual_cmds == expected_cmds
    assert actual_cmds.isdisjoint(pruned_cmds)

    # Confirm `push` exposes --delta, --atomic, --resume, --no-compress
    push_help = sub_act.choices["push"].format_help()
    for flag in ("--delta", "--atomic", "--resume", "--no-compress"):
        assert flag in push_help

    def _walk(p: argparse.ArgumentParser) -> None:
        for action in p._actions:
            if isinstance(action, argparse._SubParsersAction):
                for sub_p in action.choices.values():
                    assert isinstance(sub_p.format_help(), str)
                    _walk(sub_p)

    _walk(parser)
