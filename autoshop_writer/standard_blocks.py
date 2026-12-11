# -*- coding: utf-8 -*-
"""Reusable G1–G12 & template-aligned standard PLC block generators and fast disk table readers.

Eliminates repetitive hand-authoring during incremental additions ("新增轴/新增气缸"):
  - read_fbi_instances(fbi_path): read existing FB instances in <1ms even while AutoShop is open
  - read_gvt_variables(gvt_path): read existing scalar/struct GVT entries in <1ms for fast upsert
  - export_fbi_csv(instances, output_path): generate native AutoShop GBK CSV for 功能块实例 -> 导入(M)
  - build_standard_axis_networks(...): 1-call 16-network template-aligned axisControl + collectAxisAlarm POU
  - build_standard_cylinder_networks(...): 1-call 4-network template-aligned singleValveCylinder POU
  - build_io_mapping_networks(...) / build_signal_tower_network(...): 1-call IO & signalTower POUs
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import native_helpers as nh
from . import native_ld as ld
from .project_writer import (
    DataType,
    coil,
    compare_contact,
    contact,
    fb_call,
    fc_call,
    get_standard_template_dir,
    instruction,
    nc_contact,
    network,
    rung,
    timer_node,
    validate_gvt_comment,
)

_KIND_TO_DTYPE = {
    int(DataType.BOOL): "BOOL",
    int(DataType.INT): "INT",
    int(DataType.DINT): "DINT",
    int(DataType.REAL): "REAL",
}


def _sized_fb(fb_name: str, instance: str, *, inputs=(), inouts=(), outputs=(), width: int | None = None, height: int | None = None) -> dict:
    node = fb_call(fb_name, instance, inputs=inputs, inouts=inouts, outputs=outputs)
    if width is not None:
        node["width"] = width
    if height is not None:
        node["height"] = height
    return node


def _sized_fc(fc_name: str, *, inputs=(), outputs=(), width: int | None = None, height: int | None = None) -> dict:
    node = fc_call(fc_name, inputs=inputs, outputs=outputs)
    if width is not None:
        node["width"] = width
    if height is not None:
        node["height"] = height
    return node


# ---------------------------------------------------------------------------
# Fast unlocked disk readers (<1ms even while AutoShop has the project open)
# ---------------------------------------------------------------------------

def read_fbi_instances(fbi_path: Path | str) -> list[dict[str, str]]:
    """Parse AutoShop '功能块实例.fbi' into [{'name', 'type', 'comment'}, ...] in <1ms."""
    raw = Path(fbi_path).read_bytes()
    r = ld.Reader(raw, 217)
    cnt = r.i()
    out: list[dict[str, str]] = []
    for _ in range(cnt):
        _k1 = r.i()
        _k2 = r.i()
        nm = r.s()
        _ini = r.s()
        _fl = r.take(8)
        cmt = r.s()
        marker = r.take(3)
        if marker != b"\xff\xfe\xff":
            raise ValueError(f"Unexpected .fbi marker for {nm!r}: {marker.hex()}")
        al = r.take(1)[0]
        r.take(al * 2)
        r.take(8)
        fb_type = r.s()
        r.take(8)
        out.append({"name": nm, "type": fb_type, "comment": cmt})
    return out


def export_fbi_csv(
    instances: list[dict[str, str] | tuple[str, str, str]],
    output_path: Path | str,
    *,
    check_comment: bool = True,
) -> Path:
    """Export FB instance rows to AutoShop V4.12 native GBK CSV for '功能块实例 -> 右键 -> 导入(M)'."""
    if not instances:
        raise ValueError("instances must not be empty")
    lines = ["序号,变量名,数据类型,隐藏初始值,初始值,注释,"]
    for idx, item in enumerate(instances, start=1):
        if isinstance(item, dict):
            name = str(item["name"]).strip()
            fb_type = str(item["type"]).strip()
            comment = str(item.get("comment", ""))
        else:
            name, fb_type, comment = (str(item[0]).strip(), str(item[1]).strip(), str(item[2]))
        if not name or not fb_type:
            raise ValueError(f"Invalid FB instance entry: {item!r}")
        if check_comment:
            comment = validate_gvt_comment(comment)
        safe_comment = comment.replace(",", "，").replace("\r", " ").replace("\n", " ")
        lines.append(f"{idx},{name},{fb_type},, ...,{safe_comment},".replace(", ...,", ",...,"))
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(("\r\n".join(lines) + "\r\n").encode("gbk"))
    return out


def read_gvt_variables(gvt_path: Path | str) -> list[dict[str, Any]]:
    """Read scalar & struct entries from an AutoShop .gvt file into CSV-ready dicts (<1ms, unlocked)."""
    raw = Path(gvt_path).read_bytes()
    r = ld.Reader(raw, 217)
    cnt = r.i()
    out: list[dict[str, Any]] = []
    for _ in range(cnt):
        k = r.i()
        _k2 = r.i()
        nm = r.s()
        ini = r.s()
        fl = r.take(8)
        note = r.s()
        marker = r.take(3)
        if marker != b"\xff\xfe\xff":
            raise ValueError(f"Unexpected .gvt marker for {nm!r}: {marker.hex()}")
        al = r.take(1)[0]
        alias = r.take(al * 2).decode("utf-16le")
        r.take(9 if k == 128 else 8)
        dtype = _KIND_TO_DTYPE.get(k, "")
        if k == 128:
            _k128 = r.i()
            sub = r.i()
            num = r.i()
            sub_name = r.s() if sub in (64, 256) else _KIND_TO_DTYPE.get(sub, str(sub))
            r.take(12)
            dtype = f"{sub_name}[{num}]"
        elif k in (64, 256):
            dtype = r.s()
        retain = bool(fl[0] == 2)
        entry: dict[str, Any] = {
            "name": nm,
            "type": dtype,
            "initial": ini,
            "retain": retain,
            "scope": "私有",
            "comment": note,
            "address": alias,
            "kind_code": k,
        }
        # Parse struct initial strings like '(bypassSensors:=OFF\x07..., timeoutMs:=3000\x07...)' for CSV sub-rows
        if k == 64 and ini.startswith("(") and ini.endswith(")"):
            members: list[dict[str, str]] = []
            body = ini[1:-1]
            for seg in body.split(","):
                seg = seg.strip()
                if ":=" not in seg:
                    continue
                mname, rest = seg.split(":=", 1)
                if "\x07" in rest:
                    mval, mcmt = rest.split("\x07", 1)
                else:
                    mval, mcmt = rest, ""
                mname, mval, mcmt = mname.strip(), mval.strip(), mcmt.strip()
                mtype = "BOOL" if mval in ("ON", "OFF") else ("REAL" if "." in mval else "DINT")
                members.append({"name": mname, "type": mtype, "initial": mval, "comment": mcmt})
            entry["members"] = members
        out.append(entry)
    return out


# ---------------------------------------------------------------------------
# 1-Line G1–G12 & Template-Aligned Standard Network Generators
# ---------------------------------------------------------------------------

def build_standard_axis_networks(
    axis_index: int,
    *,
    axis_name: str | None = None,
    fb_instance: str | None = None,
    alarm_instance: str | None = None,
    axis_label: str | None = None,
    target_label: str = "目标位置",
    slave_config_var: str = "axisSlaveConfigured",
    estop_var: str = "e_Stop",
    hmi_reset_var: str = "hmiResetCmd",
    hmi_stop_var: str = "hmiStopCmd",
    reset_btn_input: str | None = "inputStatus[0].bits[2]",
    stop_btn_input: str | None = "inputStatus[0].bits[1]",
    machine_alarm_var: str = "machineAlarm",
    reset_complete_var: str = "machineResetComplete",
) -> list[dict]:
    """Generate the complete 16-network template-aligned single-axis control POU (G1–G12, zero *Aborted)."""
    i = int(axis_index)
    ax = axis_name or f"Axis_{i}"
    fb = fb_instance or f"axis{i}Fb"
    alm_fb = alarm_instance or f"axis{i}AlarmFb"
    lbl = axis_label or f"轴{i}"

    reset_alts = [[contact(hmi_reset_var)]]
    if reset_btn_input:
        reset_alts.append([contact(reset_btn_input)])

    stop_alts = [[contact(hmi_stop_var)]]
    if stop_btn_input:
        stop_alts.append([contact(stop_btn_input)])
    stop_alts.append([contact(machine_alarm_var)])

    return [
        network(
            f"调用{lbl}标准运动控制功能块",
            [
                rung(
                    [contact("TRUE")],
                    [
                        _sized_fb(
                            "axisControl",
                            fb,
                            inputs=[("axisRef", ax)],
                            inouts=[("axis", f"axisData[{i}]")],
                            width=4,
                            height=6,
                        )
                    ],
                )
            ],
        ),
        network(
            f"{lbl}伺服使能许可与急停联锁",
            [
                rung(
                    [contact(f"axisParam[{i}].driveEnable"), nc_contact(estop_var)],
                    [coil(f"axisData[{i}].powerEnable")],
                )
            ],
        ),
        {
            "comment": f"{lbl}加减速百分比下限保护与传输",
            "sections": [
                {
                    "rungs": [
                        rung([compare_contact(f"FLDD<= axisParam[{i}].accelerationPercent E0.0")], [instruction(f"DEMOV E5.0 axisParam[{i}].accelerationPercent")]),
                        rung([compare_contact(f"FLDD<= axisParam[{i}].decelerationPercent E0.0")], [instruction(f"DEMOV E5.0 axisParam[{i}].decelerationPercent")]),
                    ]
                },
                {
                    "prefix": [contact("TRUE")],
                    "rungs": [
                        rung([], [instruction(f"DEMOV axisParam[{i}].accelerationPercent axisData[{i}].accelerationPercent")]),
                        rung([], [instruction(f"DEMOV axisParam[{i}].decelerationPercent axisData[{i}].decelerationPercent")]),
                    ],
                },
            ],
        },
        network(
            f"{lbl}实时位置速度与转矩反馈",
            [
                rung([], [instruction(f"DEMOV axisData[{i}].actualPosition axisCtrl[{i}].actualPosition")]),
                rung([], [instruction(f"DEMOV axisData[{i}].actualVelocity axisCtrl[{i}].actualVelocity")]),
                rung([], [instruction(f"DEMOV axisData[{i}].actualTorque axisCtrl[{i}].actualTorque")]),
            ],
            prefix=[contact("TRUE")],
        ),
        {
            "comment": f"{lbl}软件限位参数同步与到达判断",
            "sections": [
                {
                    "rungs": [
                        rung([nc_contact(f"axisParam[{i}].softLimitEnable")], [coil(f"axisData[{i}].softLimitEnable"), coil(f"axisData[{i}].applySoftLimits")]),
                    ]
                },
                {
                    "prefix": [contact("TRUE")],
                    "rungs": [
                        rung([], [instruction(f"DEMOV axisParam[{i}].positiveLimit axisData[{i}].positiveLimit")]),
                        rung([], [instruction(f"DEMOV axisParam[{i}].negativeLimit axisData[{i}].negativeLimit")]),
                    ],
                },
                {
                    "prefix": [nc_contact(f"axisParam[{i}].softLimitEnable")],
                    "rungs": [
                        rung([compare_contact(f"FLDD>= axisCtrl[{i}].actualPosition axisData[{i}].positiveLimit")], [coil(f"axisCtrl[{i}].axisPositiveLimit")]),
                        rung([compare_contact(f"FLDD<= axisCtrl[{i}].actualPosition axisData[{i}].negativeLimit")], [coil(f"axisCtrl[{i}].axisnegativeLimit")]),
                    ],
                },
            ],
        },
        {
            "comment": f"到达软限位清除{lbl}同向及自动定位请求",
            "sections": [
                {
                    "rungs": [
                        rung([contact(f"axisCtrl[{i}].axisPositiveLimit")], [instruction(f"RST axisCtrl[{i}].jogForwardRequest")]),
                        rung([contact(f"axisCtrl[{i}].axisnegativeLimit")], [instruction(f"RST axisCtrl[{i}].jogReverseRequest")]),
                    ]
                },
                {
                    "alternatives": [[contact(f"axisCtrl[{i}].axisPositiveLimit")], [contact(f"axisCtrl[{i}].axisnegativeLimit")]],
                    "result": [instruction(f"RST axisCtrl[{i}].standbyRequest"), instruction(f"RST axisCtrl[{i}].targetRequest")],
                },
            ],
        },
        {
            "comment": f"{lbl}点动速度保护传输与点动触发",
            "sections": [
                {
                    "rungs": [
                        rung([compare_contact(f"FLDD<= axisParam[{i}].jogSpeedPercent E0.0")], [instruction(f"DEMOV E5.0 axisParam[{i}].jogSpeedPercent")]),
                        rung([contact("TRUE")], [instruction(f"DEMOV axisParam[{i}].jogSpeedPercent axisData[{i}].jogSpeedPercent")]),
                    ]
                },
                {
                    "prefix": [contact(reset_complete_var), contact(f"axisData[{i}].powerStatus")],
                    "rungs": [
                        rung([contact(f"axisCtrl[{i}].jogForwardRequest")], [coil(f"axisData[{i}].jogForward")]),
                        rung([contact(f"axisCtrl[{i}].jogReverseRequest")], [coil(f"axisData[{i}].jogBackward")]),
                    ],
                },
            ],
        },
        {
            "comment": f"{lbl}回原点延时与完成后自复位",
            "sections": [
                {"rungs": [rung([contact(f"axisCtrl[{i}].homeSearchRequest")], [timer_node("TONR", "K100", f"axisCtrl[{i}].homeDelay")])]},
                {"rungs": [rung([contact(f"axisCtrl[{i}].homeDelay"), contact(f"axisData[{i}].homeDone")], [instruction(f"RST axisCtrl[{i}].homeSearchRequest")])]},
            ],
        },
        {
            "comment": f"{lbl}回原点静止态门控与自保持触发",
            "prefix": [contact(f"axisCtrl[{i}].homeDelay")],
            "alternatives": [
                [compare_contact(f"LD= {ax}.wPLCOpenState K3")],
                [contact(f"axisData[{i}].homeExecute")],
            ],
            "result": coil(f"axisData[{i}].homeExecute"),
        },
        {
            "comment": f"{lbl}前往待机位置参数传输延时与互斥",
            "sections": [
                {"rungs": [rung([compare_contact(f"FLDD<= axisParam[{i}].standbySpeedPercent E0.0")], [instruction(f"DEMOV E5.0 axisParam[{i}].standbySpeedPercent")])]},
                {
                    "prefix": [contact(f"axisCtrl[{i}].standbyRequest")],
                    "rungs": [
                        rung([], [instruction(f"DEMOV axisParam[{i}].standbySpeedPercent axisData[{i}].autoSpeedPercent")]),
                        rung([], [instruction(f"DEMOV axisParam[{i}].standbyPosition axisData[{i}].absolutePosition")]),
                        rung([], [timer_node("TONR", "K100", f"axisCtrl[{i}].standbyDelay")]),
                        rung([], [instruction(f"RST axisCtrl[{i}].targetRequest"), instruction(f"RST axisCtrl[{i}].homeSearchRequest")]),
                    ],
                },
                {"rungs": [rung([contact(f"axisCtrl[{i}].standbyDelay"), contact(f"axisData[{i}].absoluteDone")], [instruction(f"RST axisCtrl[{i}].standbyRequest")])]},
            ],
        },
        {
            "comment": f"{lbl}前往{target_label}参数传输延时与互斥",
            "sections": [
                {"rungs": [rung([compare_contact(f"FLDD<= axisParam[{i}].targetSpeedPercent E0.0")], [instruction(f"DEMOV E5.0 axisParam[{i}].targetSpeedPercent")])]},
                {
                    "prefix": [contact(f"axisCtrl[{i}].targetRequest")],
                    "rungs": [
                        rung([], [instruction(f"DEMOV axisParam[{i}].targetSpeedPercent axisData[{i}].autoSpeedPercent")]),
                        rung([], [instruction(f"DEMOV axisParam[{i}].targetPosition axisData[{i}].absolutePosition")]),
                        rung([], [timer_node("TONR", "K100", f"axisCtrl[{i}].targetDelay")]),
                        rung([], [instruction(f"RST axisCtrl[{i}].standbyRequest"), instruction(f"RST axisCtrl[{i}].homeSearchRequest")]),
                    ],
                },
                {"rungs": [rung([contact(f"axisCtrl[{i}].targetDelay"), contact(f"axisData[{i}].absoluteDone")], [instruction(f"RST axisCtrl[{i}].targetRequest")])]},
            ],
        },
        {
            "comment": f"{lbl}绝对定位静止态门控与自保持触发",
            "alternatives": [
                [contact(f"axisCtrl[{i}].standbyDelay"), compare_contact(f"LD= {ax}.wPLCOpenState K3")],
                [contact(f"axisCtrl[{i}].standbyDelay"), contact(f"axisData[{i}].absoluteExecute")],
                [contact(f"axisCtrl[{i}].targetDelay"), compare_contact(f"LD= {ax}.wPLCOpenState K3")],
                [contact(f"axisCtrl[{i}].targetDelay"), contact(f"axisData[{i}].absoluteExecute")],
            ],
            "result": coil(f"axisData[{i}].absoluteExecute"),
        },
        {
            "comment": f"{lbl}运动撤令停止脉冲",
            "sections": [
                {
                    "alternatives": [
                        [contact(f"axisCtrl[{i}].homeSearchRequest")],
                        [contact(f"axisCtrl[{i}].standbyRequest")],
                        [contact(f"axisCtrl[{i}].targetRequest")],
                    ],
                    "result": timer_node("TOFR", "K100", f"axisCtrl[{i}].stopDelay"),
                },
                {"rungs": [rung([nc_contact(f"axisCtrl[{i}].stopDelay")], [instruction(f"PLS axisData[{i}].stopExecute")])]},
            ],
        },
        {
            "comment": f"{lbl}故障报警锁存与复位",
            "sections": [
                {
                    "alternatives": [
                        [compare_contact(f"LD<> axisData[{i}].axisFaultCode K0")],
                        [compare_contact(f"LD<> axisData[{i}].servoFaultCode K0")],
                    ],
                    "result": instruction(f"SET axisCtrl[{i}].axisFault"),
                },
                {"rungs": [rung([contact(f"axisData[{i}].instructionError")], [instruction(f"SET axisCtrl[{i}].instructionFault")])]},
                {
                    "alternatives": reset_alts,
                    "group": [
                        {
                            "alternatives": [
                                [compare_contact(f"LD<> axisData[{i}].axisFaultCode K0")],
                                [compare_contact(f"LD<> axisData[{i}].servoFaultCode K0")],
                            ],
                            "result": coil(f"axisData[{i}].resetExecute"),
                        },
                        {
                            "rungs": [
                                rung(
                                    [compare_contact(f"LD= axisData[{i}].axisFaultCode K0"), compare_contact(f"LD= axisData[{i}].servoFaultCode K0")],
                                    [instruction(f"RST axisCtrl[{i}].axisFault")],
                                ),
                                rung(
                                    [nc_contact(f"axisData[{i}].instructionError")],
                                    [instruction(f"RST axisCtrl[{i}].instructionFault")],
                                ),
                            ]
                        },
                    ],
                },
            ],
        },
        network(
            f"调用{lbl}标准报警采集功能块",
            [
                rung(
                    [contact("TRUE")],
                    [
                        _sized_fb(
                            "collectAxisAlarm",
                            alm_fb,
                            inputs=[
                                ("servoFaultCode", f"axisData[{i}].servoFaultCode"),
                                ("axisFault", f"axisCtrl[{i}].axisFault"),
                                ("instructionFault", f"axisCtrl[{i}].instructionFault"),
                                ("jogError", f"axisData[{i}].jogError"),
                                ("axisFaultCode", f"axisData[{i}].axisFaultCode"),
                                ("monitorSlave", slave_config_var),
                                ("slaveOperational", "-"),
                            ],
                            outputs=[
                                ("driveFaultCode", f"axisDriveAlarmCodes[{i}]"),
                                ("driveAlarm", f"axisDriveAlarms[{i}]"),
                                ("fbAlarm", f"axisFbAlarms[{i}]"),
                                ("axisAlarm", f"axisAlarms[{i}]"),
                                ("controlAlarm", f"axisControlAlarms[{i}]"),
                                ("ethercatAlarm", f"axisEthercatAlarms[{i}]"),
                                ("resetPending", f"axisResetPending[{i}]"),
                            ],
                            width=7,
                            height=14,
                        )
                    ],
                )
            ],
        ),
        {
            "comment": f"停机或报警清除{lbl}全部运动请求",
            "alternatives": stop_alts,
            "result": [
                instruction(f"RST axisCtrl[{i}].standbyRequest"),
                instruction(f"RST axisCtrl[{i}].targetRequest"),
                instruction(f"RST axisCtrl[{i}].homeSearchRequest"),
                instruction(f"RST axisCtrl[{i}].jogForwardRequest"),
                instruction(f"RST axisCtrl[{i}].jogReverseRequest"),
            ],
        },
    ]


def build_standard_cylinder_networks(
    prefix: str,
    *,
    label: str,
    fb_instance: str,
    valve_output: str,
    ext_sensor: str,
    ret_sensor: str,
    settings_var: str,
    hmi_ext_cmd: str,
    hmi_ret_cmd: str,
    auto_ext_req: str,
    auto_ret_req: str,
    alarm_var: str,
    fault_code_var: str,
    default_timeout_ms: int = 3000,
    estop_var: str = "e_Stop",
    hmi_reset_var: str = "hmiResetCmd",
    reset_btn_input: str | None = "inputStatus[0].bits[2]",
    run_flag_var: str = "machineRunRequested",
    home_flag_var: str = "resetHomeReady",
    manual_ext_nc_interlocks: tuple[str, ...] = (),
) -> list[dict]:
    """Generate the complete 4-network template-aligned singleValveCylinder.FB POU (G1/G5/G8/G9)."""
    permit_var = f"{prefix}Permit"
    reset_var = f"{prefix}ResetCmd"
    ext_req_var = f"{prefix}ExtReq"
    ret_req_var = f"{prefix}RetReq"
    ext_done_var = f"{prefix}ExtDone"
    ret_done_var = f"{prefix}RetDone"

    reset_alts = [[contact(hmi_reset_var)]]
    if reset_btn_input:
        reset_alts.append([contact(reset_btn_input)])

    manual_ext_branch = [
        nc_contact(run_flag_var),
        nc_contact(home_flag_var),
        contact(hmi_ext_cmd),
        nc_contact(hmi_ret_cmd),
        *[nc_contact(sig) for sig in manual_ext_nc_interlocks],
    ]
    manual_ret_branch = [
        nc_contact(run_flag_var),
        nc_contact(home_flag_var),
        contact(hmi_ret_cmd),
        nc_contact(hmi_ext_cmd),
    ]

    return [
        {
            "comment": f"{label}超时参数保护与安全许可复位合成",
            "sections": [
                {
                    "rungs": [
                        rung([compare_contact(f"LDD<= {settings_var}.timeoutMs K0")], [instruction(f"DMOV K{int(default_timeout_ms)} {settings_var}.timeoutMs")]),
                        rung([nc_contact(estop_var)], [coil(permit_var)]),
                    ]
                },
                {
                    "alternatives": reset_alts,
                    "result": coil(reset_var),
                },
            ],
        },
        {
            "comment": f"{label}伸出请求合成",
            "alternatives": [[contact(auto_ext_req)], manual_ext_branch],
            "result": coil(ext_req_var),
        },
        {
            "comment": f"{label}退回请求合成",
            "alternatives": [[contact(auto_ret_req)], manual_ret_branch],
            "result": coil(ret_req_var),
        },
        network(
            f"调用{label}单阀气缸标准功能块",
            [
                rung(
                    [contact("TRUE")],
                    [
                        _sized_fb(
                            "singleValveCylinder",
                            fb_instance,
                            inputs=[
                                ("permit", permit_var),
                                ("extendRequest", ext_req_var),
                                ("retractRequest", ret_req_var),
                                ("extendedSensor", ext_sensor),
                                ("retractedSensor", ret_sensor),
                                ("resetFault", reset_var),
                            ],
                            inouts=[("settings", settings_var)],
                            outputs=[
                                ("extendValve", valve_output),
                                ("extendDone", ext_done_var),
                                ("retractDone", ret_done_var),
                                ("fault", alarm_var),
                                ("faultCode", fault_code_var),
                            ],
                            width=5,
                            height=14,
                        )
                    ],
                )
            ],
        ),
    ]


def build_double_valve_cylinder_networks(
    prefix: str,
    *,
    label: str,
    fb_instance: str,
    extend_valve: str,
    retract_valve: str,
    ext_sensor: str,
    ret_sensor: str,
    settings_var: str,
    hmi_ext_cmd: str,
    hmi_ret_cmd: str,
    auto_ext_req: str,
    auto_ret_req: str,
    alarm_var: str,
    fault_code_var: str,
    default_timeout_ms: int = 3000,
    estop_var: str = "e_Stop",
    hmi_reset_var: str = "hmiResetCmd",
    reset_btn_input: str | None = "inputStatus[0].bits[2]",
    run_flag_var: str = "machineRunRequested",
    home_flag_var: str = "resetHomeReady",
    manual_ext_nc_interlocks: tuple[str, ...] = (),
    manual_ret_nc_interlocks: tuple[str, ...] = (),
) -> list[dict]:
    """Generate the complete 4-network template-aligned doubleValveCylinder.FB POU (G1/G5/G8/G9, exact 13-pin order)."""
    permit_var = f"{prefix}Permit"
    reset_var = f"{prefix}ResetCmd"
    ext_req_var = f"{prefix}ExtReq"
    ret_req_var = f"{prefix}RetReq"
    ext_done_var = f"{prefix}ExtDone"
    ret_done_var = f"{prefix}RetDone"

    reset_alts = [[contact(hmi_reset_var)]]
    if reset_btn_input:
        reset_alts.append([contact(reset_btn_input)])

    manual_ext_branch = [
        nc_contact(run_flag_var),
        nc_contact(home_flag_var),
        contact(hmi_ext_cmd),
        nc_contact(hmi_ret_cmd),
        *[nc_contact(sig) for sig in manual_ext_nc_interlocks],
    ]
    manual_ret_branch = [
        nc_contact(run_flag_var),
        nc_contact(home_flag_var),
        contact(hmi_ret_cmd),
        nc_contact(hmi_ext_cmd),
        *[nc_contact(sig) for sig in manual_ret_nc_interlocks],
    ]

    return [
        {
            "comment": f"{label}超时参数保护与安全许可复位合成",
            "sections": [
                {
                    "rungs": [
                        rung([compare_contact(f"LDD<= {settings_var}.timeoutMs K0")], [instruction(f"DMOV K{int(default_timeout_ms)} {settings_var}.timeoutMs")]),
                        rung([nc_contact(estop_var)], [coil(permit_var)]),
                    ]
                },
                {
                    "alternatives": reset_alts,
                    "result": coil(reset_var),
                },
            ],
        },
        {
            "comment": f"{label}伸出请求合成",
            "alternatives": [[contact(auto_ext_req)], manual_ext_branch],
            "result": coil(ext_req_var),
        },
        {
            "comment": f"{label}退回请求合成",
            "alternatives": [[contact(auto_ret_req)], manual_ret_branch],
            "result": coil(ret_req_var),
        },
        network(
            f"调用{label}双阀气缸标准功能块",
            [
                rung(
                    [contact("TRUE")],
                    [
                        _sized_fb(
                            "doubleValveCylinder",
                            fb_instance,
                            inputs=[
                                ("permit", permit_var),
                                ("extendRequest", ext_req_var),
                                ("retractRequest", ret_req_var),
                                ("extendedSensor", ext_sensor),
                                ("retractedSensor", ret_sensor),
                                ("resetFault", reset_var),
                            ],
                            inouts=[("settings", settings_var)],
                            outputs=[
                                ("extendValve", extend_valve),
                                ("retractValve", retract_valve),
                                ("extendDone", ext_done_var),
                                ("retractDone", ret_done_var),
                                ("fault", alarm_var),
                                ("faultCode", fault_code_var),
                            ],
                            width=5,
                            height=14,
                        )
                    ],
                )
            ],
        ),
    ]


def build_io_mapping_networks(
    direction: str,
    instance_name: str,
    *,
    start_offset: int = 0,
    group_index: int = 0,
) -> list[dict]:
    """Generate a 1-network 8-point IO group mapping rung ('input' or 'output')."""
    d = direction.strip().lower()
    if d == "input":
        return [
            network(
                f"映射第{group_index + 1}组八点数字量输入",
                [
                    rung(
                        [contact("TRUE")],
                        [
                            _sized_fb(
                                "mapDigitalInputGroup",
                                instance_name,
                                inputs=[("startOffset", f"K{int(start_offset)}")],
                                inouts=[("groupBits", f"inputBits[{group_index}]"), ("groupStatus", f"inputStatus[{group_index}]")],
                                width=5,
                                height=8,
                            )
                        ],
                    )
                ],
            )
        ]
    if d == "output":
        return [
            network(
                f"映射第{group_index + 1}组八点数字量输出",
                [
                    rung(
                        [contact("TRUE")],
                        [
                            _sized_fb(
                                "mapDigitalOutputGroup",
                                instance_name,
                                inputs=[("startOffset", f"K{int(start_offset)}")],
                                inouts=[("groupBits", f"outputCommands[{group_index}]"), ("groupStatus", f"outputStatus[{group_index}]")],
                                width=5,
                                height=8,
                            )
                        ],
                    )
                ],
            )
        ]
    raise ValueError(f"direction must be 'input' or 'output', got {direction!r}")


def build_production_stats_network(
    *,
    fb_instance: str = "prodStatsFb",
    product_ok: str = "statOkTrigger",
    product_ng: str = "hmiProdNgCmd",
    reset_counts: str = "hmiProdResetCmd",
    today_count: str = "prodTodayCount",
    today_ok: str = "prodTodayOk",
    today_ng: str = "prodTodayNg",
    today_ok_percent: str = "prodTodayOkRate",
    today_ng_percent: str = "prodTodayNgRate",
    week_count: str = "prodWeekCount",
    month_count: str = "prodMonthCount",
    clock_valid: str = "prodClockValid",
) -> dict:
    """Generate the standard template productionStatistics.FB call network (exact 3 IN + 8 OUT interface)."""
    return network(
        "调用标准日周月产量与良率统计功能块",
        [
            rung(
                [contact("TRUE")],
                [
                    _sized_fb(
                        "productionStatistics",
                        fb_instance,
                        inputs=[
                            ("productOk", product_ok),
                            ("productNg", product_ng),
                            ("resetCounts", reset_counts),
                        ],
                        outputs=[
                            ("todayCount", today_count),
                            ("todayOk", today_ok),
                            ("todayNg", today_ng),
                            ("todayOkPercent", today_ok_percent),
                            ("todayNgPercent", today_ng_percent),
                            ("weekCount", week_count),
                            ("monthCount", month_count),
                            ("clockValid", clock_valid),
                        ],
                        width=5,
                        height=18,
                    )
                ],
            )
        ],
    )


def get_standard_fe_paths() -> dict[str, Path]:
    """Return bundled AutoShop native `.fe` FB/FC archive paths for zero-restart import_fb_live/import_fc_live."""
    fe_dir = get_standard_template_dir() / "fe-libs"
    return {
        "fb": fe_dir / "常用FB块-v1.0.fe",
        "fc": fe_dir / "三色灯-v1.0.fe",
    }


def build_signal_tower_network(
    *,
    start_cmd: str = "machineRunRequested",
    stop_cmd: str = "machineStopRequested",
    pause_cmd: str = "machinePauseRequested",
    alarming: str = "machineAlarm",
    mute: str = "hmiBuzzerMute",
    flash_period_ms: str = "hmiFlashPeriodMs",
    green_out: str = "outputCommands[0].ab[4]",
    yellow_out: str = "outputCommands[0].ab[5]",
    red_out: str = "outputCommands[0].ab[6]",
    buzzer_out: str = "outputCommands[0].ab[7]",
) -> dict:
    """Generate the unique project-wide standard signalTower.FC network."""
    return network(
        "调用标准三色灯与蜂鸣器函数",
        [
            rung(
                [contact("TRUE")],
                [
                    _sized_fc(
                        "signalTower",
                        inputs=[
                            ("startCmd", start_cmd),
                            ("stopCmd", stop_cmd),
                            ("pauseCmd", pause_cmd),
                            ("alarming", alarming),
                            ("mute", mute),
                            ("flashPeriodMs", flash_period_ms),
                        ],
                        outputs=[
                            ("green", green_out),
                            ("yellow", yellow_out),
                            ("red", red_out),
                            ("buzzer", buzzer_out),
                        ],
                        width=5,
                        height=12,
                    )
                ],
            )
        ],
    )
