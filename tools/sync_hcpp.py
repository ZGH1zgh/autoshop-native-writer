#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Synchronize and verify an AutoShop project's .hcpp archive against disk files."""

import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from autoshop_writer import sync_hcpp, verify_hcpp


def main() -> int:
    ap = argparse.ArgumentParser(description="按磁盘源文件同步重建并校验 AutoShop .hcpp 归档")
    ap.add_argument("project_dir", type=Path, help="包含 .hcp 与源文件的工程目录")
    ap.add_argument("--seed", type=Path, default=None, help="可选 .hcpp 容器种子文件")
    args = ap.parse_args()

    hcpp = sync_hcpp(args.project_dir, seed_hcpp=args.seed)
    report = verify_hcpp(hcpp, project_dir=args.project_dir)
    print(f"Synced : {report['path']} ({report['size']} bytes, {report['members']} members)")
    print(f"Verify : roundtrip_ok={report['roundtrip_ok']}, out_of_sync={len(report['out_of_sync'])}")
    return 0 if report["roundtrip_ok"] and not report["out_of_sync"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
