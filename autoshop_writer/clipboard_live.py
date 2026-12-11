# -*- coding: utf-8 -*-
"""Live clipboard hot-paste engine for Inovance AutoShop V4.12 (Mode 2 default).

Supports direct live insertion into an ALREADY-OPEN AutoShop V4.12 project
without closing the project or rebuilding a new project folder:
  - Ladder networks (.LD/.FB/.FC): native registered format 'LD Clip Format V3'
  - Global variable rows (.gvt):   native registered format 'H530 UDV Clip Format' + CF_UNICODETEXT

Mode 2 (default: auto_paste=True, restore_clipboard=True):
  1. Validates ladder column width (<= 18) or GVT comment delimiters before touching clipboard.
  2. Snapshots the user's current Windows text clipboard (CF_UNICODETEXT).
  3. Writes the native AutoShop binary clipboard payload.
  4. Verifies a unique target AutoShop.exe window is open with a loaded project, activates it,
     sends Ctrl+V (and optional F7 compile), then restores the user's original clipboard text.

Pass auto_paste=False (or CLI --clipboard-only) for zero-focus-change clipboard-only preparation.
"""

from __future__ import annotations

import ctypes
from pathlib import Path
import struct
import sys
import time
from typing import Any

from . import native_helpers as nh
from . import native_ld as ld
from .project_writer import audit_net_widths, validate_gvt_comment


LD_CLIP_FORMAT_NAME = "LD Clip Format V3"
GVT_CLIP_FORMAT_NAME = "H530 UDV Clip Format"
CF_UNICODETEXT = 13


# ---------------------------------------------------------------------------
# Pure binary codecs (cross-platform, unit-testable without GUI)
# ---------------------------------------------------------------------------

def encode_ld_clipboard(
    networks: list[dict],
    *,
    system_axis: str = "Axis_0",
    max_cond_w: int = 18,
) -> bytes:
    """Encode ladder networks into AutoShop's native 'LD Clip Format V3' binary payload."""
    if not networks:
        raise ValueError("networks must not be empty")
    audit_net_widths("CLIPBOARD", networks, max_cond_w=max_cond_w)

    fake_header = b"\x00" * 217
    ld_bytes = nh.build_single_ladder(ld, fake_header, networks, system_axis=system_axis, native_layout=True)
    nodes, _ = ld.read_ld(ld_bytes, 217)
    if not nodes:
        raise ValueError("No ladder nodes produced from networks")

    clip_nodes: list[bytes] = []
    ys: list[int] = []
    xs: list[int] = []
    for n in nodes:
        h = bytes.fromhex(n["head"])
        _ident, _k, _, x, y = struct.unpack_from("<IIHII", h, 0)
        tail = bytes.fromhex(n["tail"])
        nh_h = struct.unpack_from("<I", tail, 4)[0]
        ys.extend([y, y + max(1, nh_h) - 1])
        xs.extend([x, x + max(1, n["type"]) - 1])
        # Clip format omits the leading 4-byte node ident prefix from each encoded node record.
        clip_nodes.append(ld.encode_node(n)[4:])

    header = struct.pack("<IIIIH", min(ys), max(ys), min(xs), max(xs), len(clip_nodes))
    return header + b"".join(clip_nodes) + b"\x00\x00"


def decode_ld_clipboard(data: bytes) -> dict[str, Any]:
    """Decode an AutoShop 'LD Clip Format V3' binary clipboard buffer."""
    if len(data) < 18:
        raise ValueError(f"LD Clip Format V3 buffer too short: {len(data)} bytes")
    min_y, max_y, min_x, max_x, count = struct.unpack_from("<IIIIH", data, 0)
    r = ld.Reader(data, 18)
    nodes = []
    for _ in range(count):
        head_no_id = r.take(40)
        kind, _pad, col, row, net_idx, ident = struct.unpack_from("<IHIIHI", head_no_id, 0)
        width = r.h()
        text = r.s()
        tail = r.take(20)
        height = struct.unpack_from("<I", tail, 4)[0]
        extra = None
        if kind == 14:
            extra = {
                "version": r.s(),
                "en": r.s(),
                "ins": r.h(),
                "outs": r.h(),
                "strings": [r.s() for _ in range(r.h())],
            }
        elif kind == 15:
            extra = {
                "version": r.s(),
                "en": r.s(),
                "instance": r.s(),
                "ins": r.h(),
                "outs": r.h(),
                "strings": [r.s() for _ in range(r.h())],
            }
        elif kind == 16:
            extra = {
                "version": r.s(),
                "en": r.s(),
                "ins": r.h(),
                "outs": r.h(),
                "strings": [r.s() for _ in range(r.h())],
            }
        nodes.append(
            {
                "id": ident,
                "kind": kind,
                "x": col,
                "y": row,
                "width": width,
                "height": height,
                "net_index": net_idx,
                "text": text,
                "extra": extra,
            }
        )
    return {
        "format": LD_CLIP_FORMAT_NAME,
        "bbox": {"min_y": min_y, "max_y": max_y, "min_x": min_x, "max_x": max_x},
        "node_count": count,
        "nodes": nodes,
    }


def _encode_mfc_wstr(text: str) -> bytes:
    """Encode a Unicode string in MFC CArchive CStringW format (ff fe ff <len> <utf16le>)."""
    if not text:
        return b"\xff\xfe\xff\x00"
    raw = text.encode("utf-16le")
    n = len(text)
    if n < 0xFF:
        return b"\xff\xfe\xff" + bytes([n]) + raw
    return b"\xff\xfe\xff\xff" + struct.pack("<H", n) + raw


def _read_mfc_wstr(data: bytes, pos: int) -> tuple[str, int]:
    if data[pos : pos + 3] != b"\xff\xfe\xff":
        raise ValueError(f"Expected MFC CStringW marker at offset {pos}, got {data[pos:pos+4].hex()}")
    pos += 3
    n = data[pos]
    pos += 1
    if n == 0xFF:
        n = struct.unpack_from("<H", data, pos)[0]
        pos += 2
    end = pos + n * 2
    return data[pos:end].decode("utf-16le"), end


def _normalize_gvt_row(item: dict[str, Any] | tuple[Any, ...], *, check_comment: bool = True) -> list[str]:
    """Normalize a variable spec into AutoShop's 14-column GVT clipboard row."""
    if isinstance(item, dict):
        name = str(item["name"]).strip()
        dtype = str(item.get("type", "BOOL")).strip()
        initial = str(item.get("initial", "OFF" if dtype.upper() == "BOOL" else "0"))
        retain_val = item.get("retain", False)
        if isinstance(retain_val, bool):
            retain_str = "保持" if retain_val else "不保持"
        else:
            retain_str = "保持" if str(retain_val).strip() in ("保持", "掉电保持", "True", "true", "1") else "不保持"
        scope = str(item.get("scope", "私有")).strip() or "私有"
        comment = str(item.get("comment", ""))
        address = str(item.get("address", "")).strip()
    elif isinstance(item, (tuple, list)):
        if len(item) == 4:
            name, dtype, initial, comment = item
            retain_str, scope, address = "不保持", "私有", ""
        elif len(item) == 5:
            name, dtype, initial, retain_val, comment = item
            retain_str = "保持" if retain_val in (True, "保持", "掉电保持", 1) else "不保持"
            scope, address = "私有", ""
        elif len(item) >= 6:
            name, dtype, initial, retain_val, comment, address = item[:6]
            retain_str = "保持" if retain_val in (True, "保持", "掉电保持", 1) else "不保持"
            scope = "私有"
        else:
            raise ValueError(f"Unsupported GVT row tuple length {len(item)}: {item!r}")
        name, dtype, initial, comment, address = (
            str(name).strip(),
            str(dtype).strip(),
            str(initial),
            str(comment),
            str(address).strip(),
        )
    else:
        raise TypeError(f"Unsupported GVT row type: {type(item).__name__}")

    if not name:
        raise ValueError("GVT variable name must not be empty")
    if check_comment:
        comment = validate_gvt_comment(comment)
    # AutoShop 14 columns:
    # 1:name, 2:type, 3:initial, 4:initial_dup, 5:retain, 6:scope, 7:comment, 8:address, 9..14:reserved
    return [name, dtype, initial, initial, retain_str, scope, comment, address, "", "", "", "", "", ""]


def encode_gvt_clipboard(
    variables: list[dict[str, Any] | tuple[Any, ...]],
    *,
    check_comment: bool = True,
) -> tuple[bytes, str]:
    """Encode variable rows into AutoShop 'H530 UDV Clip Format' + TSV text."""
    if not variables:
        raise ValueError("variables must not be empty")
    rows = [_normalize_gvt_row(v, check_comment=check_comment) for v in variables]
    cells: list[bytes] = []
    for r_idx, cols in enumerate(rows, start=1):
        for c_idx, val in enumerate(cols, start=1):
            cells.append(struct.pack("<II", r_idx, c_idx) + _encode_mfc_wstr("") + _encode_mfc_wstr(val))
    payload = struct.pack("<H", len(cells)) + b"".join(cells)
    tsv = "".join("\t".join(r) + "\r\n" for r in rows)
    return payload, tsv


def decode_gvt_clipboard(data: bytes) -> list[list[str]]:
    """Decode AutoShop 'H530 UDV Clip Format' back into rows of strings."""
    if len(data) < 2:
        raise ValueError(f"H530 UDV Clip Format buffer too short: {len(data)} bytes")
    total_cells = struct.unpack_from("<H", data, 0)[0]
    pos = 2
    grid: dict[int, dict[int, str]] = {}
    for _ in range(total_cells):
        row_idx, col_idx = struct.unpack_from("<II", data, pos)
        pos += 8
        _prefix, pos = _read_mfc_wstr(data, pos)
        val, pos = _read_mfc_wstr(data, pos)
        grid.setdefault(row_idx, {})[col_idx] = val
    out: list[list[str]] = []
    for r_idx in sorted(grid):
        cols = grid[r_idx]
        max_c = max(cols) if cols else 0
        out.append([cols.get(c, "") for c in range(1, max_c + 1)])
    return out


def export_gvt_csv(
    variables: list[dict[str, Any] | tuple[Any, ...]],
    output_path: Path | str,
    *,
    check_comment: bool = True,
) -> Path:
    """Export variables to AutoShop V4.12 native GBK CSV format for '全局变量表 -> 右键 -> 导入(M)'."""
    if not variables:
        raise ValueError("variables must not be empty")
    rows = [_normalize_gvt_row(v, check_comment=check_comment) for v in variables]
    lines = ["序号,变量名,数据类型,隐藏初始值,初始值,掉电保持,网络公开,注释,软元件地址,"]
    for idx, r in enumerate(rows, start=1):
        # r = [name, dtype, init, init, retain, scope, comment, address, ...]
        name, dtype, init_val, _init2, retain, scope, comment, address = r[:8]
        # AutoShop native CSV is comma-delimited GBK without quotes; sanitize commas in comment
        safe_comment = comment.replace(",", "，").replace("\r", " ").replace("\n", " ")
        lines.append(f"{idx},{name},{dtype},,{init_val},{retain},{scope},{safe_comment},{address},")
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(("\r\n".join(lines) + "\r\n").encode("gbk"))
    return out


# ---------------------------------------------------------------------------
# Windows Win32 clipboard & safe AutoShop Mode 2 auto-paste helpers
# ---------------------------------------------------------------------------

def _require_windows() -> None:
    if sys.platform != "win32":
        raise RuntimeError("Windows clipboard / AutoShop live paste requires Windows (win32)")


def _win32_handles():
    _require_windows()
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
    user32.RegisterClipboardFormatW.restype = wintypes.UINT
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.EnumClipboardFormats.argtypes = [wintypes.UINT]
    user32.EnumClipboardFormats.restype = wintypes.UINT
    user32.GetClipboardFormatNameW.argtypes = [wintypes.UINT, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClipboardFormatNameW.restype = ctypes.c_int
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = wintypes.BOOL

    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalSize.restype = ctypes.c_size_t
    return user32, kernel32


def _open_clipboard_retry(user32, retries: int = 10) -> None:
    for _ in range(retries):
        if user32.OpenClipboard(0):
            return
        time.sleep(0.03)
    raise RuntimeError("Failed to open Windows clipboard (locked by another application)")


def snapshot_clipboard_text() -> str | None:
    """Capture current CF_UNICODETEXT on Windows clipboard (None if absent)."""
    user32, kernel32 = _win32_handles()
    _open_clipboard_retry(user32)
    try:
        if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return None
        h = user32.GetClipboardData(CF_UNICODETEXT)
        if not h:
            return None
        sz = kernel32.GlobalSize(h)
        ptr = kernel32.GlobalLock(h)
        if not ptr or not sz:
            return None
        try:
            raw = ctypes.string_at(ptr, sz)
        finally:
            kernel32.GlobalUnlock(h)
        return raw.decode("utf-16le", errors="ignore").split("\x00", 1)[0]
    finally:
        user32.CloseClipboard()


def _put_clipboard_items(items: list[tuple[int, bytes, int]]) -> None:
    """Atomically replace Windows clipboard with [(format_id, payload_bytes, min_alloc_size), ...]."""
    user32, kernel32 = _win32_handles()
    _open_clipboard_retry(user32)
    try:
        user32.EmptyClipboard()
        for fmt_id, data, min_sz in items:
            alloc_sz = max(min_sz, len(data))
            hmem = kernel32.GlobalAlloc(0x0042, alloc_sz)  # GHND = MOVEABLE | ZEROINIT
            if not hmem:
                raise MemoryError(f"GlobalAlloc({alloc_sz}) failed")
            ptr = kernel32.GlobalLock(hmem)
            if not ptr:
                raise MemoryError("GlobalLock failed")
            try:
                ctypes.memmove(ptr, data, len(data))
            finally:
                kernel32.GlobalUnlock(hmem)
            if not user32.SetClipboardData(fmt_id, hmem):
                raise RuntimeError(f"SetClipboardData(fmt={fmt_id}) failed")
    finally:
        user32.CloseClipboard()


def restore_clipboard_text(text: str | None) -> None:
    """Restore saved CF_UNICODETEXT onto Windows clipboard (or clear if None)."""
    user32, _ = _win32_handles()
    if text is None:
        _open_clipboard_retry(user32)
        try:
            user32.EmptyClipboard()
        finally:
            user32.CloseClipboard()
        return
    encoded = (text + "\x00").encode("utf-16le")
    _put_clipboard_items([(CF_UNICODETEXT, encoded, len(encoded))])


def find_autoshop_windows(title_contains: str = "") -> list[dict[str, Any]]:
    """Enumerate visible top-level AutoShop.exe main windows via pure Win32 ctypes."""
    _require_windows()
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int

    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

    matches: list[dict[str, Any]] = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL

    def cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        if user32.GetWindow(hwnd, 4):  # GW_OWNER -> skip owned dialogs/popups
            return True
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return True
        hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if not hproc:
            return True
        try:
            pbuf = ctypes.create_unicode_buffer(512)
            plen = wintypes.DWORD(512)
            if not kernel32.QueryFullProcessImageNameW(hproc, 0, pbuf, ctypes.byref(plen)):
                return True
            exe_name = Path(pbuf.value).name.lower()
        finally:
            kernel32.CloseHandle(hproc)
        if exe_name != "autoshop.exe":
            return True
        tlen = user32.GetWindowTextLengthW(hwnd)
        tbuf = ctypes.create_unicode_buffer(tlen + 2)
        user32.GetWindowTextW(hwnd, tbuf, tlen + 1)
        title = tbuf.value
        if title_contains and title_contains.lower() not in title.lower():
            return True
        matches.append({"hwnd": int(hwnd), "pid": int(pid.value), "title": title})
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return matches


def _send_vk_chord(vks: list[int]) -> None:
    """Send a keyboard chord (e.g. [VK_CONTROL, ord('V')]) via Win32 SendInput."""
    _require_windows()

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", ctypes.c_ushort),
            ("wScan", ctypes.c_ushort),
            ("dwFlags", ctypes.c_uint),
            ("time", ctypes.c_uint),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("_pad", ctypes.c_byte * 32)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", ctypes.c_uint), ("union", _INPUT_UNION)]

    events = []
    for vk in vks:
        inp = INPUT(type=1)
        inp.union.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=0, time=0, dwExtraInfo=0)
        events.append(inp)
    for vk in reversed(vks):
        inp = INPUT(type=1)
        inp.union.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=2, time=0, dwExtraInfo=0)
        events.append(inp)

    arr = (INPUT * len(events))(*events)
    sent = ctypes.windll.user32.SendInput(len(events), arr, ctypes.sizeof(INPUT))
    if sent != len(events):
        raise RuntimeError(f"SendInput sent {sent}/{len(events)} key events")


def _activate_and_send_keys(
    hwnd: int,
    chords: list[list[int]],
    *,
    maximize: bool = True,
    settle_sec: float = 0.08,
    final_wait_sec: float = 0.12,
) -> None:
    """Bring verified AutoShop window to foreground (maximized by default) and dispatch key chords fast."""
    _require_windows()
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.IsZoomed.argtypes = [wintypes.HWND]
    user32.IsZoomed.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL

    if maximize:
        if not user32.IsZoomed(hwnd):
            user32.ShowWindow(hwnd, 3)  # SW_SHOWMAXIMIZED
            time.sleep(0.05)
    elif user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        time.sleep(0.05)
    # Briefly tap ALT if Windows foreground lock resists SetForegroundWindow
    if int(user32.GetForegroundWindow() or 0) != hwnd:
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.04)
    if int(user32.GetForegroundWindow() or 0) != hwnd:
        _send_vk_chord([0x12])  # VK_MENU tap unlocks foreground transfer cleanly
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.06)
    fg = int(user32.GetForegroundWindow() or 0)
    if fg != hwnd:
        raise RuntimeError(
            f"Safety abort: could not activate AutoShop window hwnd={hwnd} (foreground={fg}). "
            "No keys were sent to prevent pasting into another app."
        )
    for idx, chord in enumerate(chords):
        _send_vk_chord(chord)
        time.sleep(settle_sec if idx < len(chords) - 1 else final_wait_sec)


def _select_target_autoshop(title_contains: str = "") -> dict[str, Any]:
    wins = find_autoshop_windows(title_contains=title_contains)
    if not wins:
        hint = f" matching {title_contains!r}" if title_contains else ""
        raise RuntimeError(
            f"No visible AutoShop.exe main window found{hint}. "
            "If AutoShop IS open but this command runs inside a non-interactive/sandboxed shell, "
            "pass --clipboard-only (auto_paste=False) and send Ctrl+V via your desktop automation tool, "
            "or run from a normal interactive Windows PowerShell/CMD terminal."
        )
    if len(wins) > 1:
        titles = [w["title"] for w in wins]
        raise RuntimeError(f"Multiple AutoShop windows found {titles}; pass title_contains=... to disambiguate.")
    win = wins[0]
    if " - [" not in win["title"]:
        raise RuntimeError(
            f"AutoShop window has no open project tab ({win['title']!r}). Open a .LD/.FB/.FC/.gvt tab first."
        )
    return win


def _ensure_dpi_aware() -> None:
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _find_active_mdi_view_rect(main_hwnd: int) -> tuple[int, int, int, int]:
    """Return physical screen rect (L, T, R, B) of AutoShop's active MDI ladder editor view."""
    from ctypes import wintypes

    _ensure_dpi_aware()
    user32 = ctypes.windll.user32
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumChildWindows.argtypes = [wintypes.HWND, WNDENUMPROC, wintypes.LPARAM]
    user32.EnumChildWindows.restype = wintypes.BOOL
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetWindow.restype = wintypes.HWND
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL

    mdi_client = 0

    def find_mdi(ch, _):
        nonlocal mdi_client
        buf = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(ch, buf, 128)
        if buf.value == "MDIClient":
            mdi_client = int(ch)
            return False
        return True

    user32.EnumChildWindows(main_hwnd, WNDENUMPROC(find_mdi), 0)
    if not mdi_client:
        raise RuntimeError("Could not find AutoShop MDIClient workspace window")

    # Topmost visible MDI child is the active tab
    active_child = user32.GetWindow(mdi_client, 5)  # GW_CHILD
    while active_child and not user32.IsWindowVisible(active_child):
        active_child = user32.GetWindow(active_child, 2)  # GW_HWNDNEXT
    target_view = int(active_child or mdi_client)

    # Prefer the inner AfxFrameOrView client pane
    inner_view = 0

    def find_view(ch, _):
        nonlocal inner_view
        if not user32.IsWindowVisible(ch):
            return True
        buf = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(ch, buf, 128)
        if "AfxFrameOrView" in buf.value:
            inner_view = int(ch)
            return False
        return True

    if active_child:
        user32.EnumChildWindows(active_child, WNDENUMPROC(find_view), 0)
    if inner_view:
        target_view = inner_view

    rc = wintypes.RECT()
    user32.GetWindowRect(target_view, ctypes.byref(rc))
    return (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))


def _scan_vertical_strip_rgb(screen_x: int, top_y: int, bottom_y: int) -> list[tuple[int, int, int]]:
    """Capture a 1px-wide vertical RGB strip directly from screen DC in <0.5ms (pure Win32 GDI)."""
    height = bottom_y - top_y
    if height <= 0:
        return []
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    user32.GetDC.argtypes = [ctypes.c_void_p]
    user32.GetDC.restype = ctypes.c_void_p
    user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    user32.ReleaseDC.restype = ctypes.c_int
    gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
    gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
    gdi32.CreateCompatibleBitmap.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    gdi32.CreateCompatibleBitmap.restype = ctypes.c_void_p
    gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    gdi32.SelectObject.restype = ctypes.c_void_p
    gdi32.BitBlt.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
    ]
    gdi32.BitBlt.restype = ctypes.c_int
    gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
    gdi32.DeleteDC.argtypes = [ctypes.c_void_p]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", ctypes.c_uint), ("biWidth", ctypes.c_int), ("biHeight", ctypes.c_int),
            ("biPlanes", ctypes.c_ushort), ("biBitCount", ctypes.c_ushort), ("biCompression", ctypes.c_uint),
            ("biSizeImage", ctypes.c_uint), ("biXPelsPerMeter", ctypes.c_int), ("biYPelsPerMeter", ctypes.c_int),
            ("biClrUsed", ctypes.c_uint), ("biClrImportant", ctypes.c_uint),
        ]

    gdi32.GetDIBits.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint,
        ctypes.c_void_p, ctypes.POINTER(BITMAPINFOHEADER), ctypes.c_uint,
    ]
    gdi32.GetDIBits.restype = ctypes.c_int

    hdc_scr = user32.GetDC(None)
    hdc_mem = gdi32.CreateCompatibleDC(hdc_scr)
    hbmp = gdi32.CreateCompatibleBitmap(hdc_scr, 1, height)
    old_obj = gdi32.SelectObject(hdc_mem, hbmp)
    try:
        gdi32.BitBlt(hdc_mem, 0, 0, 1, height, hdc_scr, screen_x, top_y, 0x00CC0020)  # SRCCOPY
        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = 1
        bmi.biHeight = -height  # top-down DIB
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0  # BI_RGB
        buf = (ctypes.c_ubyte * (height * 4))()
        gdi32.GetDIBits(hdc_mem, hbmp, 0, height, buf, ctypes.byref(bmi), 0)
        raw = bytes(buf)
        return [(raw[i + 2], raw[i + 1], raw[i]) for i in range(0, len(raw), 4)]
    finally:
        gdi32.SelectObject(hdc_mem, old_obj)
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(None, hdc_scr)


def _mouse_click_screen(screen_x: int, screen_y: int) -> None:
    _ensure_dpi_aware()
    user32 = ctypes.windll.user32
    user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    user32.SetCursorPos(int(screen_x), int(screen_y))

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", ctypes.c_long), ("dy", ctypes.c_long), ("mouseData", ctypes.c_uint),
            ("dwFlags", ctypes.c_uint), ("time", ctypes.c_uint), ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _IU(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("_pad", ctypes.c_byte * 32)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", ctypes.c_uint), ("union", _IU)]

    down = INPUT(type=0)
    down.union.mi = MOUSEINPUT(dwFlags=0x0002)  # MOUSEEVENTF_LEFTDOWN
    up = INPUT(type=0)
    up.union.mi = MOUSEINPUT(dwFlags=0x0004)  # MOUSEEVENTF_LEFTUP
    arr = (INPUT * 2)(down, up)
    user32.SendInput(2, arr, ctypes.sizeof(INPUT))


def _mouse_wheel_screen(screen_x: int, screen_y: int, delta: int) -> None:
    _ensure_dpi_aware()
    user32 = ctypes.windll.user32
    user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    user32.SetCursorPos(int(screen_x), int(screen_y))

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", ctypes.c_long), ("dy", ctypes.c_long), ("mouseData", ctypes.c_uint),
            ("dwFlags", ctypes.c_uint), ("time", ctypes.c_uint), ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _IU(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("_pad", ctypes.c_byte * 32)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", ctypes.c_uint), ("union", _IU)]

    ev = INPUT(type=0)
    ev.union.mi = MOUSEINPUT(mouseData=delta & 0xFFFFFFFF, dwFlags=0x0800)  # MOUSEEVENTF_WHEEL
    arr = (INPUT * 1)(ev)
    user32.SendInput(1, arr, ctypes.sizeof(INPUT))


def _find_header_bands(pixels: list[tuple[int, int, int]], top_y: int, min_height: int = 16) -> list[tuple[int, int]]:
    """Detect green network header bands RGB(220,230,230) in a vertical strip."""
    bands: list[tuple[int, int]] = []
    start: int | None = None
    for idx, (r, g, b) in enumerate(pixels):
        is_hdr = abs(r - 220) <= 12 and abs(g - 230) <= 12 and abs(b - 230) <= 12
        if is_hdr and start is None:
            start = idx
        elif not is_hdr and start is not None:
            if idx - start >= min_height:
                bands.append((top_y + start, top_y + idx - 1))
            start = None
    if start is not None and len(pixels) - start >= min_height:
        bands.append((top_y + start, top_y + len(pixels) - 1))
    return bands


def _find_selected_bottom_y(pixels: list[tuple[int, int, int]], top_y: int, scan_bot: int) -> int | None:
    """Return bottom screen Y of the currently selected network (blue fill RGB(230,245,255) + blue border)."""
    last_border = None
    last_fill = None
    for idx, (r, g, b) in enumerate(pixels):
        if b >= 170 and r <= 30 and g <= 30:
            if idx >= 4:
                pr, pg, pb = pixels[idx - 3]
                if (pb - pr) >= 15 and pb >= 235 and pg >= 230:
                    last_border = top_y + idx
        elif (b - r) >= 15 and b >= 235 and g >= 230:
            last_fill = top_y + idx
    if last_border is not None:
        return last_border
    if last_fill is not None:
        # If pale-blue selection fill ended cleanly above the bottom of the viewport, use it directly
        if last_fill < scan_bot - 12:
            return last_fill
        return -1  # selected body extends past viewport bottom
    return None


def _select_next_anchor_header(
    view_rect: tuple[int, int, int, int],
    *,
    first_network: bool,
    max_scrolls: int = 36,
) -> tuple[int, int]:
    """Locate and click the exact next green network header bar (strictly below the selected network)."""
    left, top, right, bottom = view_rect
    scan_x = left + int((right - left) * 0.72)
    scan_top = top + 6
    scan_bot = bottom - 48  # stay cleanly above horizontal scrollbar

    if first_network:
        _mouse_click_screen(scan_x, scan_top + 20)
        _send_vk_chord([0x11, 0x24])  # Ctrl+Home -> jump to 网络1
        time.sleep(0.08)
        pixels = _scan_vertical_strip_rgb(scan_x, scan_top, scan_bot)
        bands = _find_header_bands(pixels, scan_top)
        if not bands:
            raise RuntimeError("No network header bar found in AutoShop ladder canvas after Ctrl+Home.")
        mid_y = (bands[0][0] + bands[0][1]) // 2
        _mouse_click_screen(scan_x, mid_y)
        time.sleep(0.05)
        return (scan_x, mid_y)

    mid_x = scan_x
    mid_y_view = (scan_top + scan_bot) // 2
    for _ in range(max_scrolls):
        pixels = _scan_vertical_strip_rgb(scan_x, scan_top, scan_bot)
        sel_bot = _find_selected_bottom_y(pixels, scan_top, scan_bot)
        if sel_bot is not None and sel_bot > 0:
            bands = _find_header_bands(pixels, scan_top)
            for b_top, b_bot in bands:
                if b_top > sel_bot and b_bot <= scan_bot - 4:
                    click_y = (b_top + b_bot) // 2
                    _mouse_click_screen(scan_x, click_y)
                    time.sleep(0.05)
                    return (scan_x, click_y)
        # Scroll down gently (2 notches) so we never overshoot a tall FB network's bottom border
        _mouse_wheel_screen(mid_x, mid_y_view, -240)
        time.sleep(0.06)
    raise RuntimeError(
        "Could not locate the next trailing empty network header below the pasted network. "
        "Ensure at least 1 empty network exists below the insertion point."
    )


def _encode_single_node_clip(node: dict, *, force_max_y: int | None = None) -> bytes:
    """Encode a single AutoShop ladder node into 'LD Clip Format V3' (count=1)."""
    h = bytes.fromhex(node["head"])
    _ident, _k, _, x, y = struct.unpack_from("<IIHII", h, 0)
    nh_h = struct.unpack_from("<I", bytes.fromhex(node["tail"]), 4)[0]
    max_y = force_max_y if force_max_y is not None else (y + max(1, nh_h) - 1)
    header = struct.pack("<IIIIH", y, max_y, x, x + max(1, node["type"]) - 1, 1)
    return header + ld.encode_node(node)[4:] + b"\x00\x00"


def _decompose_network_nodes(net: dict, *, system_axis: str = "Axis_0") -> tuple[dict, list[dict], int, bool]:
    """Compile one network into (header_node, sorted_element_entries, net_max_y, has_branches)."""
    ld_bytes = nh.build_single_ladder(ld, b"\x00" * 217, [net], system_axis=system_axis, native_layout=True)
    nodes, _ = ld.read_ld(ld_bytes, 217)
    hdr_node = None
    elems: list[dict] = []
    has_branches = False
    for n in nodes:
        h = bytes.fromhex(n["head"])
        _ident, kind, _, x, y = struct.unpack_from("<IIHII", h, 0)
        bmark = struct.unpack_from("<I", h, 28)[0]
        nh_h = struct.unpack_from("<I", bytes.fromhex(n["tail"]), 4)[0]
        if kind == 11:
            hdr_node = n
        else:
            if kind == 8 or bmark:
                has_branches = True
            elems.append({"kind": kind, "x": x, "y": y, "w": n["type"], "h": nh_h, "node": n})
    if hdr_node is None:
        raise ValueError(f"Network {net.get('comment')!r} produced no header node")
    elems.sort(key=lambda e: (e["y"], e["x"]))
    net_max_y = max((e["y"] + max(1, e["h"]) - 1 for e in elems), default=2)
    return hdr_node, elems, net_max_y, has_branches


def live_paste_ladder(
    networks: list[dict],
    *,
    auto_paste: bool = True,
    maximize: bool = True,
    stream_networks: bool = False,
    stream_elements: bool = False,
    network_delay_sec: float = 0.22,
    element_delay_sec: float = 0.11,
    save_after: bool = False,
    title_contains: str = "",
    trigger_compile: bool = False,
    restore_clipboard: bool = True,
    system_axis: str = "Axis_0",
    max_cond_w: int = 18,
) -> dict[str, Any]:
    """Encode ladder networks into 'LD Clip Format V3' and (Mode 2 default) auto-paste into maximized AutoShop.

    Modes (with auto_paste=True):
      - stream_elements=True: Contact-by-contact / block-by-block rapid cascade (Video #1 style),
        pre-allocating each network frame above the trailing empty networks (preserving all >=6 empty
        networks untouched, zero empty networks between programs, zero deleted networks).
      - stream_networks=True: Network-by-network rapid cascade in strict top-to-bottom order.
      - Default (both False): Single-shot batch Ctrl+V paste.
    """
    payload = encode_ld_clipboard(networks, system_axis=system_axis, max_cond_w=max_cond_w)
    decoded = decode_ld_clipboard(payload)
    user32, _ = _win32_handles()
    fmt_ld = user32.RegisterClipboardFormatW(LD_CLIP_FORMAT_NAME)

    target_win = _select_target_autoshop(title_contains) if auto_paste else None
    saved_text = snapshot_clipboard_text() if (auto_paste and restore_clipboard) else None

    pasted = False
    compiled = False
    saved = False
    restored = False
    stream_trace: list[dict[str, Any]] = []
    try:
        if auto_paste and target_win is not None and stream_elements:
            # Pre-decompose every network BEFORE touching UI for blazing wall-clock speed
            prepared = []
            for net in networks:
                hdr_node, elems, net_max_y, has_branches = _decompose_network_nodes(net, system_axis=system_axis)
                full_clip = encode_ld_clipboard([net], system_axis=system_axis, max_cond_w=max_cond_w)
                hdr_clip = _encode_single_node_clip(hdr_node, force_max_y=net_max_y)
                elem_clips = [(e, _encode_single_node_clip(e["node"])) for e in elems]
                prepared.append((net, hdr_clip, elem_clips, net_max_y, has_branches, full_clip))

            _activate_and_send_keys(target_win["hwnd"], [], maximize=maximize, settle_sec=0.04, final_wait_sec=0.06)
            view_rect = _find_active_mdi_view_rect(target_win["hwnd"])
            # Select 网络1 (first empty anchor) once via Ctrl+Home + header bar click
            _select_next_anchor_header(view_rect, first_network=True)

            for idx, (net, hdr_clip, elem_clips, net_max_y, has_branches, full_clip) in enumerate(prepared):
                t0 = time.perf_counter()
                if has_branches or not elem_clips:
                    # Preserve exact parallel branch topology atomically
                    _put_clipboard_items([(fmt_ld, full_clip, max(8192, len(full_clip) + 128))])
                    _send_vk_chord([0x11, ord("V")])
                    time.sleep(max(0.20, float(network_delay_sec)))
                    # Advance cursor cleanly onto next empty anchor header
                    if idx < len(prepared) - 1:
                        _send_vk_chord([0x28])  # DOWN into row 1 col 0
                        time.sleep(0.025)
                        cur_y = 1
                        steps_down = max(1, (net_max_y + 1 - cur_y) // 2)
                        for _ in range(steps_down):
                            _send_vk_chord([0x28])
                            time.sleep(0.018)
                        time.sleep(0.05)
                    stream_trace.append(
                        {
                            "index": idx + 1,
                            "comment": net.get("comment", ""),
                            "mode": "whole_network_branch",
                            "elements": len(elem_clips),
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                        }
                    )
                    continue

                # 1. Pre-allocate empty network frame with exact title & row height above Empty Anchor 1
                _put_clipboard_items([(fmt_ld, hdr_clip, 8192)])
                _send_vk_chord([0x11, ord("V")])
                time.sleep(max(0.18, float(element_delay_sec) * 1.6))

                # 2. Step DOWN once from selected network header into (x=0, y=1)
                _send_vk_chord([0x28])  # VK_DOWN
                time.sleep(0.035)

                # 3. Rapidly paste every single element left-to-right, top-to-bottom!
                cur_x, cur_y = 0, 1
                col_steps_from_zero = 0
                prev_elem_w = 1
                for e, e_clip in elem_clips:
                    if e["y"] > cur_y:
                        for _ in range(col_steps_from_zero):
                            _send_vk_chord([0x25])  # VK_LEFT
                            time.sleep(0.015)
                        cur_x = 0
                        col_steps_from_zero = 0
                        prev_elem_w = 1
                        down_steps = (e["y"] - cur_y) // 2
                        for _ in range(down_steps):
                            _send_vk_chord([0x28])  # VK_DOWN (2 rows per step at col 0)
                            time.sleep(0.018)
                        cur_y = e["y"]
                    while cur_x < e["x"]:
                        _send_vk_chord([0x27])  # VK_RIGHT
                        cur_x += prev_elem_w
                        prev_elem_w = 1
                        col_steps_from_zero += 1
                        time.sleep(0.015)
                    time.sleep(0.015)
                    _put_clipboard_items([(fmt_ld, e_clip, max(8192, len(e_clip) + 128))])
                    _send_vk_chord([0x11, ord("V")])
                    prev_elem_w = max(1, int(e["w"]))
                    is_heavy = int(e["kind"]) in (14, 15, 16)
                    time.sleep(max(0.18, float(element_delay_sec) * 1.6) if is_heavy else max(0.095, float(element_delay_sec)))

                # 4. Return to col 0 and step straight onto Empty Anchor 1 header (y = net_max_y + 1)
                if idx < len(prepared) - 1:
                    for _ in range(col_steps_from_zero):
                        _send_vk_chord([0x25])  # VK_LEFT
                        time.sleep(0.015)
                    down_to_next = max(1, (net_max_y + 1 - cur_y) // 2)
                    for _ in range(down_to_next):
                        _send_vk_chord([0x28])  # VK_DOWN
                        time.sleep(0.018)
                    time.sleep(0.05)

                stream_trace.append(
                    {
                        "index": idx + 1,
                        "comment": net.get("comment", ""),
                        "mode": "element_by_element",
                        "elements": len(elem_clips),
                        "net_max_y": net_max_y,
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    }
                )

            if save_after:
                _send_vk_chord([0x11, ord("S")])
                time.sleep(0.15)
                saved = True
            if trigger_compile:
                _send_vk_chord([0x76])  # F7
                time.sleep(0.18)
                compiled = True
            pasted = True
        elif auto_paste and target_win is not None and stream_networks:
            # Pre-encode all individual networks BEFORE touching UI for minimum wall-clock latency
            per_net_payloads = [
                encode_ld_clipboard([net], system_axis=system_axis, max_cond_w=max_cond_w)
                for net in networks
            ]
            # Activate & maximize once upfront
            _activate_and_send_keys(target_win["hwnd"], [], maximize=maximize, settle_sec=0.05, final_wait_sec=0.08)
            view_rect = _find_active_mdi_view_rect(target_win["hwnd"])

            for idx, (net, net_payload) in enumerate(zip(networks, per_net_payloads)):
                t0 = time.perf_counter()
                click_xy = _select_next_anchor_header(view_rect, first_network=(idx == 0))
                _put_clipboard_items([(fmt_ld, net_payload, max(8192, len(net_payload) + 128))])
                _send_vk_chord([0x11, ord("V")])  # Ctrl+V
                time.sleep(max(0.14, float(network_delay_sec)))
                stream_trace.append(
                    {
                        "index": idx + 1,
                        "comment": net.get("comment", ""),
                        "bytes": len(net_payload),
                        "anchor_click_xy": list(click_xy),
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    }
                )

            if save_after:
                _send_vk_chord([0x11, ord("S")])  # Ctrl+S
                time.sleep(0.15)
                saved = True
            if trigger_compile:
                _send_vk_chord([0x76])  # F7
                time.sleep(0.18)
                compiled = True
            pasted = True
        else:
            _put_clipboard_items([(fmt_ld, payload, max(8192, len(payload) + 128))])
            if auto_paste and target_win is not None:
                chords = [[0x11, ord("V")]]  # Ctrl+V
                if save_after:
                    chords.append([0x11, ord("S")])
                if trigger_compile:
                    chords.append([0x76])  # F7
                _activate_and_send_keys(
                    target_win["hwnd"],
                    chords,
                    maximize=maximize,
                    settle_sec=0.18 if (trigger_compile or save_after) else 0.08,
                    final_wait_sec=0.12,
                )
                pasted = True
                saved = save_after
                compiled = trigger_compile
    finally:
        if auto_paste and restore_clipboard:
            restore_clipboard_text(saved_text)
            restored = True

    mode_name = "clipboard_only"
    if auto_paste:
        mode_name = "stream_elements" if stream_elements else ("stream_networks" if stream_networks else "auto_paste")
    return {
        "mode": mode_name,
        "maximized": maximize if auto_paste else False,
        "format": LD_CLIP_FORMAT_NAME,
        "bytes": len(payload),
        "networks": len(networks),
        "nodes": decoded["node_count"],
        "bbox": decoded["bbox"],
        "target_window": target_win,
        "pasted": pasted,
        "saved": saved,
        "triggered_compile": compiled,
        "clipboard_restored": restored,
        "stream_trace": stream_trace,
    }


def _find_owned_dialog(owner_hwnd: int, *, cls_contains: str = "#32770", title_contains: str = "", timeout_sec: float = 4.0) -> int:
    """Fast Win32 poller (10ms interval) for an AutoShop modal/popup window owned by owner_hwnd."""
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetWindow.restype = wintypes.HWND
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]

    deadline = time.perf_counter() + timeout_sec
    while time.perf_counter() < deadline:
        found = 0

        def cb(hw, _):
            nonlocal found
            if not user32.IsWindowVisible(hw):
                return True
            if int(user32.GetWindow(hw, 4) or 0) != owner_hwnd:  # GW_OWNER
                return True
            cbuf = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(hw, cbuf, 128)
            if cls_contains and cls_contains not in cbuf.value:
                return True
            tbuf = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hw, tbuf, 256)
            if title_contains and title_contains not in tbuf.value:
                return True
            found = int(hw)
            return False

        user32.EnumWindows(WNDENUMPROC(cb), 0)
        if found:
            return found
        time.sleep(0.015)
    raise TimeoutError(f"Timed out waiting for AutoShop dialog (cls={cls_contains!r}, title={title_contains!r})")


def _mouse_right_click_screen(screen_x: int, screen_y: int) -> None:
    _ensure_dpi_aware()
    user32 = ctypes.windll.user32
    user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    user32.SetCursorPos(int(screen_x), int(screen_y))

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", ctypes.c_long), ("dy", ctypes.c_long), ("mouseData", ctypes.c_uint),
            ("dwFlags", ctypes.c_uint), ("time", ctypes.c_uint), ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _IU(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("_pad", ctypes.c_byte * 32)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", ctypes.c_uint), ("union", _IU)]

    down = INPUT(type=0)
    down.union.mi = MOUSEINPUT(dwFlags=0x0008)  # MOUSEEVENTF_RIGHTDOWN
    up = INPUT(type=0)
    up.union.mi = MOUSEINPUT(dwFlags=0x0010)  # MOUSEEVENTF_RIGHTUP
    arr = (INPUT * 2)(down, up)
    user32.SendInput(2, arr, ctypes.sizeof(INPUT))


def import_gvt_csv_live(
    variables: list[dict[str, Any] | tuple[Any, ...]] | None = None,
    *,
    csv_path: Path | str | None = None,
    title_contains: str = "",
    maximize: bool = True,
    save_after: bool = True,
    check_comment: bool = True,
) -> dict[str, Any]:
    """Import a GBK CSV into the currently open AutoShop GVT tab via native '右键 -> 导入(M)' in ~1 second."""
    from ctypes import wintypes
    import tempfile

    t0 = time.perf_counter()
    if csv_path is None:
        if not variables:
            raise ValueError("Provide either variables or csv_path")
        tmp_csv = Path(tempfile.gettempdir()) / "autoshop_live_gvt_import.csv"
        export_gvt_csv(variables, tmp_csv, check_comment=check_comment)
        target_csv = tmp_csv
    else:
        target_csv = Path(csv_path).resolve()
        if variables:
            export_gvt_csv(variables, target_csv, check_comment=check_comment)
        elif not target_csv.is_file():
            raise FileNotFoundError(f"CSV file not found: {target_csv}")

    target_win = _select_target_autoshop(title_contains)
    main_hwnd = target_win["hwnd"]
    _activate_and_send_keys(main_hwnd, [], maximize=maximize, settle_sec=0.04, final_wait_sec=0.05)

    view_rect = _find_active_mdi_view_rect(main_hwnd)
    left, top, right, bottom = view_rect
    # Right-click Row 1/2 inside the GVT grid (cleanly below the column header bar)
    _mouse_right_click_screen(left + 240, top + 115)

    # Locate AutoShop's custom Afx popup menu and click '导入(M)' (ratio 0.665 down the menu)
    menu_hwnd = _find_owned_dialog(main_hwnd, cls_contains="Afx:", timeout_sec=3.0)
    user32 = ctypes.windll.user32
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetDlgItem.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetDlgItem.restype = wintypes.HWND
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.SendMessageW.restype = ctypes.c_ssize_t
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumChildWindows.argtypes = [wintypes.HWND, WNDENUMPROC, wintypes.LPARAM]
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]

    mrc = wintypes.RECT()
    user32.GetWindowRect(menu_hwnd, ctypes.byref(mrc))
    import_x = (mrc.left + mrc.right) // 2
    import_y = mrc.top + int((mrc.bottom - mrc.top) * 0.665)
    _mouse_click_screen(import_x, import_y)

    # 1. File Open dialog ('打开') -> set Edit text directly + click 打开(O) (id=1)
    open_dlg = _find_owned_dialog(main_hwnd, cls_contains="#32770", title_contains="打开", timeout_sec=4.0)
    edit_hwnd = 0

    def find_edit(ch, _):
        nonlocal edit_hwnd
        buf = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(ch, buf, 64)
        if buf.value == "Edit":
            edit_hwnd = int(ch)
            return False
        return True

    user32.EnumChildWindows(open_dlg, WNDENUMPROC(find_edit), 0)
    if not edit_hwnd:
        raise RuntimeError("Could not locate filename Edit control in AutoShop Open dialog")
    path_buf = ctypes.create_unicode_buffer(str(target_csv))
    user32.SendMessageW(edit_hwnd, 0x000C, 0, ctypes.addressof(path_buf))  # WM_SETTEXT
    btn_open = user32.GetDlgItem(open_dlg, 1)
    user32.PostMessageW(btn_open, 0x00F5, 0, 0)  # BM_CLICK

    # 2. Overwrite confirmation dialog ('AutoShop', Button id=6 '是(Y)')
    confirm_dlg = _find_owned_dialog(main_hwnd, cls_contains="#32770", title_contains="AutoShop", timeout_sec=4.0)
    btn_yes = user32.GetDlgItem(confirm_dlg, 6)
    if btn_yes:
        user32.PostMessageW(btn_yes, 0x00F5, 0, 0)  # BM_CLICK '是(Y)'
        # Wait for confirm_dlg to close before polling success popup
        for _ in range(100):
            if not user32.IsWindowVisible(confirm_dlg):
                break
            time.sleep(0.015)

    # 3. Completion popup ('导入数据成功！', Button id=2 '确定')
    done_dlg = _find_owned_dialog(main_hwnd, cls_contains="#32770", title_contains="AutoShop", timeout_sec=5.0)
    btn_ok = user32.GetDlgItem(done_dlg, 2) or user32.GetDlgItem(done_dlg, 1)
    if btn_ok:
        user32.PostMessageW(btn_ok, 0x00F5, 0, 0)
        for _ in range(100):
            if not user32.IsWindowVisible(done_dlg):
                break
            time.sleep(0.015)

    if save_after:
        time.sleep(0.05)
        _send_vk_chord([0x11, ord("S")])
        time.sleep(0.10)

    return {
        "mode": "native_csv_import",
        "csv_path": str(target_csv),
        "rows": len(variables) if variables else None,
        "target_window": target_win,
        "saved": save_after,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }


def live_paste_gvt(
    variables: list[dict[str, Any] | tuple[Any, ...]],
    *,
    auto_paste: bool = True,
    maximize: bool = True,
    title_contains: str = "",
    trigger_compile: bool = False,
    restore_clipboard: bool = True,
    check_comment: bool = True,
) -> dict[str, Any]:
    """Encode variable rows into 'H530 UDV Clip Format' and (Mode 2 default) auto-paste into maximized AutoShop GVT."""
    payload, tsv = encode_gvt_clipboard(variables, check_comment=check_comment)
    user32, _ = _win32_handles()
    fmt_udv = user32.RegisterClipboardFormatW(GVT_CLIP_FORMAT_NAME)

    target_win = _select_target_autoshop(title_contains) if auto_paste else None
    saved_text = snapshot_clipboard_text() if (auto_paste and restore_clipboard) else None

    tsv_bytes = (tsv + "\x00").encode("utf-16le")
    _put_clipboard_items(
        [
            (fmt_udv, payload, max(8192, len(payload) + 128)),
            (CF_UNICODETEXT, tsv_bytes, len(tsv_bytes)),
        ]
    )
    pasted = False
    compiled = False
    restored = False
    try:
        if auto_paste and target_win is not None:
            chords = [[0x11, ord("V")]]
            if trigger_compile:
                chords.append([0x76])
            _activate_and_send_keys(
                target_win["hwnd"],
                chords,
                maximize=maximize,
                settle_sec=0.18 if trigger_compile else 0.08,
                final_wait_sec=0.12,
            )
            pasted = True
            compiled = trigger_compile
    finally:
        if auto_paste and restore_clipboard:
            restore_clipboard_text(saved_text)
            restored = True

    return {
        "mode": "auto_paste" if auto_paste else "clipboard_only",
        "maximized": maximize if auto_paste else False,
        "format": GVT_CLIP_FORMAT_NAME,
        "bytes": len(payload),
        "rows": len(variables),
        "target_window": target_win,
        "pasted": pasted,
        "triggered_compile": compiled,
        "clipboard_restored": restored,
    }


def read_autoshop_clipboard() -> dict[str, Any]:
    """Inspect and decode any AutoShop native data currently on the Windows clipboard."""
    user32, kernel32 = _win32_handles()
    fmt_ld = user32.RegisterClipboardFormatW(LD_CLIP_FORMAT_NAME)
    fmt_udv = user32.RegisterClipboardFormatW(GVT_CLIP_FORMAT_NAME)

    _open_clipboard_retry(user32)
    try:
        def read_raw(fid: int) -> bytes | None:
            if not user32.IsClipboardFormatAvailable(fid):
                return None
            h = user32.GetClipboardData(fid)
            if not h:
                return None
            sz = kernel32.GlobalSize(h)
            ptr = kernel32.GlobalLock(h)
            if not ptr or not sz:
                return None
            try:
                return ctypes.string_at(ptr, sz)
            finally:
                kernel32.GlobalUnlock(h)

        ld_raw = read_raw(fmt_ld)
        if ld_raw:
            return decode_ld_clipboard(ld_raw)
        udv_raw = read_raw(fmt_udv)
        if udv_raw:
            return {"format": GVT_CLIP_FORMAT_NAME, "rows": decode_gvt_clipboard(udv_raw)}
        txt_raw = read_raw(CF_UNICODETEXT)
        if txt_raw:
            return {"format": "CF_UNICODETEXT", "text": txt_raw.decode("utf-16le", errors="ignore").split("\x00", 1)[0]}
        return {"format": None, "empty": True}
    finally:
        user32.CloseClipboard()
