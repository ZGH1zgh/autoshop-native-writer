#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Inspect any AutoShop template project directory or .hcpp archive and emit interface specs."""

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from autoshop_writer import inspect_template, render_template_markdown


def main() -> int:
    ap = argparse.ArgumentParser(description="扫描任意 AutoShop 模板工程目录或 .hcpp，输出机型、FB/FC 引脚与结构体清单")
    ap.add_argument("target", type=Path, help="用户自定义 AutoShop 模板工程目录或 .hcpp 归档文件路径")
    ap.add_argument("--json", action="store_true", help="输出结构化 JSON（默认输出 Markdown 清单）")
    ap.add_argument("--output", "-o", type=Path, default=None, help="可选：将扫描清单保存到文件")
    args = ap.parse_args()

    info = inspect_template(args.target)
    rendered = json.dumps(info, ensure_ascii=False, indent=2) if args.json else render_template_markdown(info)
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
        print(f"Wrote template specification to: {args.output}")
    else:
        print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
