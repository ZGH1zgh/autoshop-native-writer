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


def live_paste_ladder(
    networks: list[dict],
    *,
    auto_paste: bool = True,
    maximize: bool = True,
    title_contains: str = "",
    trigger_compile: bool = False,
    restore_clipboard: bool = True,
    system_axis: str = "Axis_0",
    max_cond_w: int = 18,
) -> dict[str, Any]:
    """Encode ladder networks into 'LD Clip Format V3' and (Mode 2 default) auto-paste into maximized AutoShop."""
    payload = encode_ld_clipboard(networks, system_axis=system_axis, max_cond_w=max_cond_w)
    decoded = decode_ld_clipboard(payload)
    user32, _ = _win32_handles()
    fmt_ld = user32.RegisterClipboardFormatW(LD_CLIP_FORMAT_NAME)

    target_win = _select_target_autoshop(title_contains) if auto_paste else None
    saved_text = snapshot_clipboard_text() if (auto_paste and restore_clipboard) else None

    _put_clipboard_items([(fmt_ld, payload, max(8192, len(payload) + 128))])
    pasted = False
    compiled = False
    restored = False
    try:
        if auto_paste and target_win is not None:
            chords = [[0x11, ord("V")]]  # Ctrl+V
            if trigger_compile:
                chords.append([0x76])  # F7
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
        "format": LD_CLIP_FORMAT_NAME,
        "bytes": len(payload),
        "networks": len(networks),
        "nodes": decoded["node_count"],
        "bbox": decoded["bbox"],
        "target_window": target_win,
        "pasted": pasted,
        "triggered_compile": compiled,
        "clipboard_restored": restored,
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
