#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Example 02: Build a complete Easy521 native project via AutoShopProjectBuilder.

Demonstrates:
  - Zero-modification reuse of standard template FBs & structures (SHA-256 verified)
  - Custom structure (.stru), custom FB (.FB), custom FC (.FC)
  - Categorized global variable tables (.gvt) with scalar, struct, arrays & RETAIN
  - Native FB instance table (功能块实例.fbi)
  - MAIN.LD & subroutines (.LD) with graphical FB/FC calls and timer block (TON)
  - Numbered Chinese folders in folder.txt, full .hcp XML registration, synced .hcpp
  - Built-in binary readback & strict static audit
"""

import argparse
from pathlib import Path
import sys
import tempfile

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from autoshop_writer import (
    AutoShopProjectBuilder,
    DataType,
    VarCategory,
    audit_project_data,
    build_io_initial,
    build_struct_initial,
    coil,
    compare_contact,
    contact,
    fb_call,
    fb_var,
    fc_call,
    fc_var,
    instruction,
    nc_contact,
    network,
    primitive_array_var,
    rising_contact,
    rung,
    scalar_var,
    struct_array_var,
    struct_var,
    timer_node,
)


INPUT_POINTS = (
    "启动按钮 X0",
    "停止按钮 X1",
    "急停常闭 X2",
    "光电检测 X3",
    "备用输入 X4",
    "备用输入 X5",
    "备用输入 X6",
    "备用输入 X7",
)

OUTPUT_POINTS = (
    "运行指示灯 Y0",
    "报警指示灯 Y1",
    "电机接触器 Y2",
    "备用输出 Y3",
    "备用输出 Y4",
    "备用输出 Y5",
    "备用输出 Y6",
    "备用输出 Y7",
)


def build_demo_project(output_dir: Path, project_name: str = "Easy521_NativeDemo") -> dict:
    builder = AutoShopProjectBuilder(
        output_dir,
        project_name,
        description="AutoShop 原生二进制写入高阶示例：标准块复用与自定义 FB FC",
    )

    # 1. Reuse read-only standard FBs from templates/easy521-standard-plc/
    builder.copy_standard_fb("mapDigitalInputGroup")
    builder.copy_standard_fb("mapDigitalOutputGroup")

    # 2. Define IO status structures and a custom application structure
    builder.add_io_struct("inputGroupStatus", "输入状态位")
    builder.add_io_struct("outputGroupStatus", "输出状态位")
    builder.add_struct(
        "demoControlData",
        [
            ("", DataType.BOOL, "startCmd", "启动请求"),
            ("", DataType.BOOL, "stopCmd", "停止请求"),
            ("", DataType.BOOL, "running", "运行状态"),
            ("", DataType.REAL, "speedPercent", "速度百分比设定"),
        ],
    )

    # 3. Define a custom native Function Block (.FB): start/stop latch with fault interlock
    latch_vars = [
        fb_var("BOOL", DataType.BOOL, "startIn", "启动触发信号", VarCategory.INPUT),
        fb_var("BOOL", DataType.BOOL, "stopIn", "停止触发信号", VarCategory.INPUT),
        fb_var("BOOL", DataType.BOOL, "faultIn", "外部故障互锁", VarCategory.INPUT),
        fb_var("BOOL", DataType.BOOL, "runOut", "运行保持输出", VarCategory.OUTPUT),
    ]
    latch_nets = [
        network(
            "启动自保持与停止故障互锁",
            [
                rung([contact("startIn"), nc_contact("stopIn"), nc_contact("faultIn")], [instruction("SET runOut")]),
            ],
        ),
        network(
            "停止或故障时复位运行输出",
            [
                rung([contact("stopIn")], [instruction("RST runOut")]),
                rung([contact("faultIn")], [instruction("RST runOut")]),
            ],
        ),
    ]
    builder.add_fb("simpleStartStop", latch_vars, latch_nets)

    # 4. Define a custom native Function (.FC): clamp percentage into [0.0, 100.0]
    clamp_vars = [
        fc_var("REAL", DataType.REAL, "rawPercent", "原始百分比输入", VarCategory.INPUT),
        fc_var("REAL", DataType.REAL, "safePercent", "限幅后百分比输出", VarCategory.OUTPUT),
    ]
    clamp_nets = [
        network("限幅低于零归零", [rung([compare_contact("FLDD<= rawPercent E0.0")], [instruction("EMOV E0.0 safePercent")])]),
        network("限幅高于一百封顶", [rung([compare_contact("FLDD>= rawPercent E100.0")], [instruction("EMOV E100.0 safePercent")])]),
        network(
            "正常范围透传",
            [
                rung(
                    [compare_contact("FLDD> rawPercent E0.0"), compare_contact("FLDD< rawPercent E100.0")],
                    [instruction("EMOV rawPercent safePercent")],
                )
            ],
        ),
    ]
    builder.add_fc("clampPercent", clamp_vars, clamp_nets)

    # 5. Categorized global variable tables (.gvt)
    in_bits_init = build_io_initial(
        "AB", "输入位组", [("本体输入采集组 X0-X7", INPUT_POINTS)], include_byte=True, byte_comments=("本体输入字节 X0-X7",)
    )
    in_stat_init = build_io_initial("BITS", "输入状态位组", [("本体输入状态组 X0-X7", INPUT_POINTS)])
    out_cmd_init = build_io_initial(
        "AB", "输出位组", [("本体输出命令组 Y0-Y7", OUTPUT_POINTS)], include_byte=True, byte_comments=("本体输出字节 Y0-Y7",)
    )
    out_stat_init = build_io_initial("BITS", "输出状态位组", [("本体输出状态组 Y0-Y7", OUTPUT_POINTS)])

    builder.add_gvt(
        "inputs",
        [
            struct_array_var("inputBits", "_uBOOL8_UNION_DUT", 1, in_bits_init, "本体输入采集", address=0x02100000),
            struct_array_var("inputStatus", "inputGroupStatus", 1, in_stat_init, "本体输入状态", address=0x02100010),
        ],
        folder="输入输出",
    )
    builder.add_gvt(
        "outputs",
        [
            struct_array_var("outputCommands", "_uBOOL8_UNION_DUT", 1, out_cmd_init, "本体输出命令", address=0x02100020),
            struct_array_var("outputStatus", "outputGroupStatus", 1, out_stat_init, "本体输出状态", address=0x02100030),
        ],
        folder="输入输出",
    )

    ctrl_init = build_struct_initial(
        [
            ("startCmd", "OFF", "HMI启动命令"),
            ("stopCmd", "OFF", "HMI停止命令"),
            ("running", "OFF", "设备运行状态"),
            ("speedPercent", "50.0", "速度百分比设定"),
        ]
    )
    builder.add_gvt(
        "HmiControl",
        [
            struct_var("demoCtrl", "demoControlData", ctrl_init, "示范控制数据结构", address=0x02100100),
            scalar_var(DataType.REAL, "appliedSpeed", "50.0", "限幅后有效速度百分比"),
            scalar_var(DataType.BOOL, "enableDrive", "OFF", "驱动使能 掉电保持", retain=True),
        ],
        folder="HMI",
    )
    builder.add_gvt(
        "LogicFlags",
        [
            scalar_var(DataType.BOOL, "startMerged", "OFF", "物理与HMI合并启动信号"),
            scalar_var(DataType.BOOL, "stopMerged", "OFF", "物理与HMI合并停止信号"),
            scalar_var(DataType.BOOL, "estopFault", "OFF", "急停故障状态"),
            scalar_var(DataType.BOOL, "runDelayDone", "OFF", "运行延时确认完成"),
            primitive_array_var("diagFlags", DataType.BOOL, 2, "[\x07启动诊断, \x07运行诊断]", "诊断标志数组", address=0x02100200),
        ],
        folder="逻辑变量",
    )

    # 6. Register FB instances in 功能块实例.fbi
    builder.add_fbi("inputGroup1", "mapDigitalInputGroup", "本体输入采集实例 X0-X7")
    builder.add_fbi("outputGroup1", "mapDigitalOutputGroup", "本体输出刷新实例 Y0-Y7")
    builder.add_fbi("startStopFb", "simpleStartStop", "启停控制自定义功能块实例")

    # 7. Write MAIN.LD & subroutines (.LD)
    builder.set_main(
        [
            network("输入采集子程序调用", [rung([contact("TRUE")], [instruction("CALL SBR_inputMapping")])]),
            network("主工艺逻辑子程序调用", [rung([contact("TRUE")], [instruction("CALL SBR_demoLogic")])]),
            network("输出刷新子程序调用", [rung([contact("TRUE")], [instruction("CALL SBR_outputMapping")])]),
        ]
    )
    builder.add_subroutine(
        "SBR_inputMapping",
        [
            network(
                "调用本体8点输入采集标准功能块",
                [
                    rung(
                        [contact("TRUE")],
                        [
                            fb_call(
                                "mapDigitalInputGroup",
                                "inputGroup1",
                                inputs=[("startOffset", "K0")],
                                inouts=[("groupBits", "inputBits[0]"), ("groupStatus", "inputStatus[0]")],
                            )
                        ],
                    )
                ],
            )
        ],
        folder="01_输入采集",
    )
    builder.add_subroutine(
        "SBR_demoLogic",
        [
            network(
                "合并物理与HMI启动请求并判断急停",
                [
                    rung([rising_contact("inputStatus[0].bits[0]")], [instruction("SET startMerged")]),
                    rung([contact("demoCtrl.startCmd")], [instruction("SET startMerged")]),
                    rung([nc_contact("inputStatus[0].bits[2]")], [coil("estopFault")]),
                ],
            ),
            network(
                "合并停止请求",
                [
                    rung([contact("inputStatus[0].bits[1]")], [instruction("SET stopMerged")]),
                    rung([contact("demoCtrl.stopCmd")], [instruction("SET stopMerged")]),
                ],
            ),
            network(
                "调用自定义启停功能块并清脉冲握手",
                [
                    rung(
                        [contact("TRUE")],
                        [
                            fb_call(
                                "simpleStartStop",
                                "startStopFb",
                                inputs=[("startIn", "startMerged"), ("stopIn", "stopMerged"), ("faultIn", "estopFault")],
                                outputs=[("runOut", "demoCtrl.running")],
                            ),
                            instruction("RST startMerged"),
                            instruction("RST stopMerged"),
                        ],
                    )
                ],
            ),
            network(
                "调用速度百分比限幅函数并计时确认运行",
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
                    rung([contact("demoCtrl.running")], [timer_node("TON", "T#500ms", "runDelayDone")]),
                ],
            ),
            network(
                "驱动物理输出命令映射位",
                [
                    rung([contact("demoCtrl.running")], [coil("outputCommands[0].ab[0]")]),
                    rung([contact("estopFault")], [coil("outputCommands[0].ab[1]")]),
                    rung([contact("runDelayDone")], [coil("outputCommands[0].ab[2]")]),
                ],
            ),
        ],
        folder="02_工艺逻辑",
    )
    builder.add_subroutine(
        "SBR_outputMapping",
        [
            network(
                "调用本体8点输出刷新标准功能块",
                [
                    rung(
                        [contact("TRUE")],
                        [
                            fb_call(
                                "mapDigitalOutputGroup",
                                "outputGroup1",
                                inputs=[("startOffset", "K0")],
                                inouts=[("groupCommands", "outputCommands[0]"), ("groupStatus", "outputStatus[0]")],
                            )
                        ],
                    )
                ],
            )
        ],
        folder="03_输出刷新",
    )

    summary = builder.build(overwrite=True, sync_archive=True, verify=True)
    audit = audit_project_data(output_dir, strict_hcpp=True)
    assert audit["status"] == "PASS", audit["issues"]
    summary["audit_status"] = audit["status"]
    return summary


def main() -> int:
    ap = argparse.ArgumentParser(description="使用高阶 API 生成完整 Easy521 原生工程样例")
    ap.add_argument("--output", type=Path, default=None, help="输出工程目录（默认系统临时目录）")
    ap.add_argument("--project-name", default="Easy521_NativeDemo", help="工程名")
    args = ap.parse_args()

    dst = args.output.resolve() if args.output else Path(tempfile.mkdtemp(prefix="autoshop-custom-demo-")) / args.project_name
    summary = build_demo_project(dst, args.project_name)
    print("Built and verified:", summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
