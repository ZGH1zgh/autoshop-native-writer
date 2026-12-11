# -*- coding: utf-8 -*-
"""
汇川 Inovance AutoShop（Easy521 / H5U）原生工程自动化静态质检模块。

不依赖任何硬编码本机路径，直接复用包内 native_helpers 与 hcpptool。
退出码（CLI 模式）：
  0 = 无高危错误（可含提示/警告）
  1 = 检出至少 1 项高危错误
  2 = 工程目录无效、缺少 .hcp/MAIN.LD 或二进制解码失败
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import sys
import tempfile
import xml.etree.ElementTree as ET

from . import hcpptool
from . import native_helpers as nh


ALLOW_RE = re.compile(r"\[allow:(I\d{2})(?:\s+([^\]]+))?\]", re.IGNORECASE)
GVT_BAD_COMMENT_CHARS = re.compile(r"[\(\)\[\],]|:=|\x07")
PHYS_IO_TOKEN_RE = re.compile(r"\b([XY][0-7]+)\b")
OUT_INST_RE = re.compile(r"^OUT\s+(.+)$", re.IGNORECASE)
ABORTED_RE = re.compile(r"\b\w*Aborted\b")
REAL_EQ_RE = re.compile(r"^(F=|F<>)\s+(.+)$", re.IGNORECASE)
SYSTEM_GVT_PREFIXES = ("SYS_", "_SYS_")


class AuditParseError(RuntimeError):
    """Raised when an AutoShop project directory or binary file cannot be decoded."""


def _parse_net_allows(comment_text: str, location: str):
    allowed = set()
    bare_errors = []
    for m in ALLOW_RE.finditer(comment_text or ""):
        rid = m.group(1).upper()
        reason = (m.group(2) or "").strip()
        if len(reason) < 2:
            bare_errors.append(
                {
                    "rule": "I00",
                    "severity": "high",
                    "location": location,
                    "message": f"[I00 {location}] 无理由裸豁免 '[allow:{rid}]'，必须写明工程原因（如 [allow:{rid} 原因说明]）",
                }
            )
        else:
            allowed.add(rid)
    return allowed, bare_errors


def _is_io_mapping_block(stem: str, custom_io_blocks: set[str] | None) -> bool:
    low = stem.lower()
    if custom_io_blocks is not None:
        return low in custom_io_blocks
    return any(k in low for k in ("input", "output", "io", "mapping", "映射"))


def audit_project_data(
    proj_dir: pathlib.Path | str,
    *,
    io_blocks: list[str] | None = None,
    strict_hcpp: bool = False,
    only_rules: list[str] | None = None,
) -> dict:
    """Run static binary audit on an AutoShop project directory and return a structured report."""
    proj = pathlib.Path(proj_dir)
    if not proj.is_dir():
        raise AuditParseError(f"工程目录不存在: {proj}")

    all_files = [f for f in sorted(proj.iterdir()) if f.is_file()]
    hcps = [f for f in all_files if f.suffix.lower() == ".hcp"]
    hcpps = [f for f in all_files if f.suffix.lower() == ".hcpp"]
    lds = [f for f in all_files if f.suffix.lower() == ".ld"]
    fbs = [f for f in all_files if f.suffix.lower() in (".fb", ".fc")]
    gvts = [f for f in all_files if f.suffix.lower() == ".gvt" and not f.name.upper().startswith(SYSTEM_GVT_PREFIXES)]
    strus = [f for f in all_files if f.suffix.lower() == ".stru"]

    if not hcps or not lds:
        raise AuditParseError(f"目录缺少核心工程文件 (.hcp={len(hcps)}, .LD={len(lds)}): {proj}")

    rule_filter = {r.upper() for r in only_rules} if only_rules else None
    custom_io_blocks = {b.strip().lower() for b in io_blocks} if io_blocks else None

    issues = []
    warnings = []
    suppressed = []

    def rule_enabled(rid: str) -> bool:
        return rule_filter is None or rid in rule_filter or rid == "I00"

    def record(rid: str, severity: str, location: str, message: str, net_allows=None) -> None:
        if not rule_enabled(rid):
            return
        if net_allows and rid in net_allows and rid != "I00":
            suppressed.append({"rule": rid, "severity": severity, "location": location, "message": message})
            return
        entry = {"rule": rid, "severity": severity, "location": location, "message": message}
        if severity == "high":
            issues.append(entry)
        else:
            warnings.append(entry)

    # I01: .hcp metadata XML decoding & MAIN.LD existence
    if rule_enabled("I01"):
        has_main = any(f.name.upper() == "MAIN.LD" for f in lds)
        if not has_main:
            record("I01", "high", proj.name, "[I01] 工程缺少主程序 MAIN.LD")
        for hcp in hcps:
            try:
                dec = nh.decode_metadata(hcp.read_bytes())
                xml_text = dec.decode("utf-16")
                ET.fromstring(xml_text.lstrip("\ufeff"))
            except Exception as ex:
                raise AuditParseError(f"无法解码工程元数据 {hcp.name}: {ex}") from ex

    # I02: .hcpp archive integrity, roundtrip & disk sync check
    hcpp_info = {"present": bool(hcpps), "members": 0, "roundtrip_ok": None, "out_of_sync": []}
    if hcpps and rule_enabled("I02"):
        hcpp = hcpps[0]
        try:
            raw_hcpp = hcpp.read_bytes()
            container = hcpptool.Container.load(str(hcpp))
            hcpp_info["members"] = len(container.members)
            with tempfile.NamedTemporaryFile(delete=False) as tf:
                tmp_path = tf.name
            try:
                container.save(tmp_path)
                rt_ok = pathlib.Path(tmp_path).read_bytes() == raw_hcpp
            finally:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            hcpp_info["roundtrip_ok"] = rt_ok
            if not rt_ok:
                sev = "high" if strict_hcpp else "warn"
                record("I02", sev, hcpp.name, f"[I02 {hcpp.name}] 归档重压字节与原文件存在压缩差异（可用 sync_hcpp 重建）")
            sync_exts = {".ld", ".fb", ".fc", ".gvt", ".stru", ".hcp", ".fbi"}
            for m in container.members:
                m_path = proj / m.name
                if m_path.is_file() and (m_path.suffix.lower() in sync_exts or m.name.lower() == "folder.txt"):
                    if m_path.read_bytes() != m.data:
                        hcpp_info["out_of_sync"].append(m.name)
            if hcpp_info["out_of_sync"]:
                sev = "high" if strict_hcpp else "warn"
                sample = ", ".join(hcpp_info["out_of_sync"][:6])
                record(
                    "I02",
                    sev,
                    hcpp.name,
                    f"[I02 {hcpp.name}] 有 {len(hcpp_info['out_of_sync'])} 个核心文件与磁盘不同步 ({sample})，交付前请用 sync_hcpp 同步重建",
                )
        except Exception as ex:
            raise AuditParseError(f"无法解包归档 {hcpp.name}: {ex}") from ex

    # I03 & I04: .gvt global variable tables
    total_gvt_vars = 0
    for gvt in gvts:
        try:
            rows = nh.gv(gvt)
        except Exception as ex:
            raise AuditParseError(f"无法解码全局变量表 {gvt.name}: {ex}") from ex
        total_gvt_vars += len(rows)
        for nm, _k, _ret, _alias, note, _kind in rows:
            if not (note or "").strip():
                record("I03", "high", f"{gvt.name}/{nm}", f"[I03 {gvt.name}] 变量 '{nm}' 缺少中文注释")
            elif GVT_BAD_COMMENT_CHARS.search(note):
                record(
                    "I04",
                    "high",
                    f"{gvt.name}/{nm}",
                    f"[I04 {gvt.name}] 变量 '{nm}' 注释含 AutoShop 禁忌半角分隔符 () [] , := ：{note!r}",
                )

    # I05: .stru struct definitions & member comments
    total_stru_fields = 0
    for sf in strus:
        try:
            fields = nh.stdef(sf)
        except Exception as ex:
            raise AuditParseError(f"无法解码结构体 {sf.name}: {ex}") from ex
        total_stru_fields += len(fields)
        for _t, _k, fnm, fnote in fields:
            if not (fnote or "").strip():
                record("I05", "high", f"{sf.name}/{fnm}", f"[I05 {sf.name}] 结构体成员 '{fnm}' 缺少中文注释")

    # I06: .FB / .FC local variable tables
    total_fb_vars = 0
    for bf in fbs:
        try:
            bvars = nh.blockvars(bf)
        except Exception as ex:
            raise AuditParseError(f"无法解码功能块变量表 {bf.name}: {ex}") from ex
        total_fb_vars += len(bvars)
        for vnm, _cat, vnote in bvars:
            if not (vnote or "").strip():
                record("I06", "warn", f"{bf.name}/{vnm}", f"[I06 {bf.name}] 局部变量 '{vnm}' 缺少注释")

    # I07 - I11: .LD ladder networks
    total_nets = 0
    out_writes: dict[str, list[tuple[str, set[str]]]] = {}
    for ldf in lds:
        try:
            net_list = nh.nets(ldf)
        except Exception as ex:
            raise AuditParseError(f"无法解码梯形图 {ldf.name}: {ex}") from ex
        is_io_blk = _is_io_mapping_block(ldf.stem, custom_io_blocks)
        for net_no, net_comment, tokens in net_list:
            total_nets += 1
            loc = f"{ldf.name}#NET{net_no}"
            net_allows, bare_errs = _parse_net_allows(net_comment, loc)
            issues.extend(bare_errs)

            if tokens and not (net_comment or "").strip():
                record("I07", "high", loc, f"[I07 {loc}] 非空网络缺少中文网络注释", net_allows)

            mps_depth = 0
            for tok in tokens:
                t = (tok or "").strip()
                if not t:
                    continue
                up = t.upper()

                if not is_io_blk:
                    for pm in PHYS_IO_TOKEN_RE.finditer(t):
                        full_tok = pm.group(1)
                        record(
                            "I08",
                            "high",
                            loc,
                            f"[I08 {loc}] 业务块 '{ldf.stem}' 中出现裸物理点 '{full_tok}'（物理点 X/Y 应隔离在 IO 映射块）",
                            net_allows,
                        )
                        break

                if up == "MPS":
                    mps_depth += 1
                elif up == "MPP":
                    mps_depth -= 1
                    if mps_depth < 0:
                        record("I09", "high", loc, f"[I09 {loc}] 出现多余 MPP（无配对 MPS）", net_allows)

                if ABORTED_RE.search(t):
                    record("I09", "high", loc, f"[I09 {loc}] 轴应用层违规引用 Aborted 反馈 '{t}'", net_allows)

                om = OUT_INST_RE.match(t)
                if om:
                    tgt = om.group(1).strip().split()[0]
                    if not tgt.startswith("*"):
                        out_writes.setdefault(tgt, []).append((loc, net_allows))

                if REAL_EQ_RE.match(t):
                    record(
                        "I11",
                        "warn",
                        loc,
                        f"[I11 {loc}] 检测到浮点精确相等/不等比较 '{t}'，请确认是否应改用死区/范围比较",
                        net_allows,
                    )

            if mps_depth != 0:
                record("I09", "high", loc, f"[I09 {loc}] MPS/MPP 未闭合（剩余栈深={mps_depth}）", net_allows)

    for tgt, sites in out_writes.items():
        if len(sites) >= 2:
            loc_list = [s[0] for s in sites]
            merged_allows = set().union(*(s[1] for s in sites))
            record(
                "I10",
                "high",
                loc_list[0],
                f"[I10] 检测到双 OUT 线圈写冲突: '{tgt}' 共被 OUT 写入 {len(sites)} 次 ({', '.join(loc_list)})",
                merged_allows,
            )

    compile_artifacts = {
        "Output.prg": (proj / "Output.prg").is_file(),
        "userprog.prg": (proj / "userprog.prg").is_file(),
        "il_log.log": (proj / "il_log.log").is_file(),
    }

    return {
        "status": "PASS" if not issues else "FAIL",
        "project_dir": str(proj),
        "summary": {
            "hcp": len(hcps),
            "hcpp": hcpp_info,
            "ld_files": len(lds),
            "networks": total_nets,
            "fb_fc_files": len(fbs),
            "fb_vars": total_fb_vars,
            "gvt_files": len(gvts),
            "gvt_vars": total_gvt_vars,
            "stru_files": len(strus),
            "stru_fields": total_stru_fields,
            "high_issues": len(issues),
            "warnings": len(warnings),
            "suppressed": len(suppressed),
            "compile_artifacts": compile_artifacts,
        },
        "issues": issues,
        "warnings": warnings,
        "suppressed": suppressed,
        "notice": "本工具仅完成原生二进制静态质检，不能替代逐拍逻辑审核、AutoShop F7 全部编译或离线仿真验收。",
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="汇川 AutoShop 原生工程自动化静态质检脚本")
    ap.add_argument("project_dir", help="包含 .hcp 与 .LD 的 AutoShop 工程目录")
    ap.add_argument("--io-blocks", default="", help="逗号分隔的 IO 映射块名（允许出现裸 X/Y）")
    ap.add_argument("--strict-hcpp", action="store_true", help="将 .hcpp 与磁盘不同步或压缩差异作为高危错误处理")
    ap.add_argument("--rule", default="", help="仅执行指定规则，如 I01,I04,I08")
    ap.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")
    args = ap.parse_args(argv)

    io_blks = [x.strip() for x in args.io_blocks.split(",") if x.strip()] or None
    rules = [x.strip() for x in args.rule.split(",") if x.strip()] or None

    try:
        report = audit_project_data(args.project_dir, io_blocks=io_blks, strict_hcpp=args.strict_hcpp, only_rules=rules)
    except AuditParseError as ex:
        if args.json:
            print(json.dumps({"status": "PARSE_ERROR", "exit_code": 2, "error": str(ex)}, ensure_ascii=False, indent=2))
        else:
            print(f"[PARSE_ERROR] {ex}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        s = report["summary"]
        hcpp_info = s["hcpp"]
        ca = s["compile_artifacts"]
        print(f"=== INOVANCE AUTOSHOP STATIC AUDIT: {pathlib.Path(args.project_dir).name} ===")
        print(f"  Programs (LD)  : {s['ld_files']} files, {s['networks']} networks")
        print(f"  FB / FC blocks : {s['fb_fc_files']} files ({s['fb_vars']} local vars)")
        print(f"  Globals (GVT)  : {s['gvt_files']} user tables ({s['gvt_vars']} vars) | Structs: {s['stru_files']} ({s['stru_fields']} fields)")
        if hcpp_info["present"]:
            sync_txt = "in-sync" if not hcpp_info["out_of_sync"] else f"{len(hcpp_info['out_of_sync'])} out-of-sync"
            print(f"  Archive (HCPP) : {hcpp_info['members']} members | roundtrip={hcpp_info['roundtrip_ok']} | {sync_txt}")
        print(f"  Build files    : Output.prg={ca['Output.prg']}, userprog.prg={ca['userprog.prg']}, il_log.log={ca['il_log.log']}")
        if report["suppressed"]:
            print(f"  Justified allow: {len(report['suppressed'])}")
        if report["warnings"]:
            print(f"  WARNINGS ({len(report['warnings'])}):")
            for w in report["warnings"]:
                print("    ~", w["message"])
        if report["issues"]:
            print(f"FAILED WITH {len(report['issues'])} HIGH ISSUE(S):")
            for it in report["issues"]:
                print("    !", it["message"])
        else:
            print("ALL STATIC HIGH-PRIORITY CHECKS PASSED!")

    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
