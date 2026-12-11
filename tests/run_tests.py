#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Isolated regression test suite for autoshop-native-writer (stdlib only)."""

from pathlib import Path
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
    AuditParseError,
    DataType,
    audit_net_widths,
    audit_project_data,
    coil,
    contact,
    get_reference_dir,
    get_standard_template_dir,
    hcpptool,
    instruction,
    native_helpers as nh,
    network,
    patch_ethercat_axis_name,
    rung,
    scalar_var,
    sync_hcpp,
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

    # Readback detailed verification
    root = ET.fromstring(nh.decode_metadata((dst / "Easy521_NativeDemo.hcp").read_bytes()))
    assert root.findtext("GCMModal") == "H6UA8"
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


def main() -> int:
    tmp_root = Path(tempfile.mkdtemp(prefix="autoshop-writer-tests-"))
    try:
        test_templates_integrity()
        test_io_generator_and_roundtrip(tmp_root)
        test_high_level_builder_and_audit(tmp_root)
        test_negative_guards_and_auditor_rules(tmp_root)
        print("\nALL TESTS PASSED!")
        return 0
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
