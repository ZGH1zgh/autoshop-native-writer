# -*- coding: utf-8 -*-
"""High-level native writer API for Inovance AutoShop V4.12 (Easy521 / H5U).

Zero external dependencies (Python standard library + bundled native binary codecs).
Supports generating complete, compilable AutoShop projects from either the clean
blank Easy521-0808TN base or the Easy521 standard PLC template:
  - Global variable tables (.gvt): scalar, struct, primitive array, struct array, RETAIN
  - Structures (.stru): IO bit-group structures and custom structures
  - Native Function Blocks (.FB) & Functions (.FC): variable declarations + ladder body
  - FB Instance table (功能块实例.fbi)
  - Ladder programs (MAIN.LD & subroutines .LD) with width audit (<= col 18 default)
  - Project tree (folder.txt) with CRLF & UTF-8
  - Project metadata (.hcp) XML registration (MaxFileID / MaxSubID / POUID)
  - Archive container (.hcpp) sync, byte-identical roundtrip & unpack verification
"""

from __future__ import annotations

from copy import deepcopy
from enum import IntEnum
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import tempfile
import xml.etree.ElementTree as ET
import zlib

from . import hcpptool
from . import native_helpers as nh
from . import native_ld as ld


DEFAULT_ARRAY_TAIL = struct.pack("<III", 0, 1, 1)
GVT_FORBIDDEN_COMMENT_RE = re.compile(r"[\(\)\[\],]|:=|\x07")


class DataType(IntEnum):
    """AutoShop native binary data type codes."""

    BOOL = 1
    INT = 4
    DINT = 16
    REAL = 32
    STRUCT = 64
    ARRAY = 128
    FB_INSTANCE = 256
    POINTER = 1024


class VarCategory(IntEnum):
    """Variable declaration category codes inside .FB / .FC files."""

    LOCAL = 0
    INPUT = 1
    OUTPUT = 2
    IN_OUT = 3


class NodeKind(IntEnum):
    """AutoShop native .LD ladder node kind codes."""

    NO = 0          # 常开触点 (LD / AND)
    NC = 1          # 常闭触点 (LDI / ANI)
    RISING = 2      # 上升沿触点 (LDP / ANDP)
    FALLING = 3     # 下降沿触点 (LDF / ANDF)
    INSTR = 5       # 普通指令 / 动作 (CALL / MOV / SET / RST / ...)
    COIL = 6        # 输出线圈 (OUT)
    WIRE_H = 7      # 水平连线占位
    WIRE_V = 8      # 垂直分支连线占位
    COMPARE = 10    # 比较触点指令 (LD= / FLDD<= / ...)
    COMMENT = 11    # 网络注释头
    TIMER = 14      # 多引脚标准指令块 (TON / TOF / TONR)
    FB_CALL = 15    # 图形功能块调用 (CALL_FB)
    FC_CALL = 16    # 图形函数调用 (CALL_FC)


def get_repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def get_reference_dir() -> Path:
    return get_repo_root() / "templates" / "reference"


def get_standard_template_dir() -> Path:
    return get_repo_root() / "templates" / "easy521-standard-plc"


def load_template_config(config_path: Path | str | None = None) -> dict[str, Path]:
    """Load optional autoshop.template.json config (resolved relative to config file)."""
    candidates: list[Path] = []
    if config_path is not None:
        candidates.append(Path(config_path))
    else:
        env_cfg = os.environ.get("AUTOSHOP_TEMPLATE_CONFIG", "").strip()
        if env_cfg:
            candidates.append(Path(env_cfg))
        candidates.append(Path.cwd() / "autoshop.template.json")

    for cfg_file in candidates:
        if cfg_file.is_file():
            raw = json.loads(cfg_file.read_text(encoding="utf-8"))
            base = cfg_file.resolve().parent
            out: dict[str, Path] = {}
            for key in ("base_dir", "seed_hcpp", "standard_template_dir"):
                val = raw.get(key)
                if val:
                    p = Path(val)
                    out[key] = p if p.is_absolute() else (base / p).resolve()
            return out
    return {}


def resolve_template_paths(
    *,
    base_dir: Path | str | None = None,
    seed_hcpp: Path | str | None = None,
    standard_template_dir: Path | str | None = None,
    config_path: Path | str | None = None,
) -> dict[str, Path]:
    """Resolve template paths with 3-tier precedence: explicit > env/config > bundled defaults."""
    cfg = load_template_config(config_path)

    def pick(explicit: Path | str | None, env_key: str, cfg_key: str, default: Path) -> Path:
        if explicit is not None:
            return Path(explicit).resolve()
        env_val = os.environ.get(env_key, "").strip()
        if env_val:
            return Path(env_val).resolve()
        if cfg_key in cfg:
            return cfg[cfg_key]
        return default

    resolved_base = pick(base_dir, "AUTOSHOP_BASE_DIR", "base_dir", get_reference_dir() / "blank-easy521")
    resolved_std = pick(standard_template_dir, "AUTOSHOP_TEMPLATE_DIR", "standard_template_dir", get_standard_template_dir())
    # If custom base_dir has a matching .hcpp and user did not specify seed_hcpp, prefer base's .hcpp
    default_seed = get_reference_dir() / "blank-easy521-seed.hcpp"
    if seed_hcpp is None and not os.environ.get("AUTOSHOP_SEED_HCPP", "").strip() and "seed_hcpp" not in cfg:
        if resolved_base.is_file() and resolved_base.suffix.lower() == ".hcpp":
            default_seed = resolved_base
        elif resolved_base.is_dir():
            base_hcpps = sorted(resolved_base.glob("*.hcpp"))
            if base_hcpps:
                default_seed = base_hcpps[0]
    resolved_seed = pick(seed_hcpp, "AUTOSHOP_SEED_HCPP", "seed_hcpp", default_seed)

    return {
        "base_dir": resolved_base,
        "seed_hcpp": resolved_seed,
        "standard_template_dir": resolved_std,
    }


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def validate_gvt_comment(comment: str, *, allow_empty: bool = False) -> str:
    """Validate that a .gvt comment avoids AutoShop's initializer delimiter characters."""
    text = (comment or "").strip()
    if not text and not allow_empty:
        raise ValueError("GVT comment must not be empty")
    if GVT_FORBIDDEN_COMMENT_RE.search(text):
        raise ValueError(
            f"GVT comment contains forbidden delimiter characters () [] , := or \\x07: {text!r}. "
            "Use spaces instead (e.g. '启动按钮 X0')."
        )
    return text


# ---------------------------------------------------------------------------
# Ladder node builders
# ---------------------------------------------------------------------------

def contact(name: str) -> dict:
    return {"kind": int(NodeKind.NO), "text": name}


def nc_contact(name: str) -> dict:
    return {"kind": int(NodeKind.NC), "text": name}


def rising_contact(name: str) -> dict:
    return {"kind": int(NodeKind.RISING), "text": name}


def falling_contact(name: str) -> dict:
    return {"kind": int(NodeKind.FALLING), "text": name}


def compare_contact(expr: str) -> dict:
    return {"kind": int(NodeKind.COMPARE), "text": expr}


def coil(target: str) -> dict:
    return {"kind": int(NodeKind.COIL), "text": target}


def instruction(text: str) -> dict:
    return {"kind": int(NodeKind.INSTR), "text": text}


def timer_node(instr: str, pt: str, q_var: str, *, reset: str = "-", et: str = "-") -> dict:
    """Construct a native Easy521 timer block node (e.g. instr='TONR'/'TOFR', pt='K500')."""
    # Native AutoShop timer box width is 4 for normal operands and 5 only for long right-side names (>18 chars).
    # Overshooting width causes AutoShop paste to backfill a stray trailing WIRE_H (kind=7) cell.
    width = 5 if max(len(q_var), len(et)) > 18 else 4
    return {
        "kind": int(NodeKind.TIMER),
        "text": f"{instr} {pt} {reset} {q_var} {et}",
        "width": width,
        "height": 6,
        "extra": {
            "version": "0.02",
            "en": "IN",
            "ins": 2,
            "outs": 2,
            "strings": [instr, pt, reset, q_var, et, "PT|1|0", "R|1|0", "Q|1|1", "ET|1|1"],
        },
    }


MC_BLOCK_SPECS: dict[str, dict[str, object]] = {
    "MC_Power": {
        "en": "Enable",
        "width": 5,
        "height": 10,
        "ins": ("Axis",),
        "outs": ("Status", "Busy", "Error", "ErrorID"),
    },
    "MC_Home": {
        "en": "Execute",
        "width": 5,
        "height": 10,
        "ins": ("Axis", "Position"),
        "outs": ("Done", "Busy", "CommandAborted", "Error", "ErrorID"),
    },
    "MC_MoveAbsolute": {
        "en": "Execute",
        "width": 6,
        "height": 14,
        "ins": ("Axis", "Position", "Velocity", "Acceleration", "Deceleration", "CurveType", "Direction"),
        "outs": ("Done", "Busy", "CommandAborted", "Error", "ErrorID"),
    },
    "MC_MoveRelative": {
        "en": "Execute",
        "width": 6,
        "height": 12,
        "ins": ("Axis", "Distance", "Velocity", "Acceleration", "Deceleration", "CurveType"),
        "outs": ("Done", "Busy", "CommandAborted", "Error", "ErrorID"),
    },
    "MC_MoveVelocity": {
        "en": "Execute",
        "width": 6,
        "height": 10,
        "ins": ("Axis", "Velocity", "Acceleration", "Deceleration", "CurveType"),
        "outs": ("InVelocity", "Busy", "CommandAborted", "Error", "ErrorID"),
    },
    "MC_Stop": {
        "en": "Execute",
        "width": 5,
        "height": 10,
        "ins": ("Axis", "Deceleration", "CurveType"),
        "outs": ("Done", "Busy", "Error", "ErrorID"),
    },
    "MC_Reset": {
        "en": "Execute",
        "width": 5,
        "height": 10,
        "ins": ("Axis",),
        "outs": ("Done", "Busy", "Error", "ErrorID"),
    },
    "MC_Jog": {
        "en": "Enable",
        "width": 5,
        "height": 14,
        "ins": ("Axis", "JogForward", "JogBackward", "Velocity", "Acceleration", "Deceleration", "CurveType"),
        "outs": ("Busy", "CommandAborted", "Error", "ErrorID"),
    },
    "MC_ReadActualPosition": {
        "en": "Enable",
        "width": 6,
        "height": 10,
        "ins": ("Axis",),
        "outs": ("Valid", "Busy", "Position", "Error", "ErrorID"),
    },
    "MC_ReadActualVelocity": {
        "en": "Enable",
        "width": 6,
        "height": 10,
        "ins": ("Axis",),
        "outs": ("Valid", "Busy", "Velocity", "Error", "ErrorID"),
    },
    "MC_ReadActualTorque": {
        "en": "Enable",
        "width": 6,
        "height": 10,
        "ins": ("Axis",),
        "outs": ("Valid", "Busy", "Torque", "Error", "ErrorID"),
    },
    "MC_ReadAxisError": {
        "en": "Enable",
        "width": 6,
        "height": 12,
        "ins": ("Axis",),
        "outs": ("Valid", "Busy", "ServoErrorID", "AxisErrorID", "Error", "ErrorID"),
    },
    "MC_SetPosition": {
        "en": "Execute",
        "width": 6,
        "height": 10,
        "ins": ("Axis", "Position", "Mode"),
        "outs": ("Done", "Busy", "Error", "ErrorID"),
    },
}


def mc_block(op_name: str, **pins: str) -> dict:
    """Construct a native Easy521 built-in PLCopen motion block (kind=14, zero custom FBs required).

    Example:
        mc_block("MC_Power", Axis="Axis_0", Status="axis0Powered", Error="axis0Err")
        mc_block("MC_Home", Axis="Axis_0", Position="E0.0", Done="axis0HomeDone")
        mc_block("MC_MoveAbsolute", Axis="Axis_0", Position="targetPos", Velocity="moveSpeed",
                 Acceleration="E500.0", Deceleration="E500.0", CurveType="K1", Direction="K0",
                 Done="moveDone", Busy="moveBusy")
    """
    spec = MC_BLOCK_SPECS.get(op_name)
    if spec is None:
        raise ValueError(f"Unsupported Easy521 MC block {op_name!r}; supported: {sorted(MC_BLOCK_SPECS)}")
    ins: tuple[str, ...] = spec["ins"]  # type: ignore[assignment]
    outs: tuple[str, ...] = spec["outs"]  # type: ignore[assignment]
    valid_pins = set(ins) | set(outs)
    unknown = sorted(set(pins) - valid_pins)
    if unknown:
        raise ValueError(f"Unknown pin(s) for {op_name}: {unknown}; valid pins: {sorted(valid_pins)}")
    if not str(pins.get("Axis", "")).strip():
        raise ValueError(f"{op_name} requires Axis=... (e.g. Axis='Axis_0')")

    args = [str(pins.get(p, "-")).strip() or "-" for p in (*ins, *outs)]
    pin_specs = [*(f"{p}|1|0" for p in ins), *(f"{p}|1|1" for p in outs)]
    # Native AutoShop V4.12 kind=14 MC_* box width (22/22 verified against axisControl.FB & saved .LD):
    # w=5 by default; w=6 when op_name > 18 chars (e.g. MC_ReadActualPosition) or any operand > 18 chars.
    # Overshooting width causes AutoShop paste to backfill a stray trailing WIRE_H (kind=7) cell.
    max_arg_len = max((len(a) for a in args if a != "-"), default=0)
    box_w = 6 if (len(op_name) > 18 or max_arg_len > 18) else 5
    return {
        "kind": int(NodeKind.TIMER),  # kind=14: built-in multi-pin instruction
        "text": " ".join([op_name, *args]),
        "width": box_w,
        "height": int(spec["height"]),  # type: ignore[arg-type]
        "extra": {
            "version": "0.02",
            "en": str(spec["en"]),
            "ins": len(ins),
            "outs": len(outs),
            "strings": [op_name, *args, *pin_specs],
        },
    }


def fb_call(
    fb_name: str,
    instance: str,
    *,
    inputs: list[tuple[str, str]] | tuple[tuple[str, str], ...] = (),
    inouts: list[tuple[str, str]] | tuple[tuple[str, str], ...] = (),
    outputs: list[tuple[str, str]] | tuple[tuple[str, str], ...] = (),
) -> dict:
    """Construct a native graphical CALL_FB ladder node."""
    return nh.call("FB", fb_name, list(inputs), list(outputs), instance=instance, inouts=list(inouts))


def fc_call(
    fc_name: str,
    *,
    inputs: list[tuple[str, str]] | tuple[tuple[str, str], ...] = (),
    outputs: list[tuple[str, str]] | tuple[tuple[str, str], ...] = (),
) -> dict:
    """Construct a native graphical CALL_FC ladder node."""
    return nh.call("FC", fc_name, list(inputs), list(outputs))


def rung(conditions: list[dict], actions: list[dict]) -> dict:
    return {"conditions": list(conditions), "actions": list(actions)}


def network(comment: str, rungs: list[dict], *, prefix: list[dict] | None = None) -> dict:
    net: dict = {"comment": comment, "rungs": list(rungs)}
    if prefix:
        net["prefix"] = list(prefix)
    return net


def audit_net_widths(pou_name: str, nets: list[dict], max_cond_w: int = 18) -> None:
    """Prevent AutoShop col-30 open-circuit truncation by checking condition width."""

    def cw(items: list[dict]) -> int:
        return sum(
            len(x["text"].split()) if x.get("kind") in (int(NodeKind.INSTR), int(NodeKind.COMPARE)) else 1
            for x in items
        )

    for ni, net in enumerate(nets, 1):
        pw = cw(net.get("prefix", []))
        for ri, r in enumerate(net.get("rungs", [])):
            w = pw + cw(r.get("conditions", []))
            if w > max_cond_w:
                raise ValueError(f"{pou_name} NET {ni} rung {ri} condition width {w} > {max_cond_w}")
        for si, sec in enumerate(net.get("sections", [])):
            spw = cw(sec.get("prefix", []))
            sufw = cw(sec.get("suffix", []))
            for ri, r in enumerate(sec.get("rungs", [])):
                w = spw + cw(r.get("conditions", [])) + sufw
                if w > max_cond_w:
                    raise ValueError(f"{pou_name} NET {ni} sec {si} rung {ri} width {w} > {max_cond_w}")
            for ai, alt in enumerate(sec.get("alternatives", [])):
                w = spw + cw(alt) + sufw
                if w > max_cond_w:
                    raise ValueError(f"{pou_name} NET {ni} sec {si} alt {ai} width {w} > {max_cond_w}")


# ---------------------------------------------------------------------------
# Global variable (.gvt), structure (.stru), FBI (.fbi), FB/FC binary writers
# ---------------------------------------------------------------------------

def scalar_var(
    kind: int | DataType,
    name: str,
    initial: str,
    comment: str,
    *,
    retain: bool = False,
    address: int = 0xFFFFFFFF,
    check_comment: bool = True,
) -> bytes:
    """Encode a scalar global variable record for .gvt."""
    if check_comment:
        comment = validate_gvt_comment(comment)
    flag = b"\x02\x01\x00\x00" if retain else b"\x01\x01\x00\x00"
    k = int(kind)
    return (
        ld.u32(k) * 2
        + ld.string(name)
        + ld.string(initial)
        + flag
        + ld.u32(address)
        + ld.string(comment)
        + b"\xff\xfe\xff"
        + b"\x00" * 9
    )


def struct_var(
    name: str,
    struct_type: str,
    initial: str,
    comment: str,
    *,
    address: int = 0xFFFFFFFF,
    retain: bool = False,
    check_comment: bool = True,
) -> bytes:
    """Encode a scalar structure global variable record (kind=64) for .gvt."""
    if check_comment:
        comment = validate_gvt_comment(comment)
    flag = b"\x02\x01\x00\x00" if retain else b"\x01\x01\x00\x00"
    return (
        ld.u32(int(DataType.STRUCT)) * 2
        + ld.string(name)
        + ld.string(initial)
        + flag
        + ld.u32(address)
        + ld.string(comment)
        + b"\xff\xfe\xff"
        + b"\x00" * 9
        + ld.string(struct_type)
    )


def primitive_array_var(
    name: str,
    element_kind: int | DataType,
    size: int,
    initial: str,
    comment: str,
    *,
    address: int = 0xFFFFFFFF,
    retain: bool = False,
    tail: bytes = DEFAULT_ARRAY_TAIL,
    check_comment: bool = True,
) -> bytes:
    """Encode a 1D primitive array global variable record (kind=128) for .gvt."""
    if check_comment:
        comment = validate_gvt_comment(comment)
    flag = b"\x02\x01\x00\x00" if retain else b"\x01\x01\x00\x00"
    return (
        ld.u32(int(DataType.ARRAY)) * 2
        + ld.string(name)
        + ld.string(initial)
        + flag
        + ld.u32(address)
        + ld.string(comment)
        + b"\xff\xfe\xff"
        + b"\x00" * 10
        + ld.u32(int(DataType.ARRAY))
        + ld.u32(int(element_kind))
        + ld.u32(size)
        + tail
    )


def struct_array_var(
    name: str,
    element_type: str,
    size: int,
    initial: str,
    comment: str,
    *,
    address: int = 0xFFFFFFFF,
    retain: bool = False,
    tail: bytes = DEFAULT_ARRAY_TAIL,
    check_comment: bool = True,
) -> bytes:
    """Encode a 1D structure array global variable record (kind=128, elem=64) for .gvt."""
    if check_comment:
        comment = validate_gvt_comment(comment)
    flag = b"\x02\x01\x00\x00" if retain else b"\x01\x01\x00\x00"
    return (
        ld.u32(int(DataType.ARRAY)) * 2
        + ld.string(name)
        + ld.string(initial)
        + flag
        + ld.u32(address)
        + ld.string(comment)
        + b"\xff\xfe\xff"
        + b"\x00" * 10
        + ld.u32(int(DataType.ARRAY))
        + ld.u32(int(DataType.STRUCT))
        + ld.u32(size)
        + ld.string(element_type)
        + tail
    )


def build_struct_initial(fields: list[tuple[str, str, str]]) -> str:
    """Format an AutoShop struct initializer string: (FIELD:=VAL\\x07comment, ...)."""
    parts = []
    for field_name, value, note in fields:
        clean_note = validate_gvt_comment(note)
        parts.append(f"{field_name.upper()}:={value}\x07{clean_note}")
    return "(" + ", ".join(parts) + ")"


def build_io_initial(
    member: str,
    member_comment: str,
    groups: list[tuple[str, tuple[str, ...]]],
    *,
    include_byte: bool = False,
    byte_comments: tuple[str, ...] = (),
) -> str:
    """Format an AutoShop 8-point IO array initializer with per-point comments."""
    clean_member_cmt = validate_gvt_comment(member_comment)
    rendered = []
    for idx, (group_comment, points) in enumerate(groups):
        if len(points) != 8:
            raise ValueError(f"IO group {idx} must have exactly 8 points, got {len(points)}")
        clean_group_cmt = validate_gvt_comment(group_comment)
        clean_pts = [validate_gvt_comment(p) for p in points]
        pts = ", ".join(f"\x07{p}" for p in clean_pts)
        byte_part = ""
        if include_byte:
            bc = validate_gvt_comment(byte_comments[idx] if idx < len(byte_comments) else "组字节")
            byte_part = f", BYTE0:=\x07{bc}"
        rendered.append(f"({member}:=[{pts}]\x07{clean_member_cmt}{byte_part})\x07{clean_group_cmt}")
    return "[" + ", ".join(rendered) + "]"


def fbi_record(
    instance_name: str,
    fb_type: str,
    comment: str,
    address: int,
    instance_slot: int,
) -> bytes:
    """Encode a single record for 功能块实例.fbi."""
    clean_comment = validate_gvt_comment(comment)
    return (
        ld.u32(int(DataType.FB_INSTANCE)) * 2
        + ld.string(instance_name)
        + ld.string("")
        + b"\x01\x01\x00\x00"
        + ld.u32(address)
        + ld.string(clean_comment)
        + b"\xff\xfe\xff"
        + b"\x00" * 9
        + ld.string(fb_type)
        + struct.pack("<II", 0x00800000 | (instance_slot * 0x20), 0xFFFFFFFF)
    )


def fb_var(
    type_name: str,
    code: int | DataType,
    name: str,
    comment: str,
    category: int | VarCategory,
    *,
    initial: str = "",
    dims: int = 1,
    address: int = 0xFFFFFFFF,
    retain: int = 0,
) -> dict:
    """Create a .FB variable declaration dict compatible with native_ld.encode_var.

    Verified against native Easy521 .FB binaries: scalar/struct vars use dims=1, address=0xFFFFFFFF, retain=0.
    """
    return {
        "type": type_name,
        "code": int(code),
        "name": name,
        "comment": comment,
        "initial": initial,
        "category": int(category),
        "dims": dims,
        "address": address,
        "retain": retain,
    }


def fc_var(
    type_name: str,
    code: int | DataType,
    name: str,
    comment: str,
    category: int | VarCategory,
) -> tuple[str, int, str, str, int]:
    """Create a .FC variable declaration tuple: (type_str, code, name, comment, category).

    Native AutoShop .FC files encode primitive types (BOOL/INT/DINT/REAL) with empty type_str ''.
    """
    c = int(code)
    norm_type = "" if c in (1, 2, 4, 8, 16, 32) else type_name
    return (norm_type, c, name, comment, int(category))


def write_io_structure(dst_dir: Path, name: str, comment: str, ref_stru: Path | None = None) -> Path:
    """Write a standard BOOL[8] IO status structure (.stru)."""
    ref_path = ref_stru or (get_reference_dir() / "io-records" / "DI_X.stru")
    raw = ref_path.read_bytes()
    reader = ld.Reader(raw, 217)
    reader.s()
    assert (reader.i(), reader.i(), reader.s(), reader.i()) == (64, 1, "BOOL[8]", 128)
    reader.s()
    reader.s()
    out_path = dst_dir / f"{name}.stru"
    out_path.write_bytes(
        raw[:217]
        + ld.string(name)
        + ld.u32(64)
        + ld.u32(1)
        + ld.string("BOOL[8]")
        + ld.u32(128)
        + ld.string("bits")
        + ld.string(comment)
        + raw[reader.p:]
    )
    return out_path


def write_custom_structure(
    dst_dir: Path,
    name: str,
    members: list[tuple[str, int | DataType, str, str]] | tuple[tuple[str, int | DataType, str, str], ...],
    ref_stru: Path | None = None,
) -> Path:
    """Write a custom AutoShop structure (.stru).

    members items: (type_str, code, member_name, member_comment).
    For primitive fields (BOOL/INT/DINT/REAL), type_str is '' and code is DataType.*.
    For array fields (e.g. BOOL[8]), type_str is 'BOOL[8]' and code is DataType.ARRAY (128).
    """
    ref_path = ref_stru or (get_reference_dir() / "io-records" / "DI_X.stru")
    header = ref_path.read_bytes()[:217]
    body = ld.string(name) + ld.u32(64) + ld.u32(len(members))
    for type_str, code, member_name, member_comment in members:
        body += ld.string(type_str) + ld.u32(int(code)) + ld.string(member_name) + ld.string(member_comment)
    out_path = dst_dir / f"{name}.stru"
    out_path.write_bytes(header + body)
    return out_path


def build_native_fb(
    dst_dir: Path,
    fb_name: str,
    var_defs: list[dict],
    nets: list[dict],
    *,
    ref_fb: Path | None = None,
    max_cond_w: int = 18,
) -> Path:
    """Write a native AutoShop .FB binary file (declarations + ladder body)."""
    audit_net_widths(f"FB:{fb_name}", nets, max_cond_w=max_cond_w)
    ref_path = ref_fb or (get_reference_dir() / "fb-format" / "mapDigitalInputGroup.FB")
    ref = ref_path.read_bytes()
    outer_hdr = ref[:217]
    inner_off = ref.find(b"AutoShop", 8)
    inner_hdr = ref[inner_off : inner_off + 205]
    var_blob = b"".join(ld.encode_var(v) for v in var_defs)
    ld_body = nh.build_single_ladder(ld, inner_hdr, nets, native_layout=True)
    payload = (
        outer_hdr
        + ld.string(fb_name)
        + b"\x00\x01\x00\x00"
        + ld.u32(len(var_defs))
        + var_blob
        + b"\x00\x00\x00\x00"
        + ld_body
        + b"\x00\x00\x00\x00"
    )
    out_path = dst_dir / f"{fb_name}.FB"
    out_path.write_bytes(payload)
    return out_path


def build_native_fc(
    dst_dir: Path,
    fc_name: str,
    var_defs: list[tuple[str, int, str, str, int]],
    nets: list[dict],
    *,
    ref_fb_or_fc: Path | None = None,
    max_cond_w: int = 18,
) -> Path:
    """Write a native AutoShop .FC binary file (declarations + ladder body).

    Verified that .FB and .FC share identical 217-byte outer and 205-byte inner headers.
    var_defs items: (type_str, code, name, comment, category) where category 0=local, 1=in, 2=out.
    """
    audit_net_widths(f"FC:{fc_name}", nets, max_cond_w=max_cond_w)
    ref_path = ref_fb_or_fc or (get_reference_dir() / "fb-format" / "mapDigitalInputGroup.FB")
    ref = ref_path.read_bytes()
    outer_hdr = ref[:217]
    inner_off = ref.find(b"AutoShop", 8)
    inner_hdr = ref[inner_off : inner_off + 205]
    var_blob = b"".join(
        ld.string(t)
        + ld.u32(int(code))
        + ld.string(nm)
        + ld.string(cmt)
        + ld.u32(int(cat))
        + ld.u32(0xFFFFFFFF)
        + ld.u32(0)
        for t, code, nm, cmt, cat in var_defs
    )
    ld_body = nh.build_single_ladder(ld, inner_hdr, nets, native_layout=True)
    payload = (
        outer_hdr
        + ld.string(fc_name)
        + b"\x00\x02\x00\x00"
        + ld.u32(len(var_defs))
        + var_blob
        + b"\x00\x00\x00\x00"
        + ld_body
    )
    out_path = dst_dir / f"{fc_name}.FC"
    out_path.write_bytes(payload)
    return out_path


def patch_ethercat_axis_name(src_ecat: Path, dst_ecat: Path, old_name: str, new_name: str) -> Path:
    """Rename an axis inside EtherCat.dat (same byte length) and recompute trailing CRC32."""
    old_b = old_name.encode("ascii")
    new_b = new_name.encode("ascii")
    if len(old_b) != len(new_b):
        raise ValueError(f"Axis rename requires identical ASCII length: {old_name!r} vs {new_name!r}")
    raw = bytearray(src_ecat.read_bytes())
    count = raw.count(old_b)
    if count != 1:
        raise ValueError(f"Expected exactly 1 occurrence of {old_name!r} in {src_ecat.name}, found {count}")
    idx = raw.find(old_b)
    raw[idx : idx + len(old_b)] = new_b
    crc = zlib.crc32(raw[:-4]) & 0xFFFFFFFF
    raw[-4:] = struct.pack("<I", crc)
    dst_ecat.write_bytes(bytes(raw))
    return dst_ecat


# ---------------------------------------------------------------------------
# .hcpp container sync & verification helpers
# ---------------------------------------------------------------------------

EXCLUDED_HCPP_SUFFIXES = {".hcpp", ".hcpbak", ".datbak", ".tmp", ".log", ".prg", ".idx", ".crs", ".am", ".vi", ".foid", ".ab"}
EXCLUDED_HCPP_NAMES = {"steps.dat", "ststeps.dat", "fbinststep.dat", "varnameandaddr.csv", "webserver.bin"}


def sync_hcpp(project_dir: Path | str, *, seed_hcpp: Path | str | None = None, hcpp_path: Path | str | None = None) -> Path:
    """Rebuild and synchronize <project>.hcpp from current project files on disk."""
    proj = Path(project_dir)
    hcp_files = sorted(proj.glob("*.hcp"))
    if not hcp_files:
        raise FileNotFoundError(f"No .hcp file found in {proj}")
    hcp = hcp_files[0]
    dst_hcpp = Path(hcpp_path) if hcpp_path else (proj / f"{hcp.stem}.hcpp")

    if seed_hcpp is not None:
        seed = Path(seed_hcpp)
    elif dst_hcpp.is_file():
        seed = dst_hcpp
    else:
        seed = get_reference_dir() / "blank-easy521-seed.hcpp"

    container = hcpptool.Container.load(str(seed))

    # Preserve existing member list if updating in-place, otherwise pack all clean source files
    member_files = [hcp]
    for p in sorted(proj.iterdir()):
        if not p.is_file() or p == hcp or p == dst_hcpp:
            continue
        if p.suffix.lower() in EXCLUDED_HCPP_SUFFIXES or p.name.lower() in EXCLUDED_HCPP_NAMES:
            continue
        member_files.append(p)

    container.members = [
        hcpptool.Member(p.name.encode("utf-8"), p.read_bytes(), container.version)
        for p in member_files
    ]
    container.save(str(dst_hcpp))
    return dst_hcpp


def verify_hcpp(hcpp_path: Path | str, *, project_dir: Path | str | None = None) -> dict:
    """Verify .hcpp byte-identical roundtrip and optional disk member sync."""
    hp = Path(hcpp_path)
    orig = hp.read_bytes()
    c = hcpptool.Container.load(str(hp))
    rebuilt = c.build()
    roundtrip_ok = rebuilt == orig
    out_of_sync = []
    if project_dir is not None:
        proj = Path(project_dir)
        for m in c.members:
            p = proj / m.name
            if not p.is_file() or p.read_bytes() != m.data:
                out_of_sync.append(m.name)
    return {
        "path": str(hp),
        "size": len(orig),
        "members": len(c.members),
        "roundtrip_ok": roundtrip_ok,
        "out_of_sync": out_of_sync,
    }


def unpack_hcpp(hcpp_path: Path | str, out_dir: Path | str) -> Path:
    out = Path(out_dir)
    hcpptool.cmd_unpack(str(hcpp_path), str(out))
    return out


# ---------------------------------------------------------------------------
# High-level Project Builder
# ---------------------------------------------------------------------------

class AutoShopProjectBuilder:
    """Fluent native project builder for AutoShop V4.12 (supports bundled or user-supplied templates)."""

    def __init__(
        self,
        output_dir: Path | str,
        project_name: str,
        *,
        description: str = "",
        base_dir: Path | str | None = None,
        seed_hcpp: Path | str | None = None,
        standard_template_dir: Path | str | None = None,
        config_path: Path | str | None = None,
        system_axis: str = "Axis_0",
        max_cond_w: int = 18,
    ) -> None:
        resolved = resolve_template_paths(
            base_dir=base_dir,
            seed_hcpp=seed_hcpp,
            standard_template_dir=standard_template_dir,
            config_path=config_path,
        )
        self.output_dir = Path(output_dir)
        self.project_name = project_name
        self.description = description
        self.base_dir = resolved["base_dir"]
        self.seed_hcpp = resolved["seed_hcpp"]
        self.standard_template_dir = resolved["standard_template_dir"]
        self.system_axis = system_axis
        self.max_cond_w = max_cond_w

        self._std_fbs: list[tuple[str, Path]] = []
        self._std_fcs: list[tuple[str, Path]] = []
        self._std_strus: list[tuple[str, Path]] = []
        self._custom_fbs: list[tuple[str, list[dict], list[dict]]] = []
        self._custom_fcs: list[tuple[str, list[tuple[str, int, str, str, int]], list[dict]]] = []
        self._io_strus: list[tuple[str, str]] = []
        self._custom_strus: list[tuple[str, list[tuple[str, int | DataType, str, str]]]] = []
        self._gvts: list[tuple[str, list[bytes], str | None]] = []
        self._fbi_entries: list[tuple[str, str, str, int]] = []
        self._main_nets: list[dict] = []
        self._subroutines: list[tuple[str, list[dict], str | None]] = []
        self._local_input_cfg: Path | None = None
        self._ecat_spec: tuple[Path, tuple[str, str] | None] | None = None
        self._temp_dirs: list[Path] = []
        self._unpacked_cache: dict[Path, Path] = {}

    def _ensure_dir(self, path: Path) -> Path:
        """If a template path is a .hcpp archive, unpack it silently to a cached managed temp dir."""
        resolved = path.resolve()
        if resolved.is_dir():
            return resolved
        if resolved.is_file() and resolved.suffix.lower() == ".hcpp":
            if resolved in self._unpacked_cache and self._unpacked_cache[resolved].is_dir():
                return self._unpacked_cache[resolved]
            tmp = Path(tempfile.mkdtemp(prefix="autoshop-tpl-"))
            c = hcpptool.Container.load(str(resolved))
            for m in c.members:
                safe = m.name.replace("/", "_").replace("\\", "_")
                (tmp / safe).write_bytes(m.data)
            self._temp_dirs.append(tmp)
            self._unpacked_cache[resolved] = tmp
            return tmp
        raise FileNotFoundError(f"Template path does not exist: {path}")

    def _cleanup_temps(self) -> None:
        self._unpacked_cache.clear()
        while self._temp_dirs:
            shutil.rmtree(self._temp_dirs.pop(), ignore_errors=True)

    def _assert_unique(self, kind: str, name: str, existing: list[str]) -> None:
        if any(x.lower() == name.lower() for x in existing):
            raise ValueError(f"Duplicate {kind} name: {name!r}")

    def copy_standard_fb(self, fb_name: str, *, src_dir: Path | str | None = None) -> AutoShopProjectBuilder:
        self._assert_unique("FB", fb_name, [n for n, _ in self._std_fbs] + [n for n, _, _ in self._custom_fbs])
        root = self._ensure_dir(Path(src_dir)) if src_dir else self._ensure_dir(self.standard_template_dir)
        src = root / f"{fb_name}.FB"
        if not src.is_file():
            raise FileNotFoundError(f"Standard FB not found: {src}")
        self._std_fbs.append((fb_name, src))
        return self

    def copy_standard_fc(self, fc_name: str, *, src_dir: Path | str | None = None) -> AutoShopProjectBuilder:
        self._assert_unique("FC", fc_name, [n for n, _ in self._std_fcs] + [n for n, _, _ in self._custom_fcs])
        root = self._ensure_dir(Path(src_dir)) if src_dir else self._ensure_dir(self.standard_template_dir)
        src = root / f"{fc_name}.FC"
        if not src.is_file():
            raise FileNotFoundError(f"Standard FC not found: {src}")
        self._std_fcs.append((fc_name, src))
        return self

    def copy_standard_struct(self, struct_name: str, *, src_dir: Path | str | None = None) -> AutoShopProjectBuilder:
        self._assert_unique(
            "struct",
            struct_name,
            [n for n, _ in self._io_strus] + [n for n, _ in self._std_strus] + [n for n, _ in self._custom_strus],
        )
        root = self._ensure_dir(Path(src_dir)) if src_dir else self._ensure_dir(self.standard_template_dir)
        src = root / f"{struct_name}.stru"
        if not src.is_file():
            raise FileNotFoundError(f"Standard structure not found: {src}")
        self._std_strus.append((struct_name, src))
        return self

    def add_fb(self, fb_name: str, var_defs: list[dict], nets: list[dict]) -> AutoShopProjectBuilder:
        self._assert_unique("FB", fb_name, [n for n, _ in self._std_fbs] + [n for n, _, _ in self._custom_fbs])
        self._custom_fbs.append((fb_name, var_defs, nets))
        return self

    def add_fc(
        self,
        fc_name: str,
        var_defs: list[tuple[str, int, str, str, int]],
        nets: list[dict],
    ) -> AutoShopProjectBuilder:
        self._assert_unique("FC", fc_name, [n for n, _ in self._std_fcs] + [n for n, _, _ in self._custom_fcs])
        self._custom_fcs.append((fc_name, var_defs, nets))
        return self

    def add_io_struct(self, name: str, comment: str) -> AutoShopProjectBuilder:
        self._assert_unique(
            "struct",
            name,
            [n for n, _ in self._io_strus] + [n for n, _ in self._std_strus] + [n for n, _ in self._custom_strus],
        )
        self._io_strus.append((name, comment))
        return self

    def add_struct(
        self,
        name: str,
        members: list[tuple[str, int | DataType, str, str]] | tuple[tuple[str, int | DataType, str, str], ...],
    ) -> AutoShopProjectBuilder:
        self._assert_unique(
            "struct",
            name,
            [n for n, _ in self._io_strus] + [n for n, _ in self._std_strus] + [n for n, _ in self._custom_strus],
        )
        self._custom_strus.append((name, list(members)))
        return self

    def add_gvt(self, name: str, records: list[bytes], *, folder: str | None = None) -> AutoShopProjectBuilder:
        self._assert_unique("GVT", name, [n for n, _, _ in self._gvts])
        self._gvts.append((name, list(records), folder))
        return self

    def add_fbi(
        self,
        instance_name: str,
        fb_type: str,
        comment: str,
        *,
        address: int | None = None,
    ) -> AutoShopProjectBuilder:
        self._assert_unique("FB instance", instance_name, [n for n, _, _, _ in self._fbi_entries])
        addr = address if address is not None else (0x02104000 + len(self._fbi_entries) * 0x100)
        self._fbi_entries.append((instance_name, fb_type, comment, addr))
        return self

    def set_main(self, nets: list[dict]) -> AutoShopProjectBuilder:
        self._main_nets = list(nets)
        return self

    def add_subroutine(self, name: str, nets: list[dict], *, folder: str | None = None) -> AutoShopProjectBuilder:
        if name.upper() == "MAIN":
            raise ValueError("Use set_main() instead of add_subroutine('MAIN')")
        self._assert_unique("subroutine", name, [n for n, _, _ in self._subroutines])
        self._subroutines.append((name, list(nets), folder))
        return self

    def enable_local_input_module(self, module_cfg: Path | str | None = None) -> AutoShopProjectBuilder:
        cfg = Path(module_cfg) if module_cfg else (get_reference_dir() / "gl20-input-format.data")
        if not cfg.is_file():
            raise FileNotFoundError(f"Module config not found: {cfg}")
        self._local_input_cfg = cfg
        return self

    def set_ethercat_dat(
        self,
        src_ecat: Path | str,
        *,
        rename_axis: tuple[str, str] | None = None,
    ) -> AutoShopProjectBuilder:
        self._ecat_spec = (Path(src_ecat), rename_axis)
        return self

    def _build_folder_txt(self) -> bytes:
        lines = ["AutoShop", "\t2", "PROG", "ROOT", "\tFILE\tMAIN.LD"]

        # Subroutines grouped by folder while preserving insertion order
        sbr_root: list[str] = []
        sbr_folders: dict[str, list[str]] = {}
        for name, _, folder in self._subroutines:
            if folder:
                sbr_folders.setdefault(folder, []).append(name)
            else:
                sbr_root.append(name)
        for name in sbr_root:
            lines.append(f"\tFILE\t{name}.LD")
        for folder, names in sbr_folders.items():
            lines.append(f"\tFOLDER\t{folder}")
            for name in names:
                lines.append(f"\t\tFILE\t{name}.LD")

        # VAR tree
        lines.extend(["VAR", "ROOT", "\tSTRUROOT\t结构体"])
        all_stru_names = (
            [n for n, _ in self._io_strus]
            + [n for n, _ in self._std_strus]
            + [n for n, _ in self._custom_strus]
        )
        for sname in all_stru_names:
            lines.append(f"\t\tFILE\t{sname}.stru")
        lines.extend(["\tENUMROOT\t枚举", "\tFILE\tVarList.gdt", "\tFILE\t功能块实例.fbi"])

        gvt_root: list[str] = []
        gvt_folders: dict[str, list[str]] = {}
        for name, _, folder in self._gvts:
            if folder:
                gvt_folders.setdefault(folder, []).append(name)
            else:
                gvt_root.append(name)
        for name in gvt_root:
            lines.append(f"\tFILE\t{name}.gvt")
        for folder, names in gvt_folders.items():
            lines.append(f"\tFOLDER\t{folder}")
            for name in names:
                lines.append(f"\t\tFILE\t{name}.gvt")

        # FB tree
        lines.extend(["FB", "ROOT"])
        for name, _ in self._std_fbs:
            lines.append(f"\tFILE\t{name}.FB")
        for name, _, _ in self._custom_fbs:
            lines.append(f"\tFILE\t{name}.FB")

        # FC tree
        lines.extend(["FC", "ROOT"])
        for name, _ in self._std_fcs:
            lines.append(f"\tFILE\t{name}.FC")
        for name, _, _ in self._custom_fcs:
            lines.append(f"\tFILE\t{name}.FC")

        lines.append("")
        return "\r\n".join(lines).encode("utf-8")

    def _find_header_sample(self, base_dir: Path, suffix: str, fallback: Path) -> Path:
        """Prefer a same-suffix sample from user's base_dir or standard_template_dir for cross-model compatibility."""
        for candidate_dir in (base_dir, self.standard_template_dir):
            if not candidate_dir.is_dir():
                continue
            for p in sorted(candidate_dir.iterdir()):
                if not p.is_file():
                    continue
                if p.suffix.lower() != suffix.lower():
                    continue
                if suffix.lower() == ".gvt" and p.name.upper().startswith(("SYS_", "_SYS_")):
                    continue
                return p
        return fallback

    def build(self, *, overwrite: bool = True, sync_archive: bool = True, verify: bool = True) -> dict:
        try:
            return self._build_impl(overwrite=overwrite, sync_archive=sync_archive, verify=verify)
        finally:
            self._cleanup_temps()

    def _build_impl(self, *, overwrite: bool = True, sync_archive: bool = True, verify: bool = True) -> dict:
        dst = self.output_dir
        if dst.exists():
            if not overwrite:
                raise FileExistsError(f"Output directory already exists: {dst}")
            shutil.rmtree(dst)
        dst.mkdir(parents=True, exist_ok=True)

        base_dir = self._ensure_dir(self.base_dir)
        fallback_ref = get_reference_dir()

        # 1. Copy clean base (strips old user POUs/FBs/FCs/structs/GVTs so user can pass any template project as base)
        shutil.copytree(
            base_dir,
            dst,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns(
                "Temp", "Compile", "Simulator", "OnlineVersion", "InteractiveFile",
                "*.hcpp", "*.hcpBAK", "*.datBAK", "*.log", "*.prg", "*.tmp",
                "*.idx", "*.crs", "*.am", "*.vi", "*.foid", "*.ab",
                "*.FB", "*.FC", "*.stru", "*.csv",
            ),
        )
        # Remove non-MAIN .LD, old .FB/.FC/.stru/.csv and user .gvt files case-insensitively (cross-OS safe)
        for p in list(dst.iterdir()):
            if not p.is_file():
                continue
            suf = p.suffix.lower()
            if suf in (".fb", ".fc", ".stru", ".csv"):
                p.unlink()
            elif suf == ".ld" and p.name.upper() != "MAIN.LD":
                p.unlink()
            elif suf == ".gvt" and not p.name.upper().startswith(("SYS_", "_SYS_")):
                p.unlink()

        # Resolve format headers dynamically (user base/template first, bundled reference fallback)
        ref_fb_hdr = self._find_header_sample(base_dir, ".FB", fallback_ref / "fb-format" / "mapDigitalInputGroup.FB")
        ref_stru_hdr = self._find_header_sample(base_dir, ".stru", fallback_ref / "io-records" / "DI_X.stru")
        ref_gvt_hdr = self._find_header_sample(base_dir, ".gvt", fallback_ref / "blank-easy521" / "变量表.gvt")

        # 2. Optional hardware configs (GL20 / EtherCat.dat)
        if self._local_input_cfg is not None:
            shutil.copy2(self._local_input_cfg, dst / "GL20ModuleCfg.data")
        if self._ecat_spec is not None:
            src_ecat, rename_pair = self._ecat_spec
            if rename_pair:
                patch_ethercat_axis_name(src_ecat, dst / "EtherCat.dat", rename_pair[0], rename_pair[1])
            else:
                shutil.copy2(src_ecat, dst / "EtherCat.dat")

        # 3. Copy standard FBs / FCs / structures verbatim with SHA-256 verification
        for fb_name, src in self._std_fbs:
            out = dst / f"{fb_name}.FB"
            shutil.copy2(src, out)
            assert sha256_bytes(src.read_bytes()) == sha256_bytes(out.read_bytes())
        for fc_name, src in self._std_fcs:
            out = dst / f"{fc_name}.FC"
            shutil.copy2(src, out)
            assert sha256_bytes(src.read_bytes()) == sha256_bytes(out.read_bytes())
        for s_name, src in self._std_strus:
            out = dst / f"{s_name}.stru"
            shutil.copy2(src, out)
            assert sha256_bytes(src.read_bytes()) == sha256_bytes(out.read_bytes())

        # 4. Write custom FBs & FCs
        for fb_name, var_defs, nets in self._custom_fbs:
            build_native_fb(dst, fb_name, var_defs, nets, ref_fb=ref_fb_hdr, max_cond_w=self.max_cond_w)
        for fc_name, var_defs, nets in self._custom_fcs:
            build_native_fc(dst, fc_name, var_defs, nets, ref_fb_or_fc=ref_fb_hdr, max_cond_w=self.max_cond_w)

        # 5. Write IO & custom structures
        for s_name, cmt in self._io_strus:
            write_io_structure(dst, s_name, cmt)
        for s_name, members in self._custom_strus:
            write_custom_structure(dst, s_name, members, ref_stru=ref_stru_hdr)

        # 6. Write global variable tables (.gvt)
        gvt_header = ref_gvt_hdr.read_bytes()[:217]
        if not self._gvts:
            self._gvts.append(("变量表", [], None))
        for gvt_name, rows, _ in self._gvts:
            (dst / f"{gvt_name}.gvt").write_bytes(gvt_header + ld.u32(len(rows)) + b"".join(rows))

        # 7. Write 功能块实例.fbi
        fbi_path = dst / "功能块实例.fbi"
        if not fbi_path.is_file():
            shutil.copy2(fallback_ref / "blank-easy521" / "功能块实例.fbi", fbi_path)
        fbi_blank = (fallback_ref / "blank-easy521" / "功能块实例.fbi").read_bytes()
        fbi_hdr = fbi_path.read_bytes()[:217]
        fbi_tail = fbi_blank[221:]
        fbi_blobs = [
            fbi_record(inst, fb_type, cmt, addr, slot)
            for slot, (inst, fb_type, cmt, addr) in enumerate(self._fbi_entries)
        ]
        fbi_path.write_bytes(fbi_hdr + ld.u32(len(fbi_blobs)) + b"".join(fbi_blobs) + fbi_tail)

        # 8. Write MAIN.LD & subroutines (.LD)
        ld_header = (dst / "MAIN.LD").read_bytes()[:217]
        audit_net_widths("MAIN", self._main_nets, max_cond_w=self.max_cond_w)
        sbr_map = {}
        for sbr_name, nets, _ in self._subroutines:
            audit_net_widths(sbr_name, nets, max_cond_w=self.max_cond_w)
            sbr_map[sbr_name] = nets
        ladders = nh.build_ladders(ld, ld_header, self._main_nets, sbr_map, self.system_axis, native_layout=True)
        for fn, payload in ladders.items():
            (dst / fn).write_bytes(payload)

        # 9. Write folder.txt
        (dst / "folder.txt").write_bytes(self._build_folder_txt())

        # 10. Register everything cleanly in .hcp XML metadata (works with both blank & populated custom bases)
        orig_hcp = next(dst.glob("*.hcp"))
        root = ET.fromstring(nh.decode_metadata(orig_hcp.read_bytes()))
        blank_root = ET.fromstring(
            nh.decode_metadata((fallback_ref / "blank-easy521" / "easy521IoValidation.hcp").read_bytes())
        )
        blank_files = {f.findtext("FileName"): f for f in blank_root.findall("file")}
        tpl_sbr = deepcopy(blank_files["SBR_001.LD"])
        tpl_gvt = deepcopy(blank_files["变量表.gvt"])

        # Remove existing user GVT / non-MAIN LD / STRU / FB / FC entries from base .hcp before re-registering
        for f_el in list(root.findall("file")):
            fn = (f_el.findtext("FileName") or "").strip()
            low = fn.lower()
            if (low.endswith(".ld") and low != "main.ld") or low.endswith((".stru", ".fb", ".fc")):
                root.remove(f_el)
            elif low.endswith(".gvt") and not fn.upper().startswith(("SYS_", "_SYS_")):
                root.remove(f_el)

        next_id = max((int(f.attrib["id"]) for f in root.findall("file")), default=0) + 1

        # GVTs
        for gvt_name, _, _ in self._gvts:
            e = deepcopy(tpl_gvt)
            e.set("id", str(next_id))
            next_id += 1
            e.find("Caption").text = gvt_name
            e.find("Alias").text = gvt_name
            e.find("FileName").text = f"{gvt_name}.gvt"
            root.append(e)

        # Subroutines (POUID 0..N-1)
        for pou_id, (sbr_name, _, _) in enumerate(self._subroutines):
            e = deepcopy(tpl_sbr)
            e.set("id", str(next_id))
            next_id += 1
            e.find("Caption").text = sbr_name
            e.find("Alias").text = sbr_name
            e.find("FileName").text = f"{sbr_name}.LD"
            e.find("POUID").text = str(pou_id)
            root.append(e)

        # Structures (FileType=31, POUID=-1)
        all_stru_names = (
            [n for n, _ in self._io_strus]
            + [n for n, _ in self._std_strus]
            + [n for n, _ in self._custom_strus]
        )
        for s_name in all_stru_names:
            e = deepcopy(tpl_gvt)
            e.set("id", str(next_id))
            next_id += 1
            e.find("FileType").text = "31"
            e.find("Caption").text = s_name
            e.find("Alias").text = s_name
            e.find("FileName").text = f"{s_name}.stru"
            e.find("POUID").text = "-1"
            root.append(e)

        # FBs (from verified block-entry.xml)
        fb_entry_tpl = ET.parse(fallback_ref / "fb-format" / "block-entry.xml").getroot()
        all_fb_names = [n for n, _ in self._std_fbs] + [n for n, _, _ in self._custom_fbs]
        for fb_name in all_fb_names:
            e = deepcopy(fb_entry_tpl)
            e.set("id", str(next_id))
            next_id += 1
            e.find("Caption").text = fb_name
            e.find("Alias").text = fb_name
            e.find("FileName").text = f"{fb_name}.FB"
            root.append(e)

        # FCs (FileType=46, ProgType=8)
        all_fc_names = [n for n, _ in self._std_fcs] + [n for n, _, _ in self._custom_fcs]
        for fc_name in all_fc_names:
            e = deepcopy(fb_entry_tpl)
            e.set("id", str(next_id))
            next_id += 1
            e.find("FileType").text = "46"
            e.find("ProgType").text = "8"
            e.find("Caption").text = fc_name
            e.find("Alias").text = fc_name
            e.find("FileName").text = f"{fc_name}.FC"
            root.append(e)

        root.find("MaxFileID").text = str(next_id - 1)
        root.find("MaxSubID").text = str(max(0, len(self._subroutines) - 1))
        if self.description:
            desc_el = root.find("ProjectDesc")
            if desc_el is not None:
                desc_el.text = self.description
        for node in root.iter("projnameex"):
            if node.text == orig_hcp.stem:
                node.text = self.project_name

        dst_hcp = dst / f"{self.project_name}.hcp"
        if orig_hcp != dst_hcp:
            orig_hcp.rename(dst_hcp)
        dst_hcp.write_bytes(nh.serialize_metadata(root))

        # 11. Pack .hcpp archive
        hcpp_report = None
        dst_hcpp = dst / f"{self.project_name}.hcpp"
        if sync_archive:
            sync_hcpp(dst, seed_hcpp=self.seed_hcpp, hcpp_path=dst_hcpp)
            if verify:
                hcpp_report = verify_hcpp(dst_hcpp, project_dir=dst)
                assert hcpp_report["roundtrip_ok"], "HCPP roundtrip failed"
                assert not hcpp_report["out_of_sync"], f"HCPP out of sync: {hcpp_report['out_of_sync']}"

        # 12. Native binary readback self-check
        summary = {
            "project_dir": str(dst),
            "hcp": str(dst_hcp),
            "hcpp": hcpp_report,
            "base_dir": str(self.base_dir),
            "standard_template_dir": str(self.standard_template_dir),
            "gvts": len(self._gvts),
            "structures": len(all_stru_names),
            "fbs": len(all_fb_names),
            "fcs": len(all_fc_names),
            "fbi_instances": len(self._fbi_entries),
            "subroutines": len(self._subroutines),
        }
        if verify:
            ET.fromstring(nh.decode_metadata(dst_hcp.read_bytes()))
            for gvt_name, _, _ in self._gvts:
                nh.gv(dst / f"{gvt_name}.gvt")
            for s_name in all_stru_names:
                nh.stdef(dst / f"{s_name}.stru")
            for fb_name in all_fb_names:
                nh.blockvars(dst / f"{fb_name}.FB")
            for fc_name in all_fc_names:
                nh.blockvars(dst / f"{fc_name}.FC")
            nh.nets(dst / "MAIN.LD")
            for sbr_name, _, _ in self._subroutines:
                nh.nets(dst / f"{sbr_name}.LD")

        return summary
