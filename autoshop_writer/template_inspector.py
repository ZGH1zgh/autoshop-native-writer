# -*- coding: utf-8 -*-
"""Inspect any AutoShop project directory or .hcpp archive as a reusable template.

Extracts:
  - Target controller model (GCMModal), HardwareFile, AutoShop ProjVersion
  - All .FB and .FC blocks with exact pin direction, data type, initial value, and comments
  - All .stru structure definitions and member layouts
  - All user .gvt global variable tables and variable counts/types
  - Hardware configs present (EtherCat.dat, GL20ModuleCfg.data, etc.)
  - .hcpp archive sync status (when present)
"""

from __future__ import annotations

from pathlib import Path
import shutil
import tempfile
import xml.etree.ElementTree as ET

from . import hcpptool
from . import native_helpers as nh
from . import native_ld as ld


TYPE_CODE_NAMES = {
    1: "BOOL",
    2: "BYTE",
    4: "INT",
    8: "WORD",
    16: "DINT",
    32: "REAL",
    64: "STRUCT",
    128: "ARRAY",
    256: "FB_INSTANCE",
    1024: "POINTER",
}

CATEGORY_NAMES = {
    0: "VAR",
    1: "VAR_INPUT",
    2: "VAR_OUTPUT",
    3: "VAR_IN_OUT",
}

SYSTEM_GVT_PREFIXES = ("SYS_", "_SYS_")


def format_type(type_str: str, code: int) -> str:
    if type_str:
        return type_str
    return TYPE_CODE_NAMES.get(code, f"TYPE_{code}")


def read_block_interface(path: Path) -> dict:
    """Read full variable/pin interface of a native .FB or .FC binary."""
    raw = path.read_bytes()
    suffix = path.suffix.lower()
    vars_out = []
    if suffix == ".fc":
        r = ld.Reader(raw, 217)
        block_name = r.s()
        r.take(4)
        for _ in range(r.i()):
            t = r.s()
            code = r.i()
            name = r.s()
            comment = r.s()
            cat = r.i()
            r.i()
            r.i()
            vars_out.append(
                {
                    "name": name,
                    "direction": CATEGORY_NAMES.get(cat, f"CAT_{cat}"),
                    "type": format_type(t, code),
                    "code": code,
                    "initial": "",
                    "comment": comment,
                }
            )
    else:
        block_name, _flags, vs, _end = ld.fb_vars(raw)
        for v in vs:
            vars_out.append(
                {
                    "name": v["name"],
                    "direction": CATEGORY_NAMES.get(v["category"], f"CAT_{v['category']}"),
                    "type": format_type(v["type"], v["code"]),
                    "code": v["code"],
                    "initial": v["initial"],
                    "comment": v["comment"],
                }
            )
    nets = nh.nets(path)
    return {
        "file": path.name,
        "kind": suffix.lstrip(".").upper(),
        "name": block_name or path.stem,
        "network_count": len(nets),
        "variables": vars_out,
    }


def _inspect_directory(proj: Path, source_label: str) -> dict:
    hcps = sorted(proj.glob("*.hcp"))
    if not hcps:
        raise FileNotFoundError(f"未在目录中找到 .hcp 工程文件: {proj}")
    hcp = hcps[0]
    root = ET.fromstring(nh.decode_metadata(hcp.read_bytes()))

    meta = {
        "project_file": hcp.name,
        "controller_model": root.findtext("GCMModal") or "",
        "hardware_file": root.findtext("HardwareFile") or "",
        "autoshop_version": root.findtext("ProjVersion") or "",
        "project_desc": root.findtext("ProjectDesc") or "",
        "registered_files": len(root.findall("file")),
    }

    structures = []
    for sf in sorted(proj.glob("*.stru")):
        fields = nh.stdef(sf)
        structures.append(
            {
                "file": sf.name,
                "name": sf.stem,
                "fields": [
                    {
                        "name": fnm,
                        "type": format_type(ft, fcode),
                        "code": fcode,
                        "comment": fcmt,
                    }
                    for ft, fcode, fnm, fcmt in fields
                ],
            }
        )

    blocks = []
    for bf in sorted([*proj.glob("*.FB"), *proj.glob("*.fb"), *proj.glob("*.FC"), *proj.glob("*.fc")]):
        # Deduplicate on case-insensitive filesystems (Windows)
        if any(b["file"].lower() == bf.name.lower() for b in blocks):
            continue
        blocks.append(read_block_interface(bf))

    gvts = []
    for gf in sorted(proj.glob("*.gvt")):
        if gf.name.upper().startswith(SYSTEM_GVT_PREFIXES):
            continue
        rows = nh.gv(gf)
        gvts.append(
            {
                "file": gf.name,
                "name": gf.stem,
                "var_count": len(rows),
                "variables": [
                    {
                        "name": nm,
                        "type": kind_name or TYPE_CODE_NAMES.get(k, f"TYPE_{k}"),
                        "code": k,
                        "retain": ret == 2,
                        "comment": note,
                    }
                    for nm, k, ret, _alias, note, kind_name in rows
                ],
            }
        )

    programs = []
    for lf in sorted(proj.glob("*.LD")):
        if any(p["file"].lower() == lf.name.lower() for p in programs):
            continue
        programs.append({"file": lf.name, "name": lf.stem, "network_count": len(nh.nets(lf))})

    hw_configs = [
        fn
        for fn in ("EtherCat.dat", "GL20ModuleCfg.data", "EIP.dat", "OpcUAServer.dat", "TcpModbusConfig.cfg")
        if (proj / fn).is_file()
    ]

    hcpps = sorted(proj.glob("*.hcpp"))
    hcpp_status = {"present": bool(hcpps), "file": hcpps[0].name if hcpps else None, "members": 0, "out_of_sync": []}
    if hcpps:
        c = hcpptool.Container.load(str(hcpps[0]))
        hcpp_status["members"] = len(c.members)
        for m in c.members:
            p = proj / m.name
            if p.is_file() and p.read_bytes() != m.data:
                hcpp_status["out_of_sync"].append(m.name)

    return {
        "source": source_label,
        "metadata": meta,
        "hardware_configs": hw_configs,
        "hcpp": hcpp_status,
        "structures": structures,
        "blocks": blocks,
        "gvts": gvts,
        "programs": programs,
    }


def inspect_template(target: Path | str) -> dict:
    """Inspect either an AutoShop project directory or a single .hcpp archive."""
    p = Path(target).resolve()
    if p.is_dir():
        return _inspect_directory(p, str(p))
    if p.is_file() and p.suffix.lower() == ".hcpp":
        tmp = Path(tempfile.mkdtemp(prefix="autoshop-inspect-"))
        try:
            c = hcpptool.Container.load(str(p))
            for m in c.members:
                safe = m.name.replace("/", "_").replace("\\", "_")
                (tmp / safe).write_bytes(m.data)
            info = _inspect_directory(tmp, str(p))
            info["hcpp"] = {"present": True, "file": p.name, "members": len(c.members), "out_of_sync": []}
            return info
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    raise FileNotFoundError(f"目标既不是工程目录也不是 .hcpp 文件: {target}")


def render_template_markdown(info: dict) -> str:
    """Render inspected template metadata and block/struct interfaces as concise Markdown."""
    m = info["metadata"]
    lines = [
        f"# AutoShop 模板接口清单：`{m['project_file']}`",
        "",
        f"- **来源**：`{info['source']}`",
        f"- **机型 (`GCMModal`)**：`{m['controller_model']}`（硬件文件 `{m['hardware_file']}`）",
        f"- **AutoShop 版本**：`{m['autoshop_version']}`",
        f"- **硬件组态**：{', '.join(f'`{x}`' for x in info['hardware_configs']) or '无'}",
        f"- **归档状态**：{'存在 `' + info['hcpp']['file'] + '` (' + str(info['hcpp']['members']) + ' 成员)' if info['hcpp']['present'] else '无 .hcpp'}",
        "",
    ]

    if info["structures"]:
        lines.append(f"## 结构体（{len(info['structures'])} 个）")
        lines.append("")
        for s in info["structures"]:
            lines.append(f"### `{s['name']}` (`{s['file']}`)")
            lines.append("| 成员名 | 类型 | 注释 |")
            lines.append("| --- | --- | --- |")
            for f in s["fields"]:
                lines.append(f"| `{f['name']}` | `{f['type']}` | {f['comment']} |")
            lines.append("")

    if info["blocks"]:
        lines.append(f"## 功能块与函数（{len(info['blocks'])} 个）")
        lines.append("")
        for b in info["blocks"]:
            lines.append(f"### `{b['name']}` (`{b['file']}`, {b['network_count']} 网络)")
            pins = [v for v in b["variables"] if v["direction"] != "VAR"]
            locals_cnt = len(b["variables"]) - len(pins)
            if pins:
                lines.append("| 方向 | 引脚名 | 类型 | 注释 |")
                lines.append("| --- | --- | --- | --- |")
                for v in pins:
                    lines.append(f"| `{v['direction']}` | `{v['name']}` | `{v['type']}` | {v['comment']} |")
            lines.append(f"- 局部变量数：{locals_cnt}")
            lines.append("")

    if info["gvts"]:
        lines.append(f"## 用户全局变量表（{len(info['gvts'])} 张）")
        lines.append("")
        for g in info["gvts"]:
            sample = ", ".join(f"`{v['name']}`" for v in g["variables"][:8])
            if g["var_count"] > 8:
                sample += f" 等共 {g['var_count']} 项"
            lines.append(f"- **`{g['file']}`**（{g['var_count']} 项）：{sample}")
        lines.append("")

    if info["programs"]:
        lines.append(f"## 梯形图程序（{len(info['programs'])} 个）")
        lines.append("")
        for prg in info["programs"]:
            lines.append(f"- `{prg['file']}`（{prg['network_count']} 网络）")
        lines.append("")

    return "\n".join(lines)
