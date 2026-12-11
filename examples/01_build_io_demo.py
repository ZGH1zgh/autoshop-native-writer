#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Example 01: Generate Easy521 onboard IO (8DI/8DO) and GL20 expansion IO (16DI/8DO) demos."""

import argparse
from pathlib import Path
import subprocess
import sys
import tempfile

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from autoshop_writer import get_reference_dir, unpack_hcpp, verify_hcpp


def run_cmd(cmd: list[str]) -> None:
    print(">", " ".join(cmd))
    res = subprocess.run(cmd, check=False)
    if res.returncode != 0:
        raise SystemExit(res.returncode)


def main() -> int:
    ap = argparse.ArgumentParser(description="生成 Easy521 本体与 GL20 扩展 IO 样例工程")
    ap.add_argument("--output", type=Path, default=None, help="输出父目录（默认使用系统临时目录）")
    args = ap.parse_args()

    out_root = args.output.resolve() if args.output else Path(tempfile.mkdtemp(prefix="autoshop-io-demo-"))
    out_root.mkdir(parents=True, exist_ok=True)

    pkg = REPO_ROOT / "autoshop_writer"
    ref = get_reference_dir()
    builder = REPO_ROOT / "tools" / "buildEasy521Io.py"

    basic = out_root / "ioBench"
    expanded = out_root / "ioBenchExpansion"
    common = [
        sys.executable, "-I", "-B", "-X", "utf8", str(builder),
        "--base", str(ref / "blank-easy521"),
        "--ladder-tools", str(pkg),
        "--container-tools", str(pkg),
        "--archive-template", str(ref / "blank-easy521-seed.hcpp"),
        "--io-reference", str(ref / "io-records"),
    ]

    run_cmd([*common, "--project-name", "ioBench", "--output", str(basic)])
    run_cmd([
        *common,
        "--local-input-reference", str(ref / "gl20-input-format.data"),
        "--project-name", "ioBenchExpansion",
        "--output", str(expanded),
    ])

    for proj_dir in (basic, expanded):
        run_cmd([
            sys.executable, "-I", "-B", "-X", "utf8", str(builder),
            "--ladder-tools", str(pkg),
            "--container-tools", str(pkg),
            "--check-comments", str(proj_dir),
        ])
        hcpp = next(proj_dir.glob("*.hcpp"))
        rep = verify_hcpp(hcpp, project_dir=proj_dir)
        assert rep["roundtrip_ok"] and not rep["out_of_sync"], rep
        print(f"Verified {hcpp.name}: {rep['members']} members, roundtrip_ok=True")

    restored = out_root / "ioBench-extract"
    unpack_hcpp(basic / "ioBench.hcpp", restored)
    print(f"Done! Output root: {out_root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
