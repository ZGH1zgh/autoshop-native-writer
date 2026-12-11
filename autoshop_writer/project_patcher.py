# -*- coding: utf-8 -*-
"""In-place surgical incremental patcher for existing AutoShop V4.12 projects.

Solves the 'small change rebuilds a whole new version folder' problem:
  - Modifies ONLY touched files inside an existing project directory.
  - Preserves all untouched .LD/.FB/.FC/.gvt/.stru files, manual edits, and hardware configs byte-for-byte.
  - Creates a lightweight rollback snapshot in .autoshop_backups/<timestamp>/ before writing.
  - Supports one-command rollback_last_patch(project_dir).
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
import shutil
import sys
import xml.etree.ElementTree as ET

from . import native_helpers as nh
from . import native_ld as ld
from .project_writer import (
    DataType,
    audit_net_widths,
    build_native_fb,
    build_native_fc,
    fbi_record,
    get_reference_dir,
    sync_hcpp,
    validate_gvt_comment,
    verify_hcpp,
    write_custom_structure,
    write_io_structure,
)


BACKUP_DIR_NAME = ".autoshop_backups"


def _check_project_not_open_in_autoshop(project_dir: Path) -> None:
    if sys.platform != "win32":
        return
    try:
        from .clipboard_live import find_autoshop_windows

        proj_norm = str(project_dir.resolve()).lower()
        for win in find_autoshop_windows():
            if proj_norm in win["title"].lower():
                raise RuntimeError(
                    f"Target project is currently open in AutoShop ({win['title']!r}). "
                    "Close the project first (or use live_paste_ladder/live_paste_gvt for live editing)."
                )
    except RuntimeError:
        raise
    except Exception:
        pass


def _upsert_folder_entry(folder_text: str, section: str, filename: str, folder: str | None) -> str:
    """Insert a FILE entry into folder.txt under PROG/VAR/FB/FC without disturbing existing order."""
    lines = folder_text.replace("\r\n", "\n").split("\n")
    # Already present anywhere in folder.txt? Keep existing placement untouched.
    if any(ln.strip() == f"FILE\t{filename}" for ln in lines):
        return "\r\n".join(lines)

    # Locate section range [sec_start, sec_end)
    sec_start = None
    for i, ln in enumerate(lines):
        if ln.strip() == section and i + 1 < len(lines) and lines[i + 1].strip() == "ROOT":
            sec_start = i + 2
            break
    if sec_start is None:
        raise ValueError(f"Section {section!r} not found in folder.txt")

    top_sections = {"PROG", "VAR", "FB", "FC"}
    sec_end = len(lines)
    for i in range(sec_start, len(lines)):
        if lines[i].strip() in top_sections:
            sec_end = i
            break
    # Trim trailing blank lines inside section end
    while sec_end > sec_start and lines[sec_end - 1] == "":
        sec_end -= 1

    if not folder:
        lines.insert(sec_end, f"\tFILE\t{filename}")
        return "\r\n".join(lines)

    # Search for existing FOLDER\t<folder> inside [sec_start, sec_end)
    folder_header = f"\tFOLDER\t{folder}"
    for i in range(sec_start, sec_end):
        if lines[i] == folder_header:
            ins = i + 1
            while ins < sec_end and lines[ins].startswith("\t\t"):
                ins += 1
            lines.insert(ins, f"\t\tFILE\t{filename}")
            return "\r\n".join(lines)

    # Folder does not exist yet: append at end of section
    lines.insert(sec_end, f"\t\tFILE\t{filename}")
    lines.insert(sec_end, folder_header)
    return "\r\n".join(lines)


def _insert_struct_folder_entry(folder_text: str, filename: str) -> str:
    lines = folder_text.replace("\r\n", "\n").split("\n")
    if any(ln.strip() == f"FILE\t{filename}" for ln in lines):
        return "\r\n".join(lines)
    for i, ln in enumerate(lines):
        if ln.startswith("\tSTRUROOT\t"):
            ins = i + 1
            while ins < len(lines) and lines[ins].startswith("\t\t"):
                ins += 1
            lines.insert(ins, f"\t\tFILE\t{filename}")
            return "\r\n".join(lines)
    raise ValueError("STRUROOT not found in folder.txt")


class AutoShopProjectPatcher:
    """In-place surgical incremental patcher for an existing AutoShop V4.12 project directory."""

    def __init__(self, project_dir: Path | str, *, system_axis: str = "Axis_0", max_cond_w: int = 18) -> None:
        self.project_dir = Path(project_dir).resolve()
        if not self.project_dir.is_dir():
            raise FileNotFoundError(f"Project directory not found: {self.project_dir}")
        hcps = sorted(self.project_dir.glob("*.hcp"))
        if not hcps:
            raise FileNotFoundError(f"No .hcp file found in {self.project_dir}")
        self.hcp_path = hcps[0]
        self.system_axis = system_axis
        self.max_cond_w = max_cond_w

        self._sbr_ops: list[tuple[str, list[dict], str | None]] = []
        self._main_nets: list[dict] | None = None
        self._gvt_upserts: list[tuple[str, list[bytes], str | None]] = []
        self._gvt_comment_edits: list[tuple[str, str, str]] = []
        self._fb_ops: list[tuple[str, list[dict], list[dict]]] = []
        self._fc_ops: list[tuple[str, list[tuple[str, int, str, str, int]], list[dict]]] = []
        self._io_stru_ops: list[tuple[str, str]] = []
        self._stru_ops: list[tuple[str, list[tuple[str, int | DataType, str, str]]]] = []
        self._fbi_adds: list[tuple[str, str, str, int | None]] = []

    def set_main(self, nets: list[dict]) -> AutoShopProjectPatcher:
        self._main_nets = list(nets)
        return self

    def upsert_subroutine(self, name: str, nets: list[dict], *, folder: str | None = None) -> AutoShopProjectPatcher:
        if name.upper() == "MAIN":
            return self.set_main(nets)
        self._sbr_ops.append((name, list(nets), folder))
        return self

    def upsert_gvt_vars(
        self,
        gvt_name: str,
        records: list[bytes],
        *,
        folder: str | None = None,
    ) -> AutoShopProjectPatcher:
        """Merge variable records into an existing .gvt (preserving all untouched vars byte-for-byte) or create new."""
        self._gvt_upserts.append((gvt_name, list(records), folder))
        return self

    def update_gvt_comment(self, gvt_name: str, var_name: str, new_comment: str) -> AutoShopProjectPatcher:
        """Surgically replace one variable's comment inside an existing .gvt."""
        clean = validate_gvt_comment(new_comment)
        self._gvt_comment_edits.append((gvt_name, var_name, clean))
        return self

    def upsert_fb(self, fb_name: str, var_defs: list[dict], nets: list[dict]) -> AutoShopProjectPatcher:
        self._fb_ops.append((fb_name, var_defs, nets))
        return self

    def upsert_fc(
        self,
        fc_name: str,
        var_defs: list[tuple[str, int, str, str, int]],
        nets: list[dict],
    ) -> AutoShopProjectPatcher:
        self._fc_ops.append((fc_name, var_defs, nets))
        return self

    def upsert_io_struct(self, name: str, comment: str) -> AutoShopProjectPatcher:
        self._io_stru_ops.append((name, comment))
        return self

    def upsert_struct(
        self,
        name: str,
        members: list[tuple[str, int | DataType, str, str]],
    ) -> AutoShopProjectPatcher:
        self._stru_ops.append((name, list(members)))
        return self

    def add_fbi(
        self,
        instance_name: str,
        fb_type: str,
        comment: str,
        *,
        address: int | None = None,
    ) -> AutoShopProjectPatcher:
        self._fbi_adds.append((instance_name, fb_type, comment, address))
        return self

    def _find_sample_header(self, suffix: str, fallback: Path) -> Path:
        for p in sorted(self.project_dir.iterdir()):
            if not p.is_file() or p.suffix.lower() != suffix.lower():
                continue
            if suffix.lower() == ".gvt" and p.name.upper().startswith(("SYS_", "_SYS_")):
                continue
            return p
        return fallback

    def commit(
        self,
        *,
        backup: bool = True,
        sync_archive: bool = True,
        verify: bool = True,
        check_not_open: bool = True,
    ) -> dict:
        """Apply all queued surgical edits in-place, leaving untouched files byte-identical."""
        if check_not_open:
            _check_project_not_open_in_autoshop(self.project_dir)

        dst = self.project_dir
        ref = get_reference_dir()
        root = ET.fromstring(nh.decode_metadata(self.hcp_path.read_bytes()))
        existing_hcp_files = {(f.findtext("FileName") or "").strip(): f for f in root.findall("file")}
        folder_path = dst / "folder.txt"
        folder_text = folder_path.read_text(encoding="utf-8") if folder_path.is_file() else ""

        # Collect candidate filenames that will be touched for minimal pre-write backup
        touched: set[str] = set()
        added: list[str] = []
        modified: list[str] = []

        def mark_file(fn: str) -> None:
            touched.add(fn)
            if (dst / fn).is_file():
                if fn not in modified and fn not in added:
                    modified.append(fn)
            else:
                if fn not in added:
                    added.append(fn)

        if self._main_nets is not None:
            mark_file("MAIN.LD")
        for nm, _, _ in self._sbr_ops:
            mark_file(f"{nm}.LD")
        for nm, _, _ in self._gvt_upserts:
            mark_file(f"{nm}.gvt")
        for nm, _, _ in self._gvt_comment_edits:
            mark_file(f"{nm}.gvt")
        for nm, _, _ in self._fb_ops:
            mark_file(f"{nm}.FB")
        for nm, _, _ in self._fc_ops:
            mark_file(f"{nm}.FC")
        for nm, _ in self._io_stru_ops:
            mark_file(f"{nm}.stru")
        for nm, _ in self._stru_ops:
            mark_file(f"{nm}.stru")
        if self._fbi_adds:
            mark_file("功能块实例.fbi")

        hcp_dirty = False
        folder_dirty = False

        # Snapshot pre-write state for touched files + .hcp + folder.txt
        backup_dir: Path | None = None
        if backup and touched:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            backup_dir = dst / BACKUP_DIR_NAME / stamp
            backup_dir.mkdir(parents=True, exist_ok=True)
            manifest = {"timestamp": stamp, "existed": [], "created": []}
            for fn in sorted(touched | {self.hcp_path.name, "folder.txt"}):
                src = dst / fn
                if src.is_file():
                    shutil.copy2(src, backup_dir / fn)
                    manifest["existed"].append(fn)
                elif fn in touched:
                    manifest["created"].append(fn)
            (backup_dir / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
            )

        # Templates for registering newly added objects in .hcp
        blank_root = ET.fromstring(
            nh.decode_metadata((ref / "blank-easy521" / "easy521IoValidation.hcp").read_bytes())
        )
        blank_files = {f.findtext("FileName"): f for f in blank_root.findall("file")}
        tpl_sbr = blank_files["SBR_001.LD"]
        tpl_gvt = blank_files["变量表.gvt"]
        fb_entry_tpl = ET.parse(ref / "fb-format" / "block-entry.xml").getroot()

        next_id = max((int(f.attrib["id"]) for f in root.findall("file")), default=0) + 1
        max_sbr_pou = max(
            (
                int(f.findtext("POUID") or "-1")
                for f in root.findall("file")
                if (f.findtext("FileName") or "").lower().endswith(".ld")
                and (f.findtext("FileName") or "").upper() != "MAIN.LD"
            ),
            default=-1,
        )

        # 1. MAIN & Subroutines
        ld_header = (dst / "MAIN.LD").read_bytes()[:217]
        if self._main_nets is not None:
            audit_net_widths("MAIN", self._main_nets, max_cond_w=self.max_cond_w)
            (dst / "MAIN.LD").write_bytes(
                nh.build_single_ladder(ld, ld_header, self._main_nets, self.system_axis, native_layout=True)
            )
        for sbr_name, nets, folder in self._sbr_ops:
            audit_net_widths(sbr_name, nets, max_cond_w=self.max_cond_w)
            fn = f"{sbr_name}.LD"
            (dst / fn).write_bytes(
                nh.build_single_ladder(ld, ld_header, nets, self.system_axis, native_layout=True)
            )
            if fn not in existing_hcp_files:
                max_sbr_pou += 1
                e = deepcopy(tpl_sbr)
                e.set("id", str(next_id))
                next_id += 1
                e.find("Caption").text = sbr_name
                e.find("Alias").text = sbr_name
                e.find("FileName").text = fn
                e.find("POUID").text = str(max_sbr_pou)
                root.append(e)
                existing_hcp_files[fn] = e
                hcp_dirty = True
                if folder_text:
                    folder_text = _upsert_folder_entry(folder_text, "PROG", fn, folder)
                    folder_dirty = True

        # 2. Custom FBs & FCs
        ref_fb = self._find_sample_header(".FB", ref / "fb-format" / "mapDigitalInputGroup.FB")
        for fb_name, var_defs, nets in self._fb_ops:
            fn = f"{fb_name}.FB"
            build_native_fb(dst, fb_name, var_defs, nets, ref_fb=ref_fb, max_cond_w=self.max_cond_w)
            if fn not in existing_hcp_files:
                e = deepcopy(fb_entry_tpl)
                e.set("id", str(next_id))
                next_id += 1
                e.find("Caption").text = fb_name
                e.find("Alias").text = fb_name
                e.find("FileName").text = fn
                root.append(e)
                existing_hcp_files[fn] = e
                hcp_dirty = True
                if folder_text:
                    folder_text = _upsert_folder_entry(folder_text, "FB", fn, None)
                    folder_dirty = True

        for fc_name, var_defs, nets in self._fc_ops:
            fn = f"{fc_name}.FC"
            build_native_fc(dst, fc_name, var_defs, nets, ref_fb_or_fc=ref_fb, max_cond_w=self.max_cond_w)
            if fn not in existing_hcp_files:
                e = deepcopy(fb_entry_tpl)
                e.set("id", str(next_id))
                next_id += 1
                e.find("FileType").text = "46"
                e.find("ProgType").text = "8"
                e.find("Caption").text = fc_name
                e.find("Alias").text = fc_name
                e.find("FileName").text = fn
                root.append(e)
                existing_hcp_files[fn] = e
                hcp_dirty = True
                if folder_text:
                    folder_text = _upsert_folder_entry(folder_text, "FC", fn, None)
                    folder_dirty = True

        # 3. Structures
        ref_stru = self._find_sample_header(".stru", ref / "io-records" / "DI_X.stru")
        for s_name, cmt in self._io_stru_ops:
            fn = f"{s_name}.stru"
            write_io_structure(dst, s_name, cmt)
            if fn not in existing_hcp_files:
                e = deepcopy(tpl_gvt)
                e.set("id", str(next_id))
                next_id += 1
                e.find("FileType").text = "31"
                e.find("Caption").text = s_name
                e.find("Alias").text = s_name
                e.find("FileName").text = fn
                e.find("POUID").text = "-1"
                root.append(e)
                existing_hcp_files[fn] = e
                hcp_dirty = True
                if folder_text:
                    folder_text = _insert_struct_folder_entry(folder_text, fn)
                    folder_dirty = True

        for s_name, members in self._stru_ops:
            fn = f"{s_name}.stru"
            write_custom_structure(dst, s_name, members, ref_stru=ref_stru)
            if fn not in existing_hcp_files:
                e = deepcopy(tpl_gvt)
                e.set("id", str(next_id))
                next_id += 1
                e.find("FileType").text = "31"
                e.find("Caption").text = s_name
                e.find("Alias").text = s_name
                e.find("FileName").text = fn
                e.find("POUID").text = "-1"
                root.append(e)
                existing_hcp_files[fn] = e
                hcp_dirty = True
                if folder_text:
                    folder_text = _insert_struct_folder_entry(folder_text, fn)
                    folder_dirty = True

        # 4. GVT upserts (preserving untouched variable records byte-for-byte!)
        ref_gvt = self._find_sample_header(".gvt", ref / "blank-easy521" / "变量表.gvt")
        for gvt_name, new_recs, folder in self._gvt_upserts:
            fn = f"{gvt_name}.gvt"
            gp = dst / fn
            if gp.is_file():
                raw = gp.read_bytes()
                hdr = raw[:217]
                existing_map = nh.global_records(raw)
                ordered_names = list(existing_map.keys())
                rec_by_name = {k: blob for k, (_fields, blob) in existing_map.items()}
                for rec in new_recs:
                    r_name = ld.Reader(rec, 8).s()
                    if r_name not in rec_by_name:
                        ordered_names.append(r_name)
                    rec_by_name[r_name] = rec
                merged = [rec_by_name[k] for k in ordered_names]
                gp.write_bytes(hdr + ld.u32(len(merged)) + b"".join(merged))
            else:
                hdr = ref_gvt.read_bytes()[:217]
                gp.write_bytes(hdr + ld.u32(len(new_recs)) + b"".join(new_recs))
                if fn not in existing_hcp_files:
                    e = deepcopy(tpl_gvt)
                    e.set("id", str(next_id))
                    next_id += 1
                    e.find("Caption").text = gvt_name
                    e.find("Alias").text = gvt_name
                    e.find("FileName").text = fn
                    root.append(e)
                    existing_hcp_files[fn] = e
                    hcp_dirty = True
                    if folder_text:
                        folder_text = _upsert_folder_entry(folder_text, "VAR", fn, folder)
                        folder_dirty = True

        # 5. Surgical single-variable comment edits
        for gvt_name, var_name, new_cmt in self._gvt_comment_edits:
            gp = dst / f"{gvt_name}.gvt"
            if not gp.is_file():
                raise FileNotFoundError(f"GVT not found for comment update: {gp}")
            raw = gp.read_bytes()
            fields = nh.global_fields(raw)
            if var_name not in fields:
                raise KeyError(f"Variable {var_name!r} not found in {gp.name}")
            _init_f, (_old_cmt, c_start, c_end), _sz = fields[var_name]
            gp.write_bytes(raw[:c_start] + ld.string(new_cmt) + raw[c_end:])

        # 6. Append FB instances in 功能块实例.fbi
        if self._fbi_adds:
            fbi_path = dst / "功能块实例.fbi"
            raw = fbi_path.read_bytes()
            r = ld.Reader(raw, 217)
            old_count = r.i()
            # Walk existing FBI records to find exact splice point before trailing footer
            for _ in range(old_count):
                k = r.i()
                assert r.i() == k
                r.s(); r.s(); r.take(8); r.s()
                assert r.take(3) == b"\xff\xfe\xff"
                al = r.take(1)[0]
                r.take(al * 2)
                r.take(8)
                r.s()  # fb_type
                r.take(8)  # slot + 0xFFFFFFFF
            existing_body = raw[221 : r.p]
            tail = raw[r.p :]
            extra_blobs = []
            for idx, (inst_nm, fb_tp, cmt, addr) in enumerate(self._fbi_adds):
                slot = old_count + idx
                use_addr = addr if addr is not None else (0x02104000 + slot * 0x100)
                extra_blobs.append(fbi_record(inst_nm, fb_tp, cmt, use_addr, slot))
            fbi_path.write_bytes(raw[:217] + ld.u32(old_count + len(extra_blobs)) + existing_body + b"".join(extra_blobs) + tail)

        # 7. Save updated .hcp & folder.txt ONLY when new files were registered
        if hcp_dirty:
            root.find("MaxFileID").text = str(next_id - 1)
            if root.find("MaxSubID") is not None:
                root.find("MaxSubID").text = str(max(0, max_sbr_pou))
            self.hcp_path.write_bytes(nh.serialize_metadata(root))
            if self.hcp_path.name not in modified:
                modified.append(self.hcp_path.name)
        if folder_dirty:
            folder_path.write_bytes(folder_text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8"))
            if "folder.txt" not in modified:
                modified.append("folder.txt")

        # 8. Sync .hcpp & binary readback self-check
        hcpp_report = None
        if sync_archive:
            hcpp_path = sync_hcpp(dst)
            if verify:
                hcpp_report = verify_hcpp(hcpp_path, project_dir=dst)
                assert hcpp_report["roundtrip_ok"], "Patched HCPP roundtrip failed"
                assert not hcpp_report["out_of_sync"], f"Patched HCPP out of sync: {hcpp_report['out_of_sync']}"

        if verify:
            ET.fromstring(nh.decode_metadata(self.hcp_path.read_bytes()))
            for fn in touched:
                p = dst / fn
                low = fn.lower()
                if low.endswith(".ld"):
                    nh.nets(p)
                elif low.endswith(".gvt"):
                    nh.gv(p)
                elif low.endswith(".stru"):
                    nh.stdef(p)
                elif low.endswith((".fb", ".fc")):
                    nh.blockvars(p)

        all_source_files = [
            p.name for p in dst.iterdir() if p.is_file() and p.suffix.lower() not in (".hcpp", ".log", ".prg")
        ]
        untouched_cnt = len(set(all_source_files) - set(modified) - set(added))
        return {
            "project_dir": str(dst),
            "modified": sorted(modified),
            "added": sorted(added),
            "untouched_files": untouched_cnt,
            "backup_dir": str(backup_dir) if backup_dir else None,
            "hcpp": hcpp_report,
        }


def rollback_last_patch(project_dir: Path | str, *, sync_archive: bool = True) -> dict:
    """Restore the most recent .autoshop_backups snapshot and re-sync .hcpp."""
    dst = Path(project_dir).resolve()
    _check_project_not_open_in_autoshop(dst)
    broot = dst / BACKUP_DIR_NAME
    if not broot.is_dir():
        raise FileNotFoundError(f"No patch backups found in {broot}")
    snaps = sorted([d for d in broot.iterdir() if d.is_dir() and (d / "manifest.json").is_file()])
    if not snaps:
        raise FileNotFoundError(f"No valid backup snapshots in {broot}")
    latest = snaps[-1]
    manifest = json.loads((latest / "manifest.json").read_text(encoding="utf-8"))

    restored: list[str] = []
    removed: list[str] = []
    for fn in manifest.get("existed", []):
        src = latest / fn
        if src.is_file():
            shutil.copy2(src, dst / fn)
            restored.append(fn)
    for fn in manifest.get("created", []):
        p = dst / fn
        if p.is_file():
            p.unlink()
            removed.append(fn)

    shutil.rmtree(latest, ignore_errors=True)
    hcpp_report = None
    if sync_archive:
        hcpp_path = sync_hcpp(dst)
        hcpp_report = verify_hcpp(hcpp_path, project_dir=dst)
    return {
        "project_dir": str(dst),
        "rolled_back_snapshot": latest.name,
        "restored": sorted(restored),
        "removed": sorted(removed),
        "hcpp": hcpp_report,
    }
