#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Isolated regression test suite for autoshop-native-writer (stdlib only)."""

from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zlib

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "examples"))

from autoshop_writer import (
    AutoShopProjectBuilder,
    AutoShopProjectPatcher,
    AuditParseError,
    DataType,
    VarCategory,
    audit_net_widths,
    audit_project_data,
    build_struct_initial,
    coil,
    compare_contact,
    contact,
    decode_gvt_clipboard,
    decode_ld_clipboard,
    encode_gvt_clipboard,
    encode_ld_clipboard,
    falling_contact,
    fb_call,
    fb_var,
    fc_call,
    fc_var,
    get_reference_dir,
    get_standard_template_dir,
    hcpptool,
    inspect_template,
    instruction,
    native_helpers as nh,
    nc_contact,
    network,
    patch_ethercat_axis_name,
    primitive_array_var,
    render_template_markdown,
    resolve_template_paths,
    rising_contact,
    rollback_last_patch,
    rung,
    scalar_var,
    sha256_bytes,
    struct_var,
    sync_hcpp,
    timer_node,
    validate_gvt_comment,
    verify_hcpp,
)
import importlib.util


def load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def test_templates_integrity() -> None:
    ref = get_reference_dir()
    std = get_standard_template_dir()
    assert (ref / "blank-easy521" / "MAIN.LD").is_file()
    assert (ref / "blank-easy521-seed.hcpp").is_file()
    assert (ref / "io-records" / "DI_X.stru").is_file()
    assert (ref / "fb-format" / "mapDigitalInputGroup.FB").is_file()
    assert (ref / "gl20-input-format.data").is_file()

    # Verify easy521-standard-plc archive matches all disk files byte-for-byte
    hcpp = std / "PLC.hcpp"
    c = hcpptool.Container.load(str(hcpp))
    assert len(c.members) == 82, f"Expected 82 members in PLC.hcpp, got {len(c.members)}"
    for m in c.members:
        p = std / m.name
        assert p.is_file(), f"Missing template file on disk: {m.name}"
        assert p.read_bytes() == m.data, f"Template file mismatch with PLC.hcpp: {m.name}"

    # Verify standard template decodes cleanly through auditor
    rep = audit_project_data(std)
    assert rep["summary"]["fb_fc_files"] == 8
    assert rep["summary"]["stru_files"] == 6
    print("[PASS] test_templates_integrity")


def test_io_generator_and_roundtrip(tmp_root: Path) -> None:
    pkg = REPO_ROOT / "autoshop_writer"
    ref = get_reference_dir()
    builder = REPO_ROOT / "tools" / "buildEasy521Io.py"

    basic = tmp_root / "ioBench"
    expanded = tmp_root / "ioBenchExpansion"
    base_cmd = [
        sys.executable, "-I", "-B", "-X", "utf8", str(builder),
        "--base", str(ref / "blank-easy521"),
        "--ladder-tools", str(pkg),
        "--container-tools", str(pkg),
        "--archive-template", str(ref / "blank-easy521-seed.hcpp"),
        "--io-reference", str(ref / "io-records"),
    ]
    r1 = subprocess.run([*base_cmd, "--project-name", "ioBench", "--output", str(basic)], capture_output=True, text=True)
    assert r1.returncode == 0, r1.stderr + r1.stdout
    r2 = subprocess.run(
        [*base_cmd, "--local-input-reference", str(ref / "gl20-input-format.data"), "--project-name", "ioBenchExpansion", "--output", str(expanded)],
        capture_output=True, text=True,
    )
    assert r2.returncode == 0, r2.stderr + r2.stdout

    for d in (basic, expanded):
        rc = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", str(builder), "--ladder-tools", str(pkg), "--container-tools", str(pkg), "--check-comments", str(d)],
            capture_output=True, text=True,
        )
        assert rc.returncode == 0 and "empty comments: 0" in rc.stdout, rc.stdout + rc.stderr
        rep = verify_hcpp(next(d.glob("*.hcpp")), project_dir=d)
        assert rep["roundtrip_ok"] and not rep["out_of_sync"], rep
    print("[PASS] test_io_generator_and_roundtrip")


def test_high_level_builder_and_audit(tmp_root: Path) -> None:
    demo = load_module(REPO_ROOT / "examples" / "02_build_custom_fb_fc_project.py", "demo02")
    dst = tmp_root / "Easy521_NativeDemo"
    summary = demo.build_demo_project(dst, "Easy521_NativeDemo")
    assert summary["audit_status"] == "PASS"
    assert summary["fbs"] == 3
    assert summary["fcs"] == 1
    assert summary["structures"] == 3
    assert summary["gvts"] == 4
    assert summary["fbi_instances"] == 3
    assert summary["hcpp"]["roundtrip_ok"] is True

    # Readback detailed verification (including exact .FB dims/address & .FC primitive type encoding)
    root = ET.fromstring(nh.decode_metadata((dst / "Easy521_NativeDemo.hcp").read_bytes()))
    assert root.findtext("GCMModal") == "H6UA8"
    from autoshop_writer import native_ld as ld
    _, _, fb_vs, _ = ld.fb_vars((dst / "simpleStartStop.FB").read_bytes())
    assert all(v["dims"] == 1 and v["address"] == 0xFFFFFFFF and v["retain"] == 0 for v in fb_vs), fb_vs
    fc_raw = (dst / "clampPercent.FC").read_bytes()
    fr = ld.Reader(fc_raw, 217)
    fr.s(); fr.take(4)
    for _ in range(fr.i()):
        ft, fcode, _fnm, _fcmt, _fcat, fa, fb_ = fr.s(), fr.i(), fr.s(), fr.s(), fr.i(), fr.i(), fr.i()
        assert ft == "" and fcode == int(DataType.REAL) and fa == 0xFFFFFFFF and fb_ == 0
    # Verify multi-action rung with multi-row FB block emits vertical branch bridges (kind=8)
    sbr_nodes, _ = ld.read_ld((dst / "SBR_demoLogic.LD").read_bytes())
    by_id = {n["id"]: n for n in sbr_nodes}
    fb_node = next(n for n in sbr_nodes if "CALL_FB simpleStartStop" in n["text"])
    fb_y, fb_x = fb_node["id"] // 100, fb_node["id"] % 100
    for bridge_y in (fb_y + 2, fb_y + 4, fb_y + 6):
        bridge_id = bridge_y * 100 + fb_x
        assert bridge_id in by_id, f"Missing WIRE_V bridge node at y={bridge_y}, x={fb_x}"
        assert int.from_bytes(bytes.fromhex(by_id[bridge_id]["head"])[4:8], "little") == 8
    reg_names = {f.findtext("FileName") for f in root.findall("file")}
    for expected in (
        "MAIN.LD", "SBR_inputMapping.LD", "SBR_demoLogic.LD", "SBR_outputMapping.LD",
        "mapDigitalInputGroup.FB", "mapDigitalOutputGroup.FB", "simpleStartStop.FB", "clampPercent.FC",
        "inputGroupStatus.stru", "outputGroupStatus.stru", "demoControlData.stru",
        "inputs.gvt", "outputs.gvt", "HmiControl.gvt", "LogicFlags.gvt",
    ):
        assert expected in reg_names, f"Missing in .hcp: {expected}"

    # CLI audit & sync_hcpp smoke tests
    cli_audit = subprocess.run(
        [sys.executable, "-X", "utf8", str(REPO_ROOT / "tools" / "audit_project.py"), str(dst), "--strict-hcpp"],
        capture_output=True, text=True,
    )
    assert cli_audit.returncode == 0, cli_audit.stdout + cli_audit.stderr

    cli_sync = subprocess.run(
        [sys.executable, "-X", "utf8", str(REPO_ROOT / "tools" / "sync_hcpp.py"), str(dst)],
        capture_output=True, text=True,
    )
    assert cli_sync.returncode == 0, cli_sync.stdout + cli_sync.stderr
    print("[PASS] test_high_level_builder_and_audit")


def test_negative_guards_and_auditor_rules(tmp_root: Path) -> None:
    # 1. Comment delimiter rejection
    for bad in ("启动(X0)", "数组[0]", "a,b", "x:=1"):
        try:
            validate_gvt_comment(bad)
            raise AssertionError(f"Should reject {bad!r}")
        except ValueError:
            pass

    # 2. Width overflow rejection
    wide_net = network("超宽测试", [rung([contact(f"flag{i}") for i in range(20)], [coil("out0")])])
    try:
        audit_net_widths("WIDE", [wide_net], max_cond_w=18)
        raise AssertionError("Should reject width > 18")
    except ValueError:
        pass

    # 3. Auditor catches I04, I07, I08, I10, I00; allows justified [allow:I10 原因]
    bad_dir = tmp_root / "BadProject"
    b = AutoShopProjectBuilder(bad_dir, "BadProject")
    b.add_gvt("BadVars", [scalar_var(DataType.BOOL, "badVar", "OFF", "非法(注释)", check_comment=False)])
    b.set_main([network("主程序调用", [rung([contact("TRUE")], [instruction("CALL SBR_biz")])])])
    b.add_subroutine(
        "SBR_biz",
        [
            network("", [rung([contact("X0")], [instruction("OUT M0")])]),
            network("双线圈测试 [allow:I10]", [rung([contact("TRUE")], [instruction("OUT M0")])]),
        ],
    )
    b.build(sync_archive=True, verify=False)
    rep = audit_project_data(bad_dir)
    rules_hit = {it["rule"] for it in rep["issues"]}
    for expected_rule in ("I00", "I04", "I07", "I08", "I10"):
        assert expected_rule in rules_hit, f"Expected {expected_rule} in {rules_hit}"

    # 4. Missing directory raises AuditParseError (CLI exit code 2)
    try:
        audit_project_data(tmp_root / "NonExistentDir")
        raise AssertionError("Should raise AuditParseError")
    except AuditParseError:
        pass

    # 5. EtherCat.dat CRC32 patching check
    ecat_src = get_standard_template_dir() / "EtherCat.dat"
    ecat_dst = tmp_root / "EtherCat_test.dat"
    raw_src = ecat_src.read_bytes()
    if b"Axis_0" in raw_src and raw_src.count(b"Axis_0") == 1:
        patch_ethercat_axis_name(ecat_src, ecat_dst, "Axis_0", "Axis_Z")
        patched = ecat_dst.read_bytes()
        assert b"Axis_Z" in patched and b"Axis_0" not in patched
        expected_crc = zlib.crc32(patched[:-4]) & 0xFFFFFFFF
        assert int.from_bytes(patched[-4:], "little") == expected_crc
    print("[PASS] test_negative_guards_and_auditor_rules")


def test_template_inspector_and_byot(tmp_root: Path) -> None:
    std = get_standard_template_dir()
    info_dir = inspect_template(std)
    info_hcpp = inspect_template(std / "PLC.hcpp")

    assert info_dir["metadata"]["controller_model"] == "H6UA8"
    assert info_hcpp["hcpp"]["present"] is True and info_hcpp["hcpp"]["members"] >= 80
    assert len(info_dir["blocks"]) == 8
    assert len(info_dir["structures"]) == 6
    assert [b["file"] for b in info_dir["blocks"]] == [b["file"] for b in info_hcpp["blocks"]]
    assert [s["file"] for s in info_dir["structures"]] == [s["file"] for s in info_hcpp["structures"]]

    md = render_template_markdown(info_dir)
    assert "axisControl" in md and "signalTower" in md and "VAR_INPUT" in md

    # CLI inspect_template.py test
    cli_insp = subprocess.run(
        [sys.executable, "-X", "utf8", str(REPO_ROOT / "tools" / "inspect_template.py"), str(std / "PLC.hcpp"), "--json"],
        capture_output=True, text=True,
    )
    assert cli_insp.returncode == 0, cli_insp.stderr
    parsed = json.loads(cli_insp.stdout)
    assert len(parsed["blocks"]) == 8

    # Simulate external user supplying their own .hcpp template via autoshop.template.json
    user_tpl_dir = tmp_root / "user_own_template"
    user_tpl_dir.mkdir()
    user_hcpp = user_tpl_dir / "MyCompanyTemplate.hcpp"
    shutil.copy2(std / "PLC.hcpp", user_hcpp)

    cfg_file = tmp_root / "autoshop.template.json"
    cfg_file.write_text(
        json.dumps(
            {
                "standard_template_dir": str(user_hcpp),
                "base_dir": str(user_hcpp),
                "seed_hcpp": str(user_hcpp),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # Verify precedence: env overrides config
    old_env = os.environ.get("AUTOSHOP_TEMPLATE_DIR")
    try:
        os.environ["AUTOSHOP_TEMPLATE_DIR"] = str(std)
        res_env = resolve_template_paths(config_path=cfg_file)
        assert res_env["standard_template_dir"] == std.resolve()
        del os.environ["AUTOSHOP_TEMPLATE_DIR"]
        res_cfg = resolve_template_paths(config_path=cfg_file)
        assert res_cfg["standard_template_dir"] == user_hcpp.resolve()
        assert res_cfg["base_dir"] == user_hcpp.resolve()
    finally:
        if old_env is not None:
            os.environ["AUTOSHOP_TEMPLATE_DIR"] = old_env
        else:
            os.environ.pop("AUTOSHOP_TEMPLATE_DIR", None)

    # Build a clean new project directly from user's populated .hcpp template
    byot_out = tmp_root / "ByotNewMachine"
    b = AutoShopProjectBuilder(byot_out, "ByotNewMachine", description="用户自有模板派生验证", config_path=cfg_file)
    b.copy_standard_fb("singleValveCylinder")
    b.copy_standard_struct("cylinderSettings")
    b.add_fb(
        "userHelperFb",
        [
            fb_var("BOOL", DataType.BOOL, "inSig", "输入信号", VarCategory.INPUT),
            fb_var("BOOL", DataType.BOOL, "outSig", "输出信号", VarCategory.OUTPUT),
        ],
        [network("直通示例", [rung([contact("inSig")], [coil("outSig")])])],
    )
    b.add_gvt(
        "UserVars",
        [
            scalar_var(DataType.BOOL, "cmdRun", "OFF", "运行命令"),
            scalar_var(DataType.BOOL, "stateRun", "OFF", "运行状态"),
            struct_var("cylCfg", "cylinderSettings", "(BYPASSSENSORS:=OFF\x07屏蔽感应器, TIMEOUTMS:=2000\x07超时毫秒)", "气缸参数设置", address=0x02100100),
        ],
        folder="用户变量",
    )
    b.add_fbi("helperInst1", "userHelperFb", "用户辅助块实例")
    b.set_main([network("调用用户子程序", [rung([contact("TRUE")], [instruction("CALL SBR_userLogic")])])])
    b.add_subroutine(
        "SBR_userLogic",
        [
            network(
                "调用自定义功能块",
                [rung([contact("TRUE")], [fb_call("userHelperFb", "helperInst1", inputs=[("inSig", "cmdRun")], outputs=[("outSig", "stateRun")])])],
            )
        ],
        folder="01_用户逻辑",
    )
    summary = b.build(sync_archive=True, verify=True)
    assert summary["hcpp"]["roundtrip_ok"] is True
    # Ensure old template user files were stripped cleanly (only new ones remain)
    assert not (byot_out / "SBR_011_Ecat_0.LD").exists()
    assert not (byot_out / "Alarm.gvt").exists()
    assert (byot_out / "singleValveCylinder.FB").is_file()
    assert (byot_out / "userHelperFb.FB").is_file()

    audit_rep = audit_project_data(byot_out, strict_hcpp=True)
    assert audit_rep["status"] == "PASS", audit_rep["issues"]
    print("[PASS] test_template_inspector_and_byot")


def test_nested_calls_branches_and_duplicates(tmp_root: Path) -> None:
    from autoshop_writer import native_ld as ld

    edge_dir = tmp_root / "EdgeStressDemo"
    b = AutoShopProjectBuilder(edge_dir, "EdgeStressDemo", description="嵌套调用与并联分支边界测试")
    b.add_struct("edgeCfg", [("", DataType.BOOL, "enable", "使能"), ("", DataType.INT, "rawCode", "原值"), ("", DataType.REAL, "scaledVal", "结果")])
    b.add_fc(
        "scaleIntToReal",
        [
            fc_var("", DataType.INT, "inCode", "输入整数", VarCategory.INPUT),
            fc_var("", DataType.REAL, "outVal", "输出浮点", VarCategory.OUTPUT),
            fc_var("", DataType.REAL, "tmpReal", "局部浮点", VarCategory.LOCAL),
        ],
        [network("整数转浮点并缩放", [rung([contact("TRUE")], [instruction("FLT inCode tmpReal"), instruction("DEMUL tmpReal E0.1 outVal")])])],
    )
    b.add_fb(
        "nestedCtrl",
        [
            fb_var("BOOL", DataType.BOOL, "trigIn", "触发输入", VarCategory.INPUT, initial="OFF"),
            fb_var("BOOL", DataType.BOOL, "doneOut", "延时输出", VarCategory.OUTPUT, initial="OFF"),
            fb_var("edgeCfg", DataType.STRUCT, "cfg", "结构体引用", VarCategory.IN_OUT),
            fb_var("BOOL", DataType.BOOL, "localFlag", "局部标志", VarCategory.LOCAL, initial="OFF"),
        ],
        [
            network(
                "功能块内部嵌套调用函数与定时器",
                [
                    rung(
                        [contact("trigIn"), contact("cfg.enable")],
                        [
                            fc_call("scaleIntToReal", inputs=[("inCode", "cfg.rawCode")], outputs=[("outVal", "cfg.scaledVal")]),
                            coil("localFlag"),
                        ],
                    ),
                    rung([contact("localFlag")], [timer_node("TONR", "K200", "doneOut")]),
                ],
            )
        ],
    )
    b.add_gvt(
        "EdgeVars",
        [
            struct_var("myCfg", "edgeCfg", build_struct_initial([("enable", "ON", "使能"), ("rawCode", "10", "原值"), ("scaledVal", "0.0", "结果")]), "保持结构体", retain=True, address=0x02100000),
            scalar_var(DataType.BOOL, "sigA", "OFF", "信号A"),
            scalar_var(DataType.BOOL, "sigB", "OFF", "信号B"),
            scalar_var(DataType.BOOL, "sigFall", "OFF", "下降沿信号"),
            scalar_var(DataType.BOOL, "fbDone", "OFF", "完成信号"),
            scalar_var(DataType.BOOL, "offDelayQ", "OFF", "断电延时输出"),
            scalar_var(DataType.BOOL, "orMirror", "OFF", "并联镜像输出"),
            scalar_var(DataType.BOOL, "prefixLatch", "OFF", "前缀线圈"),
            primitive_array_var("intArr", DataType.INT, 2, "[0\x07零, 1\x07一]", "整型数组", address=0x02100100),
        ],
    )
    b.add_fbi("fbNested", "nestedCtrl", "嵌套功能块实例")
    b.set_main([network("调用边界测试", [rung([contact("TRUE")], [instruction("CALL SBR_edge")])])])
    b.add_subroutine(
        "SBR_edge",
        [
            {
                "comment": "并联分支驱动断电延时和线圈",
                "alternatives": [
                    [contact("sigA"), compare_contact("LD> myCfg.rawCode K0")],
                    [falling_contact("sigFall")],
                    [contact("sigB")],
                ],
                "result": [timer_node("TOFR", "K300", "offDelayQ"), coil("orMirror")],
            },
            network(
                "公共前缀调用多行功能块和普通线圈",
                [
                    rung([contact("sigA")], [fb_call("nestedCtrl", "fbNested", inputs=[("trigIn", "orMirror")], inouts=[("cfg", "myCfg")], outputs=[("doneOut", "fbDone")])]),
                    rung([rising_contact("sigB")], [coil("prefixLatch")]),
                ],
                prefix=[contact("myCfg.enable")],
            ),
        ],
    )

    # Duplicate-name guard check
    for dup_call in (
        lambda: b.add_fb("nestedCtrl", [], []),
        lambda: b.add_gvt("EdgeVars", []),
        lambda: b.add_subroutine("SBR_edge", []),
        lambda: b.add_subroutine("MAIN", []),
    ):
        try:
            dup_call()
            raise AssertionError("Duplicate name should raise ValueError")
        except ValueError:
            pass

    summary = b.build(overwrite=True, sync_archive=True, verify=True)
    assert summary["hcpp"]["roundtrip_ok"] is True
    assert audit_project_data(edge_dir, strict_hcpp=True)["status"] == "PASS"

    # Verify nested CALL_FC inside nestedCtrl.FB decoded cleanly and TOFR inside alternatives kept extra & WIRE_V bridges
    fb_raw = (edge_dir / "nestedCtrl.FB").read_bytes()
    fb_nodes, _ = ld.read_ld(fb_raw, fb_raw.find(b"AutoShop", 8) + 205)
    assert any("CALL_FC scaleIntToReal" in n["text"] for n in fb_nodes)
    assert any("TONR K200" in n["text"] for n in fb_nodes)

    sbr_nodes, _ = ld.read_ld((edge_dir / "SBR_edge.LD").read_bytes())
    by_id = {n["id"]: n for n in sbr_nodes}
    tofr = next(n for n in sbr_nodes if "TOFR K300" in n["text"])
    assert tofr["extra"] is not None
    ty, tx = tofr["id"] // 100, tofr["id"] % 100
    for by in (ty + 2, ty + 4):
        assert (by * 100 + tx) in by_id and int.from_bytes(bytes.fromhex(by_id[by * 100 + tx]["head"])[4:8], "little") == 8
    print("[PASS] test_nested_calls_branches_and_duplicates")


def test_clipboard_codecs_and_inplace_patcher(tmp_root: Path) -> None:
    # 1. LD Clip Format V3 roundtrip (multi-network: FB call + FC call + TONR + alternatives)
    nets = [
        network(
            "剪贴板复杂网络1",
            [
                rung(
                    [contact("TRUE")],
                    [
                        fb_call(
                            "simpleStartStop",
                            "startStopFb",
                            inputs=[("startIn", "startMerged"), ("stopIn", "stopMerged"), ("faultIn", "estopFault")],
                            outputs=[("runOut", "demoCtrl.running")],
                        )
                    ],
                ),
                rung(
                    [contact("TRUE")],
                    [
                        fc_call("clampPercent", inputs=[("rawPercent", "demoCtrl.speedPercent")], outputs=[("safePercent", "appliedSpeed")]),
                    ],
                ),
                rung([contact("enableDrive")], [timer_node("TONR", "K300", "diagFlags[1]")]),
            ],
        ),
        {
            "comment": "剪贴板并联分支2",
            "alternatives": [[contact("enableDrive")], [nc_contact("estopFault")]],
            "result": [coil("diagFlags[0]")],
        },
    ]
    ld_blob = encode_ld_clipboard(nets)
    decoded_ld = decode_ld_clipboard(ld_blob)
    assert decoded_ld["node_count"] >= 9
    texts = [n["text"] for n in decoded_ld["nodes"]]
    assert any("CALL_FB simpleStartStop" in t for t in texts)
    assert any("CALL_FC clampPercent" in t for t in texts)
    tonr_clip = next(n for n in decoded_ld["nodes"] if "TONR K300" in n["text"])
    assert tonr_clip["width"] == 4, f"Expected timer width=4 to avoid stray WIRE_H, got {tonr_clip['width']}"
    axis_fb_clip = decode_ld_clipboard(
        encode_ld_clipboard(
            [network("轴块宽度校验", [rung([contact("TRUE")], [fb_call("axisControl", "EcatAxis[0]", inputs=[("axisRef", "Axis_0")], inouts=[("axis", "axisData[0]")])])])]
        )
    )
    axis_fb_node = next(n for n in axis_fb_clip["nodes"] if n["kind"] == 15)
    assert axis_fb_node["width"] == 4, f"Expected axisControl (outs=0) width=4 to avoid stray WIRE_H, got {axis_fb_node['width']}"
    cmp_clip = decode_ld_clipboard(
        encode_ld_clipboard(
            [
                network(
                    "长操作数比较指令防重叠校验",
                    [rung([compare_contact("FLDD<= axisParam[0].accelerationPercent E0.0")], [instruction("DEMOV E5.0 axisParam[0].accelerationPercent")])],
                )
            ]
        )
    )
    cmp_node = next(n for n in cmp_clip["nodes"] if n["kind"] == 10)
    mov_node = next(n for n in cmp_clip["nodes"] if n["kind"] == 5)
    assert cmp_node["width"] == 4 and mov_node["x"] == 4 and mov_node["width"] == 4, (cmp_node, mov_node)

    # 2. H530 UDV Clip Format roundtrip & forbidden delimiter rejection
    udv_blob, tsv = encode_gvt_clipboard(
        [
            {"name": "aiHotReal", "type": "REAL", "initial": "12.5", "retain": True, "comment": "热贴浮点"},
            ("aiHotFlag", "BOOL", "OFF", False, "热贴标志"),
        ]
    )
    decoded_rows = decode_gvt_clipboard(udv_blob)
    assert len(decoded_rows) == 2
    assert decoded_rows[0][0] == "aiHotReal" and decoded_rows[0][1] == "REAL" and decoded_rows[0][4] == "保持"
    assert decoded_rows[1][0] == "aiHotFlag" and decoded_rows[1][4] == "不保持"
    assert "aiHotReal\tREAL" in tsv
    try:
        encode_gvt_clipboard([("badVar", "BOOL", "OFF", "非法(注释)")])
        raise AssertionError("Should reject forbidden GVT comment delimiter")
    except ValueError:
        pass

    # 2b. Native GBK CSV variable-table export + single-element clip decomposition
    from autoshop_writer import export_gvt_csv
    from autoshop_writer.clipboard_live import _decompose_network_nodes, _encode_single_node_clip

    csv_out = tmp_root / "LogicFlags_export.csv"
    export_gvt_csv(
        [
            {"name": "aiHotReal", "type": "REAL", "initial": "12.5", "retain": True, "comment": "热导浮点"},
            ("aiHotFlag", "BOOL", "OFF", False, "热导标志"),
        ],
        csv_out,
    )
    csv_text = csv_out.read_bytes().decode("gbk")
    assert csv_text.startswith("序号,变量名,数据类型,隐藏初始值,初始值,掉电保持,网络公开,注释,软元件地址,")
    assert "1,aiHotReal,REAL,,12.5,保持,私有,热导浮点,," in csv_text
    assert "2,aiHotFlag,BOOL,,OFF,不保持,私有,热导标志,," in csv_text

    hdr_n, elems_n, max_y_n, has_br_n = _decompose_network_nodes(nets[0])
    assert len(elems_n) >= 4 and max_y_n >= 4 and not has_br_n
    single_clip = _encode_single_node_clip(elems_n[0]["node"])
    assert decode_ld_clipboard(single_clip)["node_count"] == 1
    hdr_clip = _encode_single_node_clip(hdr_n, force_max_y=max_y_n)
    assert decode_ld_clipboard(hdr_clip)["bbox"]["max_y"] == max_y_n

    # 2c. Native Easy521 PLCopen MC_* blocks (zero custom FB required) clipboard roundtrip
    from autoshop_writer import MC_BLOCK_SPECS, mc_block

    mc_nets = [
        network("原生使能", [rung([contact("axis0Enable")], [mc_block("MC_Power", Axis="Axis_0", Status="axis0Powered", Error="axis0Err")])]),
        network("原生回零", [rung([contact("axis0HomeReq")], [mc_block("MC_Home", Axis="Axis_0", Position="E0.0", Done="axis0HomeDone")])]),
        network(
            "原生绝对定位",
            [
                rung(
                    [contact("axis0MoveReq")],
                    [
                        mc_block(
                            "MC_MoveAbsolute",
                            Axis="Axis_0",
                            Position="axis0Pos",
                            Velocity="axis0Vel",
                            Acceleration="E500.0",
                            Deceleration="E500.0",
                            CurveType="K1",
                            Direction="K0",
                            Done="axis0MoveDone",
                            Busy="axis0MoveBusy",
                        )
                    ],
                )
            ],
        ),
        network("原生停止与复位", [rung([contact("axis0StopReq")], [mc_block("MC_Stop", Axis="Axis_0", Deceleration="E800.0", CurveType="K1", Done="axis0StopDone")]), rung([contact("axis0ResetReq")], [mc_block("MC_Reset", Axis="Axis_0", Done="axis0ResetDone")])]),
    ]
    mc_blob = encode_ld_clipboard(mc_nets)
    mc_dec = decode_ld_clipboard(mc_blob)
    mc_nodes = [n for n in mc_dec["nodes"] if n["kind"] == 14]
    assert len(mc_nodes) == 5, mc_nodes
    by_op = {n["extra"]["strings"][0]: n for n in mc_nodes}
    assert by_op["MC_Power"]["width"] == 5 and by_op["MC_Power"]["height"] == 10 and by_op["MC_Power"]["extra"]["en"] == "Enable"
    assert by_op["MC_Home"]["width"] == 5 and by_op["MC_Home"]["height"] == 10 and by_op["MC_Home"]["extra"]["en"] == "Execute"
    assert by_op["MC_MoveAbsolute"]["width"] == 5 and by_op["MC_MoveAbsolute"]["height"] == 14 and by_op["MC_MoveAbsolute"]["extra"]["ins"] == 7
    assert by_op["MC_Stop"]["width"] == 5 and by_op["MC_Stop"]["height"] == 10
    assert by_op["MC_Reset"]["width"] == 5 and by_op["MC_Reset"]["height"] == 10
    # Long operand (>18 chars) or long op name (>18 chars) expands MC_* box width to 6
    assert mc_block("MC_MoveAbsolute", Axis="Axis_0", Position="axis.absolutePosition")["width"] == 6
    assert mc_block("MC_ReadActualPosition", Axis="Axis_0", Position="axis0ActualPos")["width"] == 6
    assert len(MC_BLOCK_SPECS) >= 13
    try:
        mc_block("MC_Power", Axis="Axis_0", BogusPin="X0")
        raise AssertionError("Should reject unknown MC_Power pin")
    except ValueError:
        pass

    # 2d. One-call standard axis/cylinder(single+double)/prodStats/IO/signalTower generators + .fe libs + FBI/struct CSV
    from autoshop_writer import (
        build_double_valve_cylinder_networks,
        build_io_mapping_networks,
        build_production_stats_network,
        build_signal_tower_network,
        build_standard_axis_networks,
        build_standard_cylinder_networks,
        export_fbi_csv,
        get_standard_fe_paths,
    )

    fe_paths = get_standard_fe_paths()
    assert fe_paths["fb"].is_file() and fe_paths["fb"].stat().st_size > 10000
    assert fe_paths["fc"].is_file() and fe_paths["fc"].stat().st_size > 5000

    ax_nets = build_standard_axis_networks(1)
    assert len(ax_nets) == 16
    ax_dec = decode_ld_clipboard(encode_ld_clipboard(ax_nets))
    assert ax_dec["node_count"] > 100
    # Verify N07 (jog prefix) & N14 (shared OR reset fanout) have zero duplicate node IDs
    for idx_chk in (6, 13):
        nd_chk = decode_ld_clipboard(encode_ld_clipboard([ax_nets[idx_chk]]))["nodes"]
        ids_chk = [n["id"] for n in nd_chk]
        assert len(ids_chk) == len(set(ids_chk)), f"Duplicate node IDs in axis net {idx_chk + 1}"

    cyl_nets = build_standard_cylinder_networks(
        "clampCyl",
        label="夹紧气缸",
        fb_instance="clampCylFb",
        valve_output="outputCommands[0].ab[1]",
        ext_sensor="clampCylExtSen",
        ret_sensor="clampCylRetSen",
        settings_var="clampCylSet",
        hmi_ext_cmd="hmiClampCylExtCmd",
        hmi_ret_cmd="hmiClampCylRetCmd",
        auto_ext_req="autoClampExtReq",
        auto_ret_req="autoClampRetReq",
        alarm_var="clampCylAlarm",
        fault_code_var="clampCylFaultCode",
        manual_ext_nc_interlocks=("axisData[1].absoluteBusy", "axisData[1].homeBusy"),
    )
    assert len(cyl_nets) == 4
    assert decode_ld_clipboard(encode_ld_clipboard(cyl_nets))["node_count"] > 30

    dbl_cyl_nets = build_double_valve_cylinder_networks(
        "flipCyl",
        label="翻转双阀气缸",
        fb_instance="flipCylFb",
        extend_valve="flipCylExtValve",
        retract_valve="flipCylRetValve",
        ext_sensor="flipCylExtSen",
        ret_sensor="flipCylRetSen",
        settings_var="flipCylSet",
        hmi_ext_cmd="hmiFlipCylExtCmd",
        hmi_ret_cmd="hmiFlipCylRetCmd",
        auto_ext_req="autoFlipExtReq",
        auto_ret_req="autoFlipRetReq",
        alarm_var="flipCylAlarm",
        fault_code_var="flipCylFaultCode",
        manual_ext_nc_interlocks=("axisData[2].absoluteBusy", "axisData[2].homeBusy"),
        manual_ret_nc_interlocks=("axisData[2].absoluteBusy", "axisData[2].homeBusy"),
    )
    assert len(dbl_cyl_nets) == 4
    dbl_fb_nodes = [n for n in decode_ld_clipboard(encode_ld_clipboard([dbl_cyl_nets[3]]))["nodes"] if n["kind"] == 15]
    assert len(dbl_fb_nodes) == 1 and dbl_fb_nodes[0]["width"] == 5 and dbl_fb_nodes[0]["height"] == 14
    assert "retractValve" in " ".join(dbl_fb_nodes[0]["extra"]["strings"])

    ps_net = build_production_stats_network()
    ps_nodes = [n for n in decode_ld_clipboard(encode_ld_clipboard([ps_net]))["nodes"] if n["kind"] == 15]
    assert len(ps_nodes) == 1 and ps_nodes[0]["width"] == 5 and ps_nodes[0]["height"] == 18
    assert ps_nodes[0]["extra"]["ins"] == 3 and ps_nodes[0]["extra"]["outs"] == 8

    # Verify alternatives + rungs fanout & strict unknown-key rejection in native_ld
    fanout_net = {
        "comment": "并联公因式向右分支校验",
        "alternatives": [[contact("hmiRunCmd")], [contact("inputStatus[0].bits[0]")]],
        "rungs": [
            rung([contact("machineHomeOk")], [instruction("SET machineRunRequested")]),
            rung([nc_contact("machineHomeOk")], [instruction("SET startBeforeHomeAlarm")]),
        ],
    }
    fn_nodes = decode_ld_clipboard(encode_ld_clipboard([fanout_net]))["nodes"]
    assert len([n["id"] for n in fn_nodes]) == len({n["id"] for n in fn_nodes})
    try:
        encode_ld_clipboard([{"comment": "非法键拦截", "alternatives": [[contact("M0")]], "tail_conds": [contact("M1")], "result": coil("M2")}])
        raise AssertionError("Should reject unknown network key 'tail_conds'")
    except ValueError:
        pass

    assert len(build_io_mapping_networks("input", "inputGroup1")) == 1
    assert decode_ld_clipboard(encode_ld_clipboard([build_signal_tower_network()]))["node_count"] == 3

    fbi_csv = export_fbi_csv([("axis1Fb", "axisControl", "轴1控制实例"), ("clampCylFb", "singleValveCylinder", "夹紧缸实例")], tmp_root / "fbi.csv")
    fbi_txt = fbi_csv.read_bytes().decode("gbk")
    assert fbi_txt.startswith("序号,变量名,数据类型,隐藏初始值,初始值,注释,")
    assert "1,axis1Fb,axisControl,,...,轴1控制实例," in fbi_txt

    struct_csv = export_gvt_csv(
        [
            {
                "name": "clampCylSet",
                "type": "cylinderSettings",
                "initial": "...",
                "retain": True,
                "comment": "夹紧气缸参数设置",
                "members": [
                    {"name": "bypassSensors", "type": "BOOL", "initial": "OFF", "comment": "屏蔽到位感应"},
                    {"name": "timeoutMs", "type": "DINT", "initial": "3000", "comment": "到位超时毫秒"},
                ],
            }
        ],
        tmp_root / "struct_gvt.csv",
    )
    st_txt = struct_csv.read_bytes().decode("gbk")
    assert "1,clampCylSet,cylinderSettings,,...,保持,私有,夹紧气缸参数设置,," in st_txt
    assert ",clampCylSet.timeoutMs,DINT,,3000,保持,私有,到位超时毫秒,," in st_txt

    # 3. AutoShopProjectPatcher in-place modification & rollback
    demo = load_module(REPO_ROOT / "examples" / "02_build_custom_fb_fc_project.py", "demo02_patch")
    dst = tmp_root / "PatchTarget"
    demo.build_demo_project(dst, "PatchTarget")

    before_hashes = {
        p.name: sha256_bytes(p.read_bytes())
        for p in dst.iterdir()
        if p.is_file() and p.suffix.lower() != ".hcpp"
    }

    patcher = AutoShopProjectPatcher(dst)
    patcher.upsert_gvt_vars("LogicFlags", [scalar_var(DataType.REAL, "patchGain", "1.5", "原地新增浮点", retain=True)])
    patcher.update_gvt_comment("HmiControl", "appliedSpeed", "原地微调速度注释")
    patcher.upsert_subroutine(
        "SBR_patchDiag",
        [network("原地增量新增诊断", [rung([contact("enableDrive")], [coil("diagFlags[0]")])])],
        folder="02_工艺逻辑",
    )
    rep = patcher.commit(backup=True, sync_archive=True, verify=True, check_not_open=False)
    assert "SBR_patchDiag.LD" in rep["added"]
    assert "LogicFlags.gvt" in rep["modified"] and "HmiControl.gvt" in rep["modified"]
    assert rep["hcpp"]["roundtrip_ok"] is True

    # Confirm untouched files are byte-for-byte identical
    for untouched in ("MAIN.LD", "SBR_inputMapping.LD", "SBR_demoLogic.LD", "inputs.gvt", "outputs.gvt", "simpleStartStop.FB"):
        assert sha256_bytes((dst / untouched).read_bytes()) == before_hashes[untouched], f"Unexpectedly touched {untouched}"

    # Confirm GVT merge preserved existing vars including STRUCT demoCtrl in HmiControl.gvt
    lf_names = [row[0] for row in nh.gv(dst / "LogicFlags.gvt")]
    assert "startMerged" in lf_names and "patchGain" in lf_names
    hmi_rows = {row[0]: row for row in nh.gv(dst / "HmiControl.gvt")}
    assert "demoCtrl" in hmi_rows and hmi_rows["appliedSpeed"][4] == "原地微调速度注释"
    assert audit_project_data(dst, strict_hcpp=True)["status"] == "PASS"

    # Rollback restores exact pre-patch state!
    rb = rollback_last_patch(dst, sync_archive=True)
    assert "SBR_patchDiag.LD" in rb["removed"]
    assert not (dst / "SBR_patchDiag.LD").exists()
    for fn, expected_sha in before_hashes.items():
        assert sha256_bytes((dst / fn).read_bytes()) == expected_sha, f"Rollback mismatch for {fn}"
    assert rb["hcpp"]["roundtrip_ok"] is True
    print("[PASS] test_clipboard_codecs_and_inplace_patcher")


def main() -> int:
    tmp_root = Path(tempfile.mkdtemp(prefix="autoshop-writer-tests-"))
    try:
        test_templates_integrity()
        test_io_generator_and_roundtrip(tmp_root)
        test_high_level_builder_and_audit(tmp_root)
        test_negative_guards_and_auditor_rules(tmp_root)
        test_template_inspector_and_byot(tmp_root)
        test_nested_calls_branches_and_duplicates(tmp_root)
        test_clipboard_codecs_and_inplace_patcher(tmp_root)
        print("\nALL TESTS PASSED!")
        return 0
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
