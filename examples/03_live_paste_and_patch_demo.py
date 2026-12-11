#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Example 03: In-place surgical patching + Mode 2 live clipboard hot-paste demo.

Demonstrates:
  1. AutoShopProjectPatcher: surgically modifies 1 GVT variable + 1 subroutine in an existing
     project without rebuilding a new folder, then rolls back cleanly with rollback_last_patch().
  2. Mode 2 live_paste_ladder / live_paste_gvt (when --live is passed with AutoShop open):
     auto-activates AutoShop, pastes native 'LD Clip Format V3' / 'H530 UDV Clip Format',
     optionally triggers F7, and restores the user's original clipboard text.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tempfile

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "examples"))

from autoshop_writer import (
    AutoShopProjectPatcher,
    DataType,
    coil,
    contact,
    fc_call,
    live_paste_gvt,
    live_paste_ladder,
    nc_contact,
    network,
    rollback_last_patch,
    rung,
    scalar_var,
    timer_node,
)


def demo_inplace_patch(project_dir: Path) -> dict:
    patcher = AutoShopProjectPatcher(project_dir)
    # 1. Append a brand-new variable to existing LogicFlags.gvt without touching existing vars
    patcher.upsert_gvt_vars(
        "LogicFlags",
        [scalar_var(DataType.REAL, "patchGain", "1.5", "原地补丁新增比例系数", retain=True)],
    )
    # 2. Surgically update 1 comment inside HmiControl.gvt
    patcher.update_gvt_comment("HmiControl", "appliedSpeed", "原地补丁更新限幅后有效速度")
    # 3. Add 1 brand-new subroutine without touching MAIN or any other .LD
    patcher.upsert_subroutine(
        "SBR_patchDiag",
        [network("原地增量新增诊断子程序", [rung([contact("enableDrive")], [coil("diagFlags[0]")])])],
        folder="02_工艺逻辑",
    )
    res = patcher.commit(backup=True, sync_archive=True, verify=True, check_not_open=False)
    print("Patched in-place:", json.dumps(res, ensure_ascii=False, indent=2))
    return res


def demo_live_paste(*, auto_paste: bool = True, trigger_compile: bool = False, title: str = "") -> None:
    nets = [
        network(
            "Mode2实时热粘贴_函数与定时示例",
            [
                rung(
                    [contact("TRUE")],
                    [
                        fc_call(
                            "clampPercent",
                            inputs=[("rawPercent", "demoCtrl.speedPercent")],
                            outputs=[("safePercent", "appliedSpeed")],
                        )
                    ],
                ),
                rung([contact("enableDrive"), nc_contact("estopFault")], [timer_node("TONR", "K300", "diagFlags[1]")]),
            ],
        )
    ]
    res = live_paste_ladder(
        nets,
        auto_paste=auto_paste,
        title_contains=title,
        trigger_compile=trigger_compile,
        restore_clipboard=True,
    )
    print("Live paste ladder result:", json.dumps(res, ensure_ascii=False, indent=2))


def main() -> int:
    ap = argparse.ArgumentParser(description="演示原地增量补丁与 Mode 2 实时剪贴板热粘贴")
    ap.add_argument("--live-ladder", action="store_true", help="向当前已打开的 AutoShop 梯形图窗口执行 Mode 2 自动直贴")
    ap.add_argument("--live-gvt", action="store_true", help="向当前已打开的 AutoShop 变量表窗口执行 Mode 2 自动直贴")
    ap.add_argument("--clipboard-only", action="store_true", help="配合 --live-* 仅写入剪贴板不自动切窗口")
    ap.add_argument("--compile", action="store_true", help="配合 --live-* 自动粘贴后按 F7 编译")
    ap.add_argument("--title", default="", help="AutoShop 窗口标题过滤关键字")
    args = ap.parse_args()

    if args.live_ladder:
        demo_live_paste(auto_paste=not args.clipboard_only, trigger_compile=args.compile, title=args.title)
        return 0
    if args.live_gvt:
        res = live_paste_gvt(
            [
                {"name": "liveGain", "type": "REAL", "initial": "1.5", "retain": True, "comment": "热粘贴浮点系数"},
                {"name": "liveReady", "type": "BOOL", "initial": "OFF", "retain": False, "comment": "热粘贴就绪标志"},
            ],
            auto_paste=not args.clipboard_only,
            title_contains=args.title,
            trigger_compile=args.compile,
            restore_clipboard=True,
        )
        print("Live paste GVT result:", json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    # Offline demo: build demo02 -> patch in-place -> rollback cleanly
    import importlib.util

    spec = importlib.util.spec_from_file_location("demo02", REPO_ROOT / "examples" / "02_build_custom_fb_fc_project.py")
    demo02 = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(demo02)

    dst = Path(tempfile.mkdtemp(prefix="autoshop-patch-demo-")) / "Easy521_NativeDemo"
    demo02.build_demo_project(dst, "Easy521_NativeDemo")
    demo_inplace_patch(dst)
    rb = rollback_last_patch(dst, sync_archive=True)
    print("Rolled back cleanly:", json.dumps(rb, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
