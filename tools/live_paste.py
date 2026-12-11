#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Mode 2 live clipboard hot-paste CLI for an already-open AutoShop V4.12 project.

Default behavior (Mode 2):
  - Encodes ladder networks ('LD Clip Format V3') or GVT rows ('H530 UDV Clip Format')
  - Snapshots user's current text clipboard
  - Verifies unique AutoShop.exe window -> activates -> sends Ctrl+V (optional --compile sends F7)
  - Restores user's original text clipboard cleanly

Pass --clipboard-only to only load Windows clipboard without switching focus or sending Ctrl+V.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from autoshop_writer import (
    export_gvt_csv,
    import_gvt_csv_live,
    live_paste_gvt,
    live_paste_ladder,
    read_autoshop_clipboard,
)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="AutoShop V4.12 实时热粘贴与秒级变量表导入工具（默认 Mode 2 自动执行 + 还原原剪贴板）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_ld = sub.add_parser("ladder", help="向已打开的梯形图（.LD/.FB/.FC）实时粘贴一个或多个网络")
    p_ld.add_argument("--spec", type=Path, required=True, help="JSON 文件路径（列表形式的 network/alternatives 结构）")
    p_ld.add_argument("--title", default="", help="可选：当打开多个 AutoShop 窗口时按标题关键字过滤")
    p_ld.add_argument("--clipboard-only", action="store_true", help="仅写入剪贴板，不自动切窗口按 Ctrl+V")
    p_ld.add_argument("--stream-elements", action="store_true", help="逐触点/逐指令/逐功能块高速流式粘贴（保持尾部空网络不删不乱）")
    p_ld.add_argument("--stream-networks", action="store_true", help="逐网络高速流式粘贴（自上而下依次落位，保持尾部空网络）")
    p_ld.add_argument("--element-delay", type=float, default=0.065, help="逐触点粘贴间隔秒数（默认 0.065s）")
    p_ld.add_argument("--network-delay", type=float, default=0.11, help="逐网络/分支整网粘贴间隔秒数（默认 0.11s）")
    p_ld.add_argument("--save", action="store_true", help="粘贴后自动按 Ctrl+S 保存")
    p_ld.add_argument("--no-maximize", action="store_true", help="保持 AutoShop 当前窗口大小，不自动最大化")
    p_ld.add_argument("--compile", action="store_true", help="自动粘贴后顺手按 F7 全部编译")
    p_ld.add_argument("--no-restore", action="store_true", help="自动粘贴后不恢复用户原有文本剪贴板")
    p_ld.add_argument("--max-cond-w", type=int, default=18, help="梯形图单支路最大条件列宽（默认 18）")

    p_gvt = sub.add_parser("gvt", help="向已打开的全局变量表（.gvt）导入（默认原厂 CSV 秒导）或热粘贴变量")
    p_gvt.add_argument("--spec", type=Path, required=True, help="JSON 文件路径（列表形式的变量字典）")
    p_gvt.add_argument("--method", choices=("csv-import", "clipboard"), default="csv-import", help="默认 csv-import（原厂右键导入，~1 秒完成零重名）")
    p_gvt.add_argument("--csv-out", type=Path, default=None, help="可选：保存生成的原厂 GBK CSV 文件路径")
    p_gvt.add_argument("--export-only", action="store_true", help="仅导出原厂 GBK CSV 文件，不自动操作 AutoShop")
    p_gvt.add_argument("--title", default="", help="可选：按 AutoShop 窗口标题关键字过滤")
    p_gvt.add_argument("--clipboard-only", action="store_true", help="配合 --method clipboard 仅写入剪贴板不自动切窗口")
    p_gvt.add_argument("--no-maximize", action="store_true", help="保持 AutoShop 当前窗口大小，不自动最大化")
    p_gvt.add_argument("--compile", action="store_true", help="自动操作后顺手按 F7 全部编译")
    p_gvt.add_argument("--no-restore", action="store_true", help="自动粘贴后不恢复用户原有文本剪贴板")

    sub.add_parser("inspect", help="解码并查看当前 Windows 剪贴板中的 AutoShop 原生数据")

    args = ap.parse_args(argv)
    if args.cmd == "inspect":
        info = read_autoshop_clipboard()
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    raw = json.loads(args.spec.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"{args.spec} must contain a JSON array")

    if args.cmd == "ladder":
        res = live_paste_ladder(
            raw,
            auto_paste=not args.clipboard_only,
            maximize=not args.no_maximize,
            stream_elements=args.stream_elements,
            stream_networks=args.stream_networks,
            element_delay_sec=args.element_delay,
            network_delay_sec=args.network_delay,
            save_after=args.save,
            title_contains=args.title,
            trigger_compile=args.compile,
            restore_clipboard=not args.no_restore,
            max_cond_w=args.max_cond_w,
        )
    elif args.method == "csv-import":
        if args.export_only:
            out_csv = args.csv_out or args.spec.with_suffix(".csv")
            saved_path = export_gvt_csv(raw, out_csv)
            res = {"mode": "csv_export_only", "csv_path": str(saved_path), "rows": len(raw)}
        else:
            res = import_gvt_csv_live(
                raw,
                csv_path=args.csv_out,
                title_contains=args.title,
                maximize=not args.no_maximize,
                save_after=True,
            )
    else:
        res = live_paste_gvt(
            raw,
            auto_paste=not args.clipboard_only,
            maximize=not args.no_maximize,
            title_contains=args.title,
            trigger_compile=args.compile,
            restore_clipboard=not args.no_restore,
        )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
