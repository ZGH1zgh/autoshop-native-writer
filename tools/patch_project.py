#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CLI for surgical in-place AutoShop project patching & one-command rollback."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from autoshop_writer import AutoShopProjectPatcher, rollback_last_patch


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="AutoShop 工程原地增量微调与回滚工具")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_cmt = sub.add_parser("update-comment", help="原地修改已有 .gvt 中单个变量的注释（保留其他文件零改动）")
    p_cmt.add_argument("project_dir", type=Path, help="已有工程目录")
    p_cmt.add_argument("--gvt", required=True, help="全局变量表名（不含 .gvt）")
    p_cmt.add_argument("--var", required=True, help="变量名")
    p_cmt.add_argument("--comment", required=True, help="新中文注释（禁止出现 () [] , :=）")
    p_cmt.add_argument("--no-backup", action="store_true", help="跳过修改前自动备份")

    p_rb = sub.add_parser("rollback", help="一键回滚最近一次原地增量修改快照并重同步 .hcpp")
    p_rb.add_argument("project_dir", type=Path, help="已有工程目录")

    args = ap.parse_args(argv)
    if args.cmd == "rollback":
        res = rollback_last_patch(args.project_dir, sync_archive=True)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    patcher = AutoShopProjectPatcher(args.project_dir)
    patcher.update_gvt_comment(args.gvt, args.var, args.comment)
    res = patcher.commit(backup=not args.no_backup, sync_archive=True, verify=True)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
