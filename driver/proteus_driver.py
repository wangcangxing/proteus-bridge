"""proteus-bridge automation driver for Proteus 8.11 (Windows).

Mechanics (verified on Proteus 8.11 SP0, Build 30052):
  * every run copies the project into a private work directory first;
  * Proteus is started as its own hidden process on a dedicated Win32 desktop,
    so the user's desktop, focus and the user's own Proteus session are untouched;
  * commands are native menu command ids sent with PostMessage(WM_COMMAND);
    no mouse/keyboard injection is used anywhere;
  * the netlist is exported through "Tool > Netlist Compiler" and its SDF file.

Usage:
  python proteus_driver.py auto <project.pdsprj> [--seconds N] [--netlist out.sdf]
                               [--workdir DIR] [--exe PATH]

Prints one JSON object on stdout. Exit code 0 on success, 1 on failure.
Windows + Python 3.10+, standard library only.
"""
import argparse
import ctypes as c
from ctypes import wintypes as w
import json
import os
import re
import shutil
import struct
import sys
import tempfile
import threading
import time
import traceback
import uuid
import zlib
from pathlib import Path

DEFAULT_EXE = r"E:\qrs\software\Proteus 8 Professional\BIN\PDS.EXE"
DESKTOP_ALL_ACCESS = 0x000F01FF
STARTF_USESHOWWINDOW = 1
SW_HIDE = 0
SW_SHOWNOACTIVATE = 8
WM_COMMAND = 0x0111
BM_CLICK = 0x00F5
WM_CLOSE = 0x0010

# Netlist Compiler dialog control ids (stable across locales of this build).
NL_SCOPE_VIEWER = 512
NL_SCOPE_FILE = 513
NL_MODE_DIGITAL = 1025
NL_OUTPUT_WHOLE_DESIGN = 1537
NL_DETAIL_FLATTEN = 2049
NL_FORMAT_SDF = 2560
NL_BUTTON_OK = 1

if sys.platform != "win32":
    raise SystemExit(json.dumps({"ok": False, "error": "proteus_driver requires Windows"}))

user32 = c.WinDLL("user32", use_last_error=True)
kernel32 = c.WinDLL("kernel32", use_last_error=True)

user32.CreateDesktopW.argtypes = (w.LPCWSTR, w.LPCWSTR, c.c_void_p, w.DWORD, w.DWORD, c.c_void_p)
user32.CreateDesktopW.restype = w.HANDLE
user32.SetThreadDesktop.argtypes = (w.HANDLE,)
user32.SetThreadDesktop.restype = w.BOOL
user32.CloseDesktop.argtypes = (w.HANDLE,)
user32.GetWindowTextW.argtypes = (w.HWND, w.LPWSTR, c.c_int)
user32.GetWindowTextLengthW.argtypes = (w.HWND,)
user32.GetClassNameW.argtypes = (w.HWND, w.LPWSTR, c.c_int)
user32.GetWindowThreadProcessId.argtypes = (w.HWND, c.POINTER(w.DWORD))
user32.IsWindowVisible.argtypes = (w.HWND,)
user32.IsWindowEnabled.argtypes = (w.HWND,)
user32.GetMenu.argtypes = (w.HWND,)
user32.GetMenu.restype = w.HMENU
user32.PostMessageW.argtypes = (w.HWND, w.UINT, w.WPARAM, w.LPARAM)
user32.SendMessageTimeoutW.argtypes = (w.HWND, w.UINT, w.WPARAM, w.LPARAM, w.UINT, w.UINT, c.POINTER(c.c_size_t))
user32.SendMessageTimeoutW.restype = w.LPARAM
user32.EnumChildWindows.argtypes = (w.HWND, c.c_void_p, w.LPARAM)
user32.GetDlgCtrlID.argtypes = (w.HWND,)
user32.GetMenuStringW.argtypes = (w.HMENU, w.UINT, w.LPWSTR, c.c_int, w.UINT)
user32.GetSubMenu.argtypes = (w.HMENU, c.c_int)
user32.GetSubMenu.restype = w.HMENU
user32.GetMenuItemCount.argtypes = (w.HMENU,)
user32.GetMenuItemID.argtypes = (w.HMENU, c.c_int)
user32.GetMenuItemID.restype = w.UINT
user32.GetMenuState.argtypes = (w.HMENU, w.UINT, w.UINT)
user32.GetMenuState.restype = w.UINT
CALLBACK = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
user32.EnumWindows.argtypes = (CALLBACK, w.LPARAM)

kernel32.CreateProcessW.restype = w.BOOL
kernel32.WaitForSingleObject.argtypes = (w.HANDLE, w.DWORD)
kernel32.GetExitCodeProcess.argtypes = (w.HANDLE, c.POINTER(w.DWORD))
kernel32.TerminateProcess.argtypes = (w.HANDLE, w.UINT)
kernel32.CloseHandle.argtypes = (w.HANDLE,)
kernel32.OpenProcess.argtypes = (w.DWORD, w.BOOL, w.DWORD)
kernel32.OpenProcess.restype = w.HANDLE
kernel32.VirtualAllocEx.argtypes = (w.HANDLE, c.c_void_p, c.c_size_t, w.DWORD, w.DWORD)
kernel32.VirtualAllocEx.restype = c.c_void_p
kernel32.VirtualFreeEx.argtypes = (w.HANDLE, c.c_void_p, c.c_size_t, w.DWORD)
kernel32.WriteProcessMemory.argtypes = (w.HANDLE, c.c_void_p, c.c_void_p, c.c_size_t, c.POINTER(c.c_size_t))
kernel32.ReadProcessMemory.argtypes = (w.HANDLE, c.c_void_p, c.c_void_p, c.c_size_t, c.POINTER(c.c_size_t))
user32.GetParent.argtypes = (w.HWND,)
user32.GetParent.restype = w.HWND
user32.ShowWindow.argtypes = (w.HWND, c.c_int)
user32.GetWindowRect.argtypes = (w.HWND, c.POINTER(w.RECT))
user32.GetWindowDC.argtypes = (w.HWND,)
user32.GetWindowDC.restype = w.HDC
user32.ReleaseDC.argtypes = (w.HWND, w.HDC)
user32.PrintWindow.argtypes = (w.HWND, w.HDC, w.UINT)
user32.RedrawWindow.argtypes = (w.HWND, c.c_void_p, c.c_void_p, w.UINT)
user32.GetClientRect.argtypes = (w.HWND, c.POINTER(w.RECT))

gdi32 = c.WinDLL("gdi32", use_last_error=True)
gdi32.CreateCompatibleDC.argtypes = (w.HDC,)
gdi32.CreateCompatibleDC.restype = w.HDC
gdi32.CreateDIBSection.argtypes = (w.HDC, c.c_void_p, w.UINT, c.POINTER(c.c_void_p), w.HANDLE, w.DWORD)
gdi32.CreateDIBSection.restype = w.HANDLE
gdi32.SelectObject.argtypes = (w.HDC, w.HANDLE)
gdi32.SelectObject.restype = w.HANDLE
gdi32.DeleteObject.argtypes = (w.HANDLE,)
gdi32.DeleteDC.argtypes = (w.HDC,)
gdi32.BitBlt.argtypes = (w.HDC, c.c_int, c.c_int, c.c_int, c.c_int, w.HDC, c.c_int, c.c_int, w.DWORD)


class BITMAPINFOHEADER(c.Structure):
    _fields_ = [("biSize", w.DWORD), ("biWidth", w.LONG), ("biHeight", w.LONG), ("biPlanes", w.WORD),
                ("biBitCount", w.WORD), ("biCompression", w.DWORD), ("biSizeImage", w.DWORD),
                ("biXPelsPerMeter", w.LONG), ("biYPelsPerMeter", w.LONG), ("biClrUsed", w.DWORD),
                ("biClrImportant", w.DWORD)]


class BITMAPINFO(c.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", w.DWORD * 3)]


gdi32.CreateDIBSection.argtypes = (w.HDC, c.POINTER(BITMAPINFO), w.UINT, c.POINTER(c.c_void_p), w.HANDLE, w.DWORD)


class STARTUPINFOW(c.Structure):
    _fields_ = [("cb", w.DWORD), ("lpReserved", w.LPWSTR), ("lpDesktop", w.LPWSTR), ("lpTitle", w.LPWSTR),
                ("dwX", w.DWORD), ("dwY", w.DWORD), ("dwXSize", w.DWORD), ("dwYSize", w.DWORD),
                ("dwXCountChars", w.DWORD), ("dwYCountChars", w.DWORD), ("dwFillAttribute", w.DWORD),
                ("dwFlags", w.DWORD), ("wShowWindow", w.WORD), ("cbReserved2", w.WORD),
                ("lpReserved2", c.POINTER(w.BYTE)), ("hStdInput", w.HANDLE), ("hStdOutput", w.HANDLE),
                ("hStdError", w.HANDLE)]


class PROCESS_INFORMATION(c.Structure):
    _fields_ = [("hProcess", w.HANDLE), ("hThread", w.HANDLE), ("dwProcessId", w.DWORD), ("dwThreadId", w.DWORD)]


class DriverError(RuntimeError):
    pass


def _wtext(hwnd):
    n = user32.GetWindowTextLengthW(hwnd) + 2
    buf = c.create_unicode_buffer(n)
    user32.GetWindowTextW(hwnd, buf, n)
    return buf.value


def _wcls(hwnd):
    buf = c.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def _children(hwnd):
    out = []

    @CALLBACK
    def cb(h, _):
        out.append({"hwnd": h, "cls": _wcls(h), "text": _wtext(h), "cid": user32.GetDlgCtrlID(h),
                    "visible": bool(user32.IsWindowVisible(h)), "enabled": bool(user32.IsWindowEnabled(h))})
        return True
    user32.EnumChildWindows(hwnd, cb, 0)
    return out


def _menu_entries(menu, prefix=""):
    rows = []
    for i in range(user32.GetMenuItemCount(menu)):
        buf = c.create_unicode_buffer(512)
        user32.GetMenuStringW(menu, i, buf, 512, 0x400)
        label = buf.value.replace("&", "").split("\t")[0].strip()
        if not label:
            continue
        path = f"{prefix}/{label}" if prefix else label
        sub = user32.GetSubMenu(menu, i)
        if sub:
            rows.extend(_menu_entries(sub, path))
        else:
            state = user32.GetMenuState(menu, i, 0x400)
            rows.append({"path": path, "command_id": user32.GetMenuItemID(menu, i), "enabled": not bool(state & 3)})
    return rows


def _set_text(hwnd, text):
    buf = c.create_unicode_buffer(str(text))
    result = c.c_size_t()
    ok = user32.SendMessageTimeoutW(hwnd, 0x000C, 0, c.addressof(buf), 2, 3000, c.byref(result))
    if not ok:
        raise DriverError("WM_SETTEXT failed on native Edit control")


LVM_GETITEMCOUNT = 0x1004
LVM_GETITEMTEXTW = 0x1073


def _send_timeout(hwnd, msg, wp=0, lp=0, timeout_ms=2000):
    result = c.c_size_t()
    ok = user32.SendMessageTimeoutW(hwnd, msg, wp, lp, 2, timeout_ms, c.byref(result))
    return int(result.value) if ok else None


def _find_log_listview(main):
    """The 8.11 Simulation Log is LX_APPLN_DClkNoDC > SysListView32."""
    found = []

    @CALLBACK
    def cb(h, _):
        if _wcls(h) == "SysListView32":
            parent = user32.GetParent(h)
            if parent and _wtext(parent).strip().lower() == "simulation log":
                found.append(h)
        return True
    user32.EnumChildWindows(main, cb, 0)
    return found[0] if found else None


def _read_listview_text(pid, hlist, max_items=500):
    count = _send_timeout(hlist, LVM_GETITEMCOUNT)
    if count is None:
        raise DriverError("LVM_GETITEMCOUNT timed out")
    items = []
    if count == 0:
        return items
    h = kernel32.OpenProcess(0x0438, False, pid)  # QUERY_INFORMATION|VM_OPERATION|VM_READ|VM_WRITE
    if not h:
        raise DriverError(f"OpenProcess for log read failed: {c.get_last_error()}")
    remote = kernel32.VirtualAllocEx(h, None, 0x4000, 0x3000, 4)
    if not remote:
        kernel32.CloseHandle(h)
        raise DriverError(f"VirtualAllocEx failed: {c.get_last_error()}")
    lvi_addr, buf_addr = remote, remote + 0x100
    wrote, got = c.c_size_t(), c.c_size_t()
    try:
        for idx in range(min(count, max_items)):
            # PDS.EXE is 32-bit: LVITEMW as mask,iItem,iSubItem,iState,iStateMask,pszText,cchTextMax,iImage,lParam,iIndent
            pack = struct.pack("<IIIIIIIIII", 1, idx, 0, 0, 0, buf_addr, 1024, 0, 0, 0)
            kernel32.WriteProcessMemory(h, lvi_addr, pack, len(pack), c.byref(wrote))
            kernel32.WriteProcessMemory(h, buf_addr, c.create_string_buffer(2048), 2048, c.byref(wrote))
            _send_timeout(hlist, LVM_GETITEMTEXTW, idx, lvi_addr)
            raw = c.create_string_buffer(2048)
            kernel32.ReadProcessMemory(h, buf_addr, raw, 2048, c.byref(got))
            items.append(raw.raw.decode("utf-16le", errors="ignore").split("\x00", 1)[0].strip())
    finally:
        kernel32.VirtualFreeEx(h, remote, 0, 0x8000)
        kernel32.CloseHandle(h)
    return items


def _png_chunk(tag, data):
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)


def _bgra_to_png(raw, width, height):
    stride = width * 4
    rows = bytearray()
    for y in range(height):
        row = raw[y * stride:(y + 1) * stride]
        rgb = bytearray(width * 3)
        rgb[0::3] = row[2::4]
        rgb[1::3] = row[1::4]
        rgb[2::3] = row[0::4]
        rows.append(0)
        rows += rgb
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr)
            + _png_chunk(b"IDAT", zlib.compress(bytes(rows), 6)) + _png_chunk(b"IEND", b""))


def _capture_window_png(hwnd, path):
    """PrintWindow the main window (shown on the isolated desktop only) and write a PNG."""
    user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
    user32.RedrawWindow(hwnd, None, None, 0x0001 | 0x0080 | 0x0100 | 0x0400)
    time.sleep(0.7)
    rect = w.RECT()
    if not user32.GetWindowRect(hwnd, c.byref(rect)):
        raise DriverError("GetWindowRect failed")
    width, height = rect.right - rect.left, rect.bottom - rect.top
    if width <= 0 or height <= 0:
        raise DriverError("Proteus main window has no size")
    hdc = user32.GetWindowDC(hwnd)
    mem = gdi32.CreateCompatibleDC(hdc)
    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = c.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = width
    bmi.bmiHeader.biHeight = -height
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = 0
    bits = c.c_void_p()
    hbmp = gdi32.CreateDIBSection(mem, c.byref(bmi), 0, c.byref(bits), None, 0)
    if not hbmp:
        gdi32.DeleteDC(mem)
        user32.ReleaseDC(hwnd, hdc)
        raise DriverError(f"CreateDIBSection failed: {c.get_last_error()}")
    old = gdi32.SelectObject(mem, hbmp)
    try:
        ok = bool(user32.PrintWindow(hwnd, mem, 2))
        if not ok:
            gdi32.BitBlt(mem, 0, 0, width, height, hdc, 0, 0, 0x00CC0020)
        raw = c.string_at(bits.value, width * height * 4)
    finally:
        gdi32.SelectObject(mem, old)
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(mem)
        user32.ReleaseDC(hwnd, hdc)
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(_bgra_to_png(raw, width, height))
    return {"path": str(destination.resolve()), "bytes": destination.stat().st_size, "width": width, "height": height,
            "note": "isolated desktop: window chrome is captured; the schematic canvas is usually blank"}


def _count_sdf(text):
    """Return (parts, nets) from an ISIS SDF netlist; raise on malformed tables."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    parts = nets = None
    for i, line in enumerate(lines):
        if line.startswith("*PARTLIST,"):
            n = int(line.split(",")[1].strip() or 0)
            if parts is not None or i + 1 + n > len(lines):
                raise DriverError("SDF: malformed *PARTLIST table")
            parts = n
        elif line.startswith("*NETLIST,"):
            n = int(line.split(",")[1].strip() or 0)
            if nets is not None or i + 1 + n > len(lines):
                raise DriverError("SDF: malformed *NETLIST table")
            nets = n
    if parts is None or nets is None:
        raise DriverError("SDF: missing *PARTLIST or *NETLIST table")
    return parts, nets


class IsolatedProteus:
    """One private Proteus process on its own hidden desktop."""

    def __init__(self, copy_path, exe_path, desktop_name):
        self.copy = Path(copy_path)
        self.exe = Path(exe_path)
        self.desktop_name = desktop_name
        self.desktop = None
        self.pi = None
        self.pid = None
        self.main = None
        self.commands = {}
        self.last_exit_code = None

    # -- lifecycle ---------------------------------------------------------
    def launch(self, timeout=45):
        if not self.exe.is_file():
            raise DriverError(f"Proteus executable not found: {self.exe}")
        self.desktop = user32.CreateDesktopW(self.desktop_name, None, None, 0, DESKTOP_ALL_ACCESS, None)
        if not self.desktop:
            raise DriverError(f"CreateDesktopW failed: {c.get_last_error()}")
        if not user32.SetThreadDesktop(self.desktop):
            raise DriverError(f"SetThreadDesktop failed: {c.get_last_error()}")
        si = STARTUPINFOW()
        si.cb = c.sizeof(STARTUPINFOW)
        si.lpDesktop = self.desktop_name
        si.dwFlags = STARTF_USESHOWWINDOW
        si.wShowWindow = SW_HIDE
        self.pi = PROCESS_INFORMATION()
        cmdline = c.create_unicode_buffer(f'"{self.exe}" "{self.copy}"')
        if not kernel32.CreateProcessW(str(self.exe), cmdline, None, None, False, 0x00000010, None,
                                       str(self.copy.parent), c.byref(si), c.byref(self.pi)):
            raise DriverError(f"CreateProcessW failed: {c.get_last_error()}")
        self.pid = self.pi.dwProcessId
        self._wait_main(timeout)
        self._wait_menus(timeout=25)

    def alive(self):
        return self.pi is not None and kernel32.WaitForSingleObject(self.pi.hProcess, 0) == 0x102

    def exit_code(self):
        code = w.DWORD()
        kernel32.GetExitCodeProcess(self.pi.hProcess, c.byref(code))
        return code.value

    def close(self, timeout=20):
        warnings = []
        try:
            if self.alive():
                self._post_path("File/Exit Application")
                end = time.monotonic() + timeout
                handled = set()
                while time.monotonic() < end and self.alive():
                    for row in self._top_windows():
                        if row["cls"] != "#32770" or not row["visible"] or row["hwnd"] in handled:
                            continue
                        for k in _children(row["hwnd"]):
                            # "Save changes to current project?" (e.g. after ADI) -> No: the work-dir copy is disposable.
                            if k["cls"] == "Button" and (k["cid"] == 209 or re.fullmatch(r"&?no|&?否(&n)?", k["text"].strip(), re.I)):
                                user32.PostMessageW(k["hwnd"], BM_CLICK, 0, 0)
                                handled.add(row["hwnd"])
                                break
                    time.sleep(0.25)
                if self.alive() and not self._wait_exit(2):
                    for row in self._top_windows():
                        if row["cls"] == "#32770" and row["visible"]:
                            user32.PostMessageW(row["hwnd"], WM_CLOSE, 0, 0)
                    if not self._wait_exit(4):
                        user32.PostMessageW(self.main, WM_CLOSE, 0, 0)
                        if not self._wait_exit(5):
                            kernel32.TerminateProcess(self.pi.hProcess, 1)
                            self._wait_exit(5)
                            warnings.append("Proteus did not exit gracefully; terminated")
        except Exception as exc:  # cleanup must never raise over the primary result
            warnings.append(f"close: {type(exc).__name__}: {exc}")
        finally:
            if self.pi is not None:
                if not self.alive():
                    self.last_exit_code = self.exit_code()
                kernel32.CloseHandle(self.pi.hThread)
                kernel32.CloseHandle(self.pi.hProcess)
                self.pi = None
            if self.desktop is not None:
                user32.CloseDesktop(self.desktop)
                self.desktop = None
        return warnings

    # -- windows / menus ---------------------------------------------------
    def _top_windows(self):
        out = []

        @CALLBACK
        def cb(h, _):
            owner = w.DWORD()
            user32.GetWindowThreadProcessId(h, c.byref(owner))
            if owner.value == self.pid:
                out.append({"hwnd": h, "cls": _wcls(h), "title": _wtext(h),
                            "visible": bool(user32.IsWindowVisible(h))})
            return True
        user32.EnumWindows(cb, 0)
        return out

    def _wait_main(self, timeout):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if not self.alive():
                raise DriverError(f"Proteus exited early with code {self.exit_code()}")
            for row in self._top_windows():
                if row["title"].startswith(self.copy.stem + " - ") and user32.GetMenu(row["hwnd"]):
                    self.main = row["hwnd"]
                    return
            time.sleep(0.4)
        raise DriverError(f"Proteus project window did not appear within {timeout}s")

    def menus(self):
        return _menu_entries(user32.GetMenu(self.main))

    def _wait_menus(self, timeout=25):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if not self.alive():
                raise DriverError(f"Proteus exited while loading project (code {self.exit_code()})")
            entries = self.menus()
            if any(e["path"] == "Debug/Run Simulation" for e in entries):
                for key in ("Debug/Run Simulation", "Debug/Stop VSM Debugging", "Debug/Pause VSM Debugging",
                            "Tool/Netlist Compiler", "File/Exit Application"):
                    hit = [e for e in entries if e["path"] == key]
                    if hit:
                        self.commands[key] = hit[0]["command_id"]
                self.commands["menu_count"] = len(entries)
                return
            time.sleep(0.4)
        raise DriverError("Debug menu never appeared (project still loading?)")

    def _post_path(self, path):
        hit = [e for e in self.menus() if e["path"] == path]
        if len(hit) != 1 or not hit[0]["enabled"]:
            raise DriverError(f"menu missing, ambiguous or disabled: {path}")
        if not user32.PostMessageW(self.main, WM_COMMAND, hit[0]["command_id"], 0):
            raise DriverError(f"PostMessage WM_COMMAND failed for {path}")

    def _menu_enabled(self, path):
        hit = [e for e in self.menus() if e["path"] == path]
        return bool(hit and hit[0]["enabled"])

    def _wait_menu(self, path, enabled, timeout):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if not self.alive():
                raise DriverError(f"Proteus exited (code {self.exit_code()})")
            if self._menu_enabled(path) == enabled:
                return True
            time.sleep(0.2)
        return False

    def _wait_exit(self, timeout):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if not self.alive():
                return True
            time.sleep(0.3)
        return not self.alive()

    def _wait_window(self, predicate, timeout, desc):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if not self.alive():
                raise DriverError(f"Proteus exited (code {self.exit_code()}) while waiting for {desc}")
            for row in self._top_windows():
                if predicate(row):
                    return row
            time.sleep(0.25)
        raise DriverError(f"timeout waiting for {desc}")

    # -- operations --------------------------------------------------------
    def start_simulation(self, timeout=15):
        self._post_path("Debug/Run Simulation")
        if not self._wait_menu("Debug/Stop VSM Debugging", True, timeout):
            raise DriverError("simulation did not start (Stop menu never enabled)")

    def stop_simulation(self, timeout=15):
        if not self._menu_enabled("Debug/Stop VSM Debugging"):
            return False
        self._post_path("Debug/Stop VSM Debugging")
        self._wait_menu("Debug/Run Simulation", True, timeout)
        return True

    def apply_adi(self, ref, properties, timeout=15):
        """Set device properties via Tool > ASCII Data Import Tool on the project copy."""
        if not re.fullmatch(r"[A-Za-z0-9_:+.\-]+", ref or ""):
            raise DriverError(f"invalid MCU reference: {ref!r}")
        lines = [f'IF REF="{ref}"']
        for key, value in properties.items():
            if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", key):
                raise DriverError(f"invalid ADI property name: {key!r}")
            value = str(value)
            if any(ch in value for ch in '\r\n"\x00'):
                raise DriverError(f"invalid characters in ADI value for {key}")
            try:
                value.encode("ascii")
            except UnicodeEncodeError:
                raise DriverError(f"non-ASCII ADI value for {key} is not supported")
            lines.append(f' {key}="{value}"')
        lines.append("END")
        adi_path = self.copy.parent / f"pb-{uuid.uuid4().hex[:8]}.adi"
        adi_path.write_text("\n".join(lines) + "\n", encoding="ascii")
        try:
            self._post_path("Tool/ASCII Data Import Tool")
            dialog = self._wait_window(
                lambda r: r["cls"] == "#32770" and any(
                    k["cls"] == "Edit" and k["cid"] == 1148 for k in _children(r["hwnd"])),
                timeout, "ASCII Data Import dialog")
            time.sleep(0.25)
            kids = _children(dialog["hwnd"])
            edit = [k for k in kids if k["cls"] == "Edit" and k["cid"] == 1148][0]
            _set_text(edit["hwnd"], str(adi_path))
            time.sleep(0.25)
            ok_btn = [k for k in kids if k["cls"] == "Button" and k["cid"] == 1]
            if not ok_btn:
                raise DriverError("ASCII Data Import dialog has no OK button (cid 1)")
            user32.PostMessageW(ok_btn[0]["hwnd"], BM_CLICK, 0, 0)
            end = time.monotonic() + timeout
            closed = False
            while time.monotonic() < end:
                rows = self._top_windows()
                if not any(r["hwnd"] == dialog["hwnd"] for r in rows):
                    closed = True
                    break
                for r in rows:
                    if r["cls"] == "#32770" and r["hwnd"] != dialog["hwnd"] and r["visible"]:
                        kids2 = _children(r["hwnd"])
                        texts = " | ".join(k["text"] for k in kids2 if k["text"])[:300]
                        if texts:
                            for k in kids2:
                                if k["cls"] == "Button" and k["cid"] in (1, 2):
                                    user32.PostMessageW(k["hwnd"], BM_CLICK, 0, 0)
                                    break
                            raise DriverError(f"Proteus rejected ADI import: {texts}")
                time.sleep(0.25)
            if not closed:
                raise DriverError("ASCII Data Import dialog did not close")
            time.sleep(0.5)
        finally:
            try:
                adi_path.unlink()
            except OSError:
                pass
        return {"ref": ref, "properties": dict(properties)}

    def read_log(self, max_items=500):
        hlist = _find_log_listview(self.main)
        if not hlist:
            raise DriverError("Simulation Log window is not open (start the simulation first)")
        return _read_listview_text(self.pid, hlist, max_items)

    def screenshot(self, out_path):
        return _capture_window_png(self.main, out_path)

    def export_netlist(self, destination, timeout=40):
        """Compile the logical netlist straight to a file (Scope: File(s)).

        Using the ``File(s)`` scope makes Proteus write the SDF file directly
        from the compiler instead of saving the custom-drawn NETLIST viewer
        window. The viewer Save As path was observed to intermittently write
        an uninitialised buffer (a 430-byte garbage ``.TXT``) on very small
        circuits; the direct file path is deterministic and has no render race.
        """
        destination = Path(destination).resolve()
        if destination.exists():
            raise DriverError(f"destination already exists: {destination}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        self._post_path("Tool/Netlist Compiler")
        dialog = self._wait_window(
            lambda r: r["cls"] == "#32770" and any(k["cid"] == NL_FORMAT_SDF for k in _children(r["hwnd"])),
            timeout, "Netlist Compiler dialog")
        by_cid = {k["cid"]: k for k in _children(dialog["hwnd"])}
        for cid in (NL_SCOPE_FILE, NL_MODE_DIGITAL, NL_OUTPUT_WHOLE_DESIGN, NL_DETAIL_FLATTEN, NL_FORMAT_SDF):
            if cid not in by_cid:
                raise DriverError(f"Netlist Compiler dialog missing control id {cid}")
            user32.PostMessageW(by_cid[cid]["hwnd"], BM_CLICK, 0, 0)
            time.sleep(0.15)
        if NL_BUTTON_OK not in by_cid:
            raise DriverError("Netlist Compiler OK button missing")
        user32.PostMessageW(by_cid[NL_BUTTON_OK]["hwnd"], BM_CLICK, 0, 0)
        file_dialog = self._wait_window(
            lambda r: r["cls"] == "#32770" and any(k["cls"] == "Edit" and k["cid"] == 1148 for k in _children(r["hwnd"])),
            timeout, "Compile Netlist file dialog")
        time.sleep(0.25)
        edit = [k for k in _children(file_dialog["hwnd"]) if k["cls"] == "Edit" and k["cid"] == 1148][0]
        requested = destination.with_suffix("") if destination.suffix.lower() == ".sdf" else destination
        _set_text(edit["hwnd"], str(requested))
        time.sleep(0.3)
        ok_btn = [k for k in _children(file_dialog["hwnd"]) if k["cls"] == "Button" and k["cid"] == 1]
        if not ok_btn:
            raise DriverError("Compile Netlist file dialog has no Save button (cid 1)")
        user32.PostMessageW(ok_btn[0]["hwnd"], BM_CLICK, 0, 0)
        candidates = (Path(str(requested) + ".SDF"), Path(str(requested) + ".sdf"),
                      Path(str(requested) + ".TXT"), requested, destination)
        end = time.monotonic() + timeout
        produced = None
        text = ""
        next_retry = time.monotonic() + 5.0
        while time.monotonic() < end:
            for cand in candidates:
                if cand.exists() and cand.stat().st_size > 0:
                    payload = cand.read_bytes()
                    if payload.startswith(b"ISIS SCHEMATIC DESCRIPTION FORMAT"):
                        produced = cand
                        text = payload.decode("cp1252", errors="replace")
                        break
            if produced:
                break
            if time.monotonic() >= next_retry:
                # The save dialog may still be open (first click raced the dialog setup);
                # re-submit once, or surface any error message box.
                dialogs = [r for r in self._top_windows() if r["cls"] == "#32770" and r["visible"]]
                for dlg in dialogs:
                    kids = _children(dlg["hwnd"])
                    edits = [k for k in kids if k["cls"] == "Edit" and k["cid"] == 1148]
                    if edits:
                        _set_text(edits[0]["hwnd"], str(requested))
                        time.sleep(0.2)
                        ok = [k for k in kids if k["cls"] == "Button" and k["cid"] == 1]
                        if ok:
                            user32.PostMessageW(ok[0]["hwnd"], BM_CLICK, 0, 0)
                        next_retry = time.monotonic() + 8.0
                    else:
                        texts = " | ".join(k["text"] for k in kids if k["text"])[:300]
                        raise DriverError(f"Proteus dialog while saving netlist: {dlg['title']!r} {texts}")
            time.sleep(0.25)
        if not produced:
            existing = [str(c) for c in candidates if c.exists()]
            raise DriverError(f"Proteus did not write an ISIS SDF netlist near {requested}"
                              + (f" (existing: {existing})" if existing else ""))
        if produced != destination:
            if destination.exists():
                destination.unlink()
            time.sleep(0.2)
            produced.replace(destination)
        parts, nets = _count_sdf(text)
        return {"path": str(destination), "bytes": destination.stat().st_size, "parts": parts, "nets": nets}


def run_auto(project, exe, seconds, netlist, workdir, want_log=False, screenshot=None, firmware=None, mcu="U1"):
    project = Path(project).resolve()
    if not project.is_file():
        raise DriverError(f"project file not found: {project}")
    with project.open("rb") as fh:
        if fh.read(4) != b"PK\x03\x04":
            raise DriverError("not a .pdsprj project (missing ZIP header)")
    firmware_path = None
    if firmware:
        firmware_path = Path(firmware).resolve()
        if not firmware_path.is_file() or firmware_path.stat().st_size == 0:
            raise DriverError(f"firmware file not found or empty: {firmware_path}")
        if firmware_path.suffix.lower() not in (".hex", ".ubf", ".omf", ".elf", ".cof", ".bin", ".cdb"):
            raise DriverError(f"unsupported firmware extension: {firmware_path.suffix}")
    mcu = (mcu or "U1").strip()
    exe = Path(exe).resolve()
    if not exe.is_file():
        raise DriverError(f"Proteus executable not found: {exe}")
    work_root = Path(workdir).resolve() if workdir else Path(tempfile.mkdtemp(prefix="proteus-bridge-"))
    work_root.mkdir(parents=True, exist_ok=True)
    copy = work_root / project.name
    if copy.exists():
        raise DriverError(f"work directory already contains {copy.name}; choose an empty --workdir")
    shutil.copy2(project, copy)

    result = {
        "ok": False, "project": str(project), "copy": str(copy), "workdir": str(work_root),
        "exe": str(exe), "pid": None, "desktop": f"PB_Auto_{os.getpid()}_{uuid.uuid4().hex[:8]}",
        "menus": None, "simulation": None, "firmware": None, "log": None, "netlist": None, "screenshot": None, "warnings": [],
    }
    driver = IsolatedProteus(copy, exe, result["desktop"])
    errors = []
    try:
        driver.launch()
        result["pid"] = driver.pid
        result["menus"] = dict(driver.commands)
        fw_ok = True
        if firmware_path is not None:
            try:
                driver.apply_adi(mcu, {"PROGRAM": str(firmware_path).replace("\\", "/")})
                result["firmware"] = {"ref": mcu, "property": "PROGRAM", "path": str(firmware_path), "applied": True}
            except Exception as exc:
                errors.append(f"firmware: {type(exc).__name__}: {exc}")
                fw_ok = False
        sim = {"requested_seconds": seconds, "started": False, "stopped": False, "ran_wall_seconds": 0.0}
        result["simulation"] = sim
        if not fw_ok:
            pass
        elif seconds > 0:
            t0 = time.monotonic()
            driver.start_simulation()
            sim["started"] = True
            time.sleep(seconds)
            sim["ran_wall_seconds"] = round(time.monotonic() - t0, 2)
            if want_log:
                try:
                    lines = driver.read_log()
                    result["log"] = {"count": len(lines), "lines": lines}
                except Exception as exc:
                    errors.append(f"log: {type(exc).__name__}: {exc}")
            if netlist:
                try:
                    result["netlist"] = driver.export_netlist(netlist)
                except Exception as exc:
                    errors.append(f"netlist: {type(exc).__name__}: {exc}")
            if screenshot:
                try:
                    result["screenshot"] = driver.screenshot(screenshot)
                except Exception as exc:
                    errors.append(f"screenshot: {type(exc).__name__}: {exc}")
            sim["stopped"] = driver.stop_simulation()
        else:
            if want_log:
                result["log"] = {"count": 0, "lines": [], "note": "simulation not started (seconds=0)"}
            if netlist:
                try:
                    result["netlist"] = driver.export_netlist(netlist)
                except Exception as exc:
                    errors.append(f"netlist: {type(exc).__name__}: {exc}")
            if screenshot:
                try:
                    result["screenshot"] = driver.screenshot(screenshot)
                except Exception as exc:
                    errors.append(f"screenshot: {type(exc).__name__}: {exc}")
        # verify the firmware property actually shows up in the exported netlist
        if result.get("firmware") and result.get("netlist"):
            try:
                txt = Path(result["netlist"]["path"]).read_text(encoding="cp1252", errors="replace")
                want = str(firmware_path).replace("\\", "/").lower()
                seen = None
                for line in txt.splitlines():
                    if line.startswith(mcu + ","):
                        for field in line.split(","):
                            if field.upper().startswith("PROGRAM="):
                                seen = field.split("=", 1)[1].strip('"').replace("\\", "/")
                        break
                result["firmware"]["in_netlist"] = bool(seen and seen.lower() == want)
                if seen is not None:
                    result["firmware"]["netlist_value"] = seen
            except Exception as exc:
                result["firmware"]["in_netlist"] = None
                result["warnings"].append(f"firmware verify: {type(exc).__name__}: {exc}")
    finally:
        result["warnings"].extend(driver.close())
        result["exit_code"] = driver.last_exit_code
        if errors:
            result["errors"] = errors
        result["ok"] = not errors
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="proteus-bridge automation driver (Proteus 8.11)")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("auto", help="open a project copy in an isolated hidden Proteus, optionally run simulation and export netlist")
    p.add_argument("project", help="source .pdsprj (never modified; copied into workdir)")
    p.add_argument("--seconds", type=float, default=0.0, help="wall seconds to keep the simulation running (0 = do not start simulation)")
    p.add_argument("--netlist", help="write native SDF netlist to this path (.sdf)")
    p.add_argument("--log", action="store_true", help="read the native Simulation Log lines (requires --seconds > 0)")
    p.add_argument("--screenshot", help="write a PNG screenshot of the Proteus main window to this path")
    p.add_argument("--firmware", help="bind this firmware file (hex/ubf/elf/...) to the project copy via ASCII Data Import (PROGRAM property)")
    p.add_argument("--mcu", default="U1", help="MCU reference for --firmware (default U1)")
    p.add_argument("--workdir", help="private working directory for the project copy (must not already contain the same file name)")
    p.add_argument("--exe", default=os.environ.get("PROTEUS_EXE", DEFAULT_EXE), help="path to PDS.EXE")
    args = parser.parse_args(argv)
    if args.seconds < 0:
        raise DriverError("--seconds must be >= 0")

    outcome = {}

    def worker():
        try:
            outcome["result"] = run_auto(args.project, args.exe, args.seconds, args.netlist, args.workdir,
                                         want_log=args.log, screenshot=args.screenshot,
                                         firmware=args.firmware, mcu=args.mcu)
        except Exception as exc:
            outcome["error"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "trace": traceback.format_exc()}

    # SetThreadDesktop must happen on a fresh thread that owns no windows.
    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(timeout=max(90.0, args.seconds + 90.0))
    if thread.is_alive():
        print(json.dumps({"ok": False, "error": "driver timed out (Proteus may be left on its isolated desktop)"}, ensure_ascii=False))
        return 1
    if "error" in outcome:
        print(json.dumps(outcome["error"], ensure_ascii=False))
        return 1
    print(json.dumps(outcome["result"], ensure_ascii=False))
    return 0 if outcome["result"].get("ok") else 1


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    sys.exit(main())
