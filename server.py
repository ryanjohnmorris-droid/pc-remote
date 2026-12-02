"""
PC Remote - control your Windows PC from your phone.

Run on the PC:   double-click this file
Then scan the QR code it shows with your phone (same Wi-Fi), or open the printed link.

Uses only the Python standard library. Input is sent with the Windows APIs.
On other systems it runs in "dry run" mode and just logs commands, which is
handy for working on the phone UI.
"""

import atexit
import base64
import hashlib
import json
import mimetypes
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import uuid
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, quote

VERSION = "2.4"
PORT = int(os.environ.get("REMOTE_PORT", "8765"))
HERE = Path(__file__).resolve().parent
IS_WINDOWS = sys.platform == "win32"


def _data_dir():
    """One fixed folder for settings, so the access key never changes, wherever server.py is
    run from (e.g. a fresh download)."""
    base = Path(os.environ.get("APPDATA") or Path.home()) if IS_WINDOWS else Path.home() / ".config"
    d = base / "PC Remote"
    try:
        d.mkdir(parents=True, exist_ok=True)
        return d
    except OSError:
        return HERE


DATA_DIR = _data_dir()
CONFIG = DATA_DIR / "config.json"
BUTTONS_FILE = DATA_DIR / "buttons.json"
# older versions kept these next to server.py; they're picked up automatically
OLD_CONFIG, OLD_BUTTONS = HERE / "config.json", HERE / "buttons.json"
SHARE_DIR = Path.home() / "Downloads" / "PC Remote"   # files sent from the phone land here
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW for helper processes


def clamp(v, lo, hi):
    return max(lo, min(hi, int(v)))


# ==========================================================================
# Windows backend
# ==========================================================================
if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes, POINTER, byref, sizeof, c_int, c_void_p, c_ulong, c_ulonglong, c_longlong

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32")
    ole32 = ctypes.WinDLL("ole32")
    dwmapi = ctypes.WinDLL("dwmapi")
    H = c_void_p

    # ---- Display scaling ------------------------------------------------
    # Must happen before anything else touches windows. Without it, on a PC with
    # 125%/150% scaling the screen picture and the tap positions disagree.
    def _make_dpi_aware():
        try:
            user32.SetProcessDpiAwarenessContext.argtypes = [c_void_p]
            if user32.SetProcessDpiAwarenessContext(c_void_p(-4)):   # per-monitor v2
                return True
        except AttributeError:
            pass
        try:
            if ctypes.windll.shcore.SetProcessDpiAwareness(2) == 0:  # per-monitor
                return True
        except (AttributeError, OSError):
            pass
        try:  # maybe it was already set (e.g. by Python itself): check what we have
            user32.GetThreadDpiAwarenessContext.restype = c_void_p
            user32.GetAwarenessFromDpiAwarenessContext.argtypes = [c_void_p]
            if user32.GetAwarenessFromDpiAwarenessContext(user32.GetThreadDpiAwarenessContext()) == 2:
                return True
        except AttributeError:
            pass
        try:
            user32.SetProcessDPIAware()
        except AttributeError:
            pass
        return False

    DPI_OK = _make_dpi_aware()

    # ---- Function signatures (64-bit safe handles) ----------------------
    user32.GetForegroundWindow.restype = H
    user32.GetDC.restype = H
    user32.GetDC.argtypes = [H]
    user32.ReleaseDC.argtypes = [H, H]
    user32.GetWindowRect.argtypes = [H, POINTER(wintypes.RECT)]
    user32.IsIconic.argtypes = [H]
    user32.IsWindow.argtypes = [H]
    user32.IsWindowVisible.argtypes = [H]
    user32.GetClassNameW.argtypes = [H, wintypes.LPWSTR, c_int]
    user32.GetWindowTextLengthW.argtypes = [H]
    user32.GetWindowTextW.argtypes = [H, wintypes.LPWSTR, c_int]
    user32.GetWindow.argtypes = [H, wintypes.UINT]
    user32.GetWindow.restype = H
    user32.GetWindowLongW.argtypes = [H, c_int]
    user32.GetWindowThreadProcessId.argtypes = [H, POINTER(wintypes.DWORD)]
    user32.ShowWindow.argtypes = [H, c_int]
    user32.SetForegroundWindow.argtypes = [H]
    user32.PostMessageW.argtypes = [H, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.SetCursorPos.argtypes = [c_int, c_int]
    user32.GetCursorPos.argtypes = [POINTER(wintypes.POINT)]
    user32.OpenClipboard.argtypes = [H]
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = H
    user32.SetClipboardData.argtypes = [wintypes.UINT, H]
    user32.SetClipboardData.restype = H
    dwmapi.DwmGetWindowAttribute.argtypes = [H, wintypes.DWORD, c_void_p, wintypes.DWORD]
    gdi32.CreateCompatibleDC.restype = H
    gdi32.CreateCompatibleDC.argtypes = [H]
    gdi32.CreateCompatibleBitmap.restype = H
    gdi32.CreateCompatibleBitmap.argtypes = [H, c_int, c_int]
    gdi32.SelectObject.restype = H
    gdi32.SelectObject.argtypes = [H, H]
    gdi32.SetStretchBltMode.argtypes = [H, c_int]
    gdi32.SetBrushOrgEx.argtypes = [H, c_int, c_int, c_void_p]
    gdi32.StretchBlt.argtypes = [H, c_int, c_int, c_int, c_int, H, c_int, c_int, c_int, c_int, wintypes.DWORD]
    gdi32.GetDIBits.argtypes = [H, H, wintypes.UINT, wintypes.UINT, c_void_p, c_void_p, wintypes.UINT]
    gdi32.DeleteObject.argtypes = [H]
    gdi32.DeleteDC.argtypes = [H]
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = H
    kernel32.GlobalFree.argtypes = [H]
    kernel32.GlobalLock.restype = c_void_p
    kernel32.GlobalLock.argtypes = [H]
    kernel32.GlobalUnlock.argtypes = [H]
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = H
    kernel32.QueryFullProcessImageNameW.argtypes = [H, wintypes.DWORD, wintypes.LPWSTR, POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.argtypes = [H]
    kernel32.GetConsoleWindow.restype = H
    kernel32.GetTickCount64.restype = c_ulonglong
    ole32.CreateStreamOnHGlobal.argtypes = [H, wintypes.BOOL, POINTER(c_void_p)]
    ole32.GetHGlobalFromStream.argtypes = [c_void_p, POINTER(c_void_p)]
    ole32.CoInitializeEx.argtypes = [c_void_p, wintypes.DWORD]

    # ---- Keyboard & mouse ------------------------------------------------
    ULONG_PTR = ctypes.c_size_t

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                    ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                    ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                    ("dwExtraInfo", ULONG_PTR)]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD),
                    ("wParamH", wintypes.WORD)]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]

    user32.SendInput.argtypes = (wintypes.UINT, POINTER(INPUT), c_int)
    user32.SendInput.restype = wintypes.UINT

    INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
    KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP, KEYEVENTF_UNICODE = 0x1, 0x2, 0x4
    EXTENDED = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C, 0x5D}

    def _send(*inputs):
        arr = (INPUT * len(inputs))(*inputs)
        user32.SendInput(len(inputs), arr, sizeof(INPUT))

    def _mouse(flags, dx=0, dy=0, data=0):
        i = INPUT(type=INPUT_MOUSE)
        i.mi = MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, 0)
        return i

    def _key(vk=0, scan=0, flags=0):
        if vk in EXTENDED:
            flags |= KEYEVENTF_EXTENDEDKEY
        i = INPUT(type=INPUT_KEYBOARD)
        i.ki = KEYBDINPUT(vk, scan, flags, 0, 0)
        return i

    def key_tap(vk, mods=()):
        down = [_key(m) for m in mods]
        up = [_key(m, flags=KEYEVENTF_KEYUP) for m in reversed(mods)]
        _send(*down, _key(vk), _key(vk, flags=KEYEVENTF_KEYUP), *up)

    def key_down(vk):
        _send(_key(vk))

    def key_up(vk):
        _send(_key(vk, flags=KEYEVENTF_KEYUP))

    def type_text(s):
        events = []
        for ch in s:
            if ch == "\n":
                events += [_key(0x0D), _key(0x0D, flags=KEYEVENTF_KEYUP)]
                continue
            b = ch.encode("utf-16-le")
            for k in range(0, len(b), 2):  # handles emoji (surrogate pairs)
                unit = int.from_bytes(b[k:k + 2], "little")
                events += [_key(scan=unit, flags=KEYEVENTF_UNICODE),
                           _key(scan=unit, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)]
        if events:
            _send(*events)

    def cursor_pos():
        p = wintypes.POINT()
        user32.GetCursorPos(byref(p))
        return p.x, p.y

    def mouse_move(dx, dy):
        # Place the pointer exactly, so Windows' own "pointer acceleration" doesn't
        # stack on top of the phone's speed curve (that made it jumpy), then send an
        # empty move so apps still see real mouse input.
        x, y = cursor_pos()
        user32.SetCursorPos(x + dx, y + dy)
        _send(_mouse(0x0001, 0, 0))

    BTN = {"left": (0x0002, 0x0004), "right": (0x0008, 0x0010), "middle": (0x0020, 0x0040)}

    def mouse_button(button, action):
        dn, upf = BTN[button]
        if action == "down":
            _send(_mouse(dn))
        elif action == "up":
            _send(_mouse(upf))
        elif action == "double":
            _send(_mouse(dn), _mouse(upf), _mouse(dn), _mouse(upf))
        else:
            _send(_mouse(dn), _mouse(upf))

    def mouse_scroll(dy, dx):
        ev = []
        if dy:
            ev.append(_mouse(0x0800, data=dy))
        if dx:
            ev.append(_mouse(0x1000, data=dx))
        if ev:
            _send(*ev)

    def screen_bounds():
        m = user32.GetSystemMetrics
        return m(76), m(77), m(78), m(79)  # virtual screen x, y, w, h (all monitors)

    def click_at(x, y, button):
        vx, vy, vw, vh = screen_bounds()
        user32.SetCursorPos(clamp(x, vx, vx + vw - 1), clamp(y, vy, vy + vh - 1))
        _send(_mouse(0x0001, 0, 0))
        mouse_button(button, "click")

    def lock():
        user32.LockWorkStation()

    # ---- COM helpers -----------------------------------------------------
    class GUID(ctypes.Structure):
        _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                    ("Data4", ctypes.c_ubyte * 8)]

    def _guid(s):
        return GUID.from_buffer_copy(uuid.UUID(s).bytes_le)

    def _com(obj, index, restype, *argtypes):
        vtbl = ctypes.cast(obj, POINTER(POINTER(c_void_p)))[0]
        return ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)(vtbl[index])

    def _release(obj):
        if obj:
            _com(obj, 2, c_ulong)(obj)

    # ---- Screen capture --------------------------------------------------
    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                    ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD),
                    ("biCompression", wintypes.DWORD), ("biSizeImage", wintypes.DWORD),
                    ("biXPelsPerMeter", wintypes.LONG), ("biYPelsPerMeter", wintypes.LONG),
                    ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]

    class BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 4)]

    DESKTOP_CLASSES = ("Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd")

    def _class_name(hwnd):
        cls = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(hwnd, cls, 64)
        return cls.value

    def target_rect(mode):
        """Rectangle to show: the window in front, or the main screen."""
        full = (0, 0, user32.GetSystemMetrics(0), user32.GetSystemMetrics(1))
        if mode != "window":
            return full
        hwnd = user32.GetForegroundWindow()
        if not hwnd or user32.IsIconic(hwnd) or _class_name(hwnd) in DESKTOP_CLASSES:
            return full
        r = wintypes.RECT()
        if dwmapi.DwmGetWindowAttribute(hwnd, 9, byref(r), sizeof(r)) != 0:  # real visible bounds
            user32.GetWindowRect(hwnd, byref(r))
        vx, vy, vw, vh = screen_bounds()
        left, top = max(r.left, vx), max(r.top, vy)
        right, bottom = min(r.right, vx + vw), min(r.bottom, vy + vh)
        if right - left < 50 or bottom - top < 50:
            return full
        return left, top, right - left, bottom - top

    class EncoderParameter(ctypes.Structure):
        _fields_ = [("Guid", GUID), ("NumberOfValues", c_ulong), ("Type", c_ulong), ("Value", c_void_p)]

    class EncoderParameters(ctypes.Structure):
        _fields_ = [("Count", wintypes.UINT), ("Parameter", EncoderParameter * 1)]

    class GdiplusStartupInput(ctypes.Structure):
        _fields_ = [("GdiplusVersion", ctypes.c_uint32), ("DebugEventCallback", c_void_p),
                    ("SuppressBackgroundThread", wintypes.BOOL), ("SuppressExternalCodecs", wintypes.BOOL)]

    JPEG = {"ok": None}

    def _jpeg_init():
        if JPEG["ok"] is not None:
            return JPEG["ok"]
        try:
            gp = ctypes.WinDLL("gdiplus")
            gp.GdiplusStartup.argtypes = [POINTER(ctypes.c_size_t), POINTER(GdiplusStartupInput), c_void_p]
            gp.GdipCreateBitmapFromHBITMAP.argtypes = [H, H, POINTER(c_void_p)]
            gp.GdipSaveImageToStream.argtypes = [c_void_p, c_void_p, POINTER(GUID), POINTER(EncoderParameters)]
            gp.GdipDisposeImage.argtypes = [c_void_p]
            token = ctypes.c_size_t()
            if gp.GdiplusStartup(byref(token), byref(GdiplusStartupInput(1, None, False, False)), None) != 0:
                raise OSError("GdiplusStartup failed")
            JPEG.update(ok=True, gp=gp, token=token,
                        clsid=_guid("557cf401-1a04-11d3-9a73-0000f81ef32e"),
                        quality=_guid("1d5be4b5-fa4a-452d-9cdd-5db35105e7eb"))
        except Exception as e:
            print(" JPEG not available, using PNG:", e)
            JPEG["ok"] = False
        return JPEG["ok"]

    def _encode_jpeg(hbmp, quality=60):
        gp = JPEG["gp"]
        img, stream = c_void_p(), c_void_p()
        if gp.GdipCreateBitmapFromHBITMAP(hbmp, None, byref(img)) != 0:
            raise OSError("GdipCreateBitmapFromHBITMAP failed")
        try:
            if ole32.CreateStreamOnHGlobal(None, True, byref(stream)) != 0:
                raise OSError("CreateStreamOnHGlobal failed")
            q = c_ulong(quality)
            params = EncoderParameters(1)
            params.Parameter[0] = EncoderParameter(JPEG["quality"], 1, 4, ctypes.cast(byref(q), c_void_p))
            if gp.GdipSaveImageToStream(img, stream, byref(JPEG["clsid"]), byref(params)) != 0:
                raise OSError("GdipSaveImageToStream failed")
            size = c_ulonglong()
            _com(stream, 5, ctypes.HRESULT, c_longlong, wintypes.DWORD, POINTER(c_ulonglong))(
                stream, 0, 1, byref(size))  # IStream::Seek(0, CUR) = bytes written
            hglobal = c_void_p()
            ole32.GetHGlobalFromStream(stream, byref(hglobal))
            ptr = kernel32.GlobalLock(hglobal)
            try:
                return ctypes.string_at(ptr, size.value)
            finally:
                kernel32.GlobalUnlock(hglobal)
        finally:
            gp.GdipDisposeImage(img)
            _release(stream)

    SCREEN_LOCK = threading.Lock()

    def capture(mode, max_w, quality=60):
        with SCREEN_LOCK:
            left, top, w, h = target_rect(mode)
            scale = min(1.0, max_w / w)
            ow, oh = max(1, int(w * scale)), max(1, int(h * scale))
            sdc = user32.GetDC(None)
            mdc = gdi32.CreateCompatibleDC(sdc)
            bmp = gdi32.CreateCompatibleBitmap(sdc, ow, oh)
            old = gdi32.SelectObject(mdc, bmp)
            try:
                gdi32.SetStretchBltMode(mdc, 4)  # HALFTONE = smooth downscaling
                gdi32.SetBrushOrgEx(mdc, 0, 0, None)
                gdi32.StretchBlt(mdc, 0, 0, ow, oh, sdc, left, top, w, h, 0x00CC0020)  # SRCCOPY
                gdi32.SelectObject(mdc, old)
                if _jpeg_init():
                    try:
                        return _encode_jpeg(bmp, quality), "image/jpeg", (left, top, w, h)
                    except Exception as e:
                        print(" JPEG failed, switching to PNG:", e)
                        JPEG["ok"] = False
                bmi = BITMAPINFO()
                bmi.bmiHeader = BITMAPINFOHEADER(40, ow, -oh, 1, 32, 0, 0, 0, 0, 0, 0)
                buf = ctypes.create_string_buffer(ow * oh * 4)
                gdi32.GetDIBits(mdc, bmp, 0, oh, buf, byref(bmi), 0)
                return encode_png(ow, oh, buf.raw), "image/png", (left, top, w, h)
            finally:
                gdi32.DeleteObject(bmp)
                gdi32.DeleteDC(mdc)
                user32.ReleaseDC(None, sdc)

    # ---- Open windows ----------------------------------------------------
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, H, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
    PRETTY_EXE = {"chrome": "Chrome", "msedge": "Edge", "firefox": "Firefox", "explorer": "File Explorer",
                  "spotify": "Spotify", "discord": "Discord", "steam": "Steam", "steamwebhelper": "Steam",
                  "code": "VS Code", "notepad": "Notepad", "vlc": "VLC", "winword": "Word",
                  "excel": "Excel", "powerpnt": "PowerPoint", "obs64": "OBS", "taskmgr": "Task Manager"}

    def _exe_name(hwnd):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, byref(pid))
        h = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(520)
            size = wintypes.DWORD(520)
            if kernel32.QueryFullProcessImageNameW(h, 0, buf, byref(size)):
                return Path(buf.value).stem
            return ""
        finally:
            kernel32.CloseHandle(h)

    def list_windows():
        out, me = [], kernel32.GetConsoleWindow()

        def cb(hwnd, _):
            try:
                if not hwnd or hwnd == me or not user32.IsWindowVisible(hwnd) or user32.GetWindow(hwnd, 4):
                    return True
                if user32.GetWindowLongW(hwnd, -20) & 0x80:  # tool window
                    return True
                cloaked = c_int(0)
                dwmapi.DwmGetWindowAttribute(hwnd, 14, byref(cloaked), 4)
                if cloaked.value or _class_name(hwnd) in DESKTOP_CLASSES:
                    return True
                n = user32.GetWindowTextLengthW(hwnd)
                if not n:
                    return True
                title = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, title, n + 1)
                exe = _exe_name(hwnd)
                app = PRETTY_EXE.get(exe.lower(), exe[:1].upper() + exe[1:])
                if exe.lower() == "applicationframehost" or not app:
                    app = title.value
                out.append({"id": str(hwnd), "title": title.value, "app": app,
                            "min": bool(user32.IsIconic(hwnd))})
            except Exception:
                pass
            return True

        user32.EnumWindows(WNDENUMPROC(cb), 0)
        return out

    def window_action(win_id, action):
        try:
            hwnd = int(win_id)
        except (TypeError, ValueError):
            return
        if not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd):
            return
        if action == "focus":
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            _send(_key(0x12), _key(0x12, flags=KEYEVENTF_KEYUP))  # lets us take the foreground
            user32.SetForegroundWindow(hwnd)
        elif action == "close":
            user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE (the app may ask to save)
        elif action == "minimize":
            user32.ShowWindow(hwnd, 6)
        elif action == "maximize":
            user32.ShowWindow(hwnd, 3)

    # ---- Phone-size windows ----------------------------------------------
    # Resize the window in front into a tall phone-shaped window, so apps and websites
    # switch to their narrow/mobile layout and fill the phone's screen. Remember the old
    # size so "Normal size" can put it back exactly.
    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

    user32.IsZoomed.argtypes = [H]
    user32.MonitorFromWindow.argtypes = [H, wintypes.DWORD]
    user32.MonitorFromWindow.restype = H
    user32.GetMonitorInfoW.argtypes = [H, POINTER(MONITORINFO)]
    user32.SetWindowPos.argtypes = [H, H, c_int, c_int, c_int, c_int, wintypes.UINT]
    SAVED_SIZES = {}   # hwnd -> (left, top, right, bottom, was_maximized)

    def _front_window():
        hwnd = user32.GetForegroundWindow()
        if not hwnd or hwnd == kernel32.GetConsoleWindow() or _class_name(hwnd) in DESKTOP_CLASSES:
            return None
        return hwnd

    def phone_size(aspect):
        hwnd = _front_window()
        if not hwnd:
            return
        aspect = max(0.4, min(2.6, float(aspect)))     # height / width of the phone's view
        r = wintypes.RECT()
        user32.GetWindowRect(hwnd, byref(r))
        if hwnd not in SAVED_SIZES:
            SAVED_SIZES[hwnd] = (r.left, r.top, r.right, r.bottom, bool(user32.IsZoomed(hwnd)))
        if user32.IsZoomed(hwnd) or user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE, so it can be resized
        mi = MONITORINFO()
        mi.cbSize = sizeof(mi)
        user32.GetMonitorInfoW(user32.MonitorFromWindow(hwnd, 2), byref(mi))
        work = mi.rcWork
        ww, wh = work.right - work.left, work.bottom - work.top
        try:
            user32.GetDpiForWindow.argtypes = [H]
            scale = (user32.GetDpiForWindow(hwnd) or 96) / 96
        except AttributeError:   # older Windows
            scale = 1
        w = int((460 if aspect >= 1 else 960) * scale)   # ~ a phone's width in the app's own units
        h = int(w * aspect)
        if h > wh - 20:                                   # too tall for the screen: shrink both
            h = wh - 20
            w = int(h / aspect)
        w = min(w, ww)
        x, y = work.left + (ww - w) // 2, work.top + (wh - h) // 2
        user32.SetWindowPos(hwnd, None, x, y, w, h, 0x0004 | 0x0010)  # NOZORDER | NOACTIVATE

    def normal_size():
        hwnd = _front_window()
        saved = SAVED_SIZES.pop(hwnd, None) if hwnd else None
        if not saved:
            return
        left, top, right, bottom, was_max = saved
        user32.SetWindowPos(hwnd, None, left, top, right - left, bottom - top, 0x0004 | 0x0010)
        if was_max:
            user32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE

    # ---- Clipboard -------------------------------------------------------
    def _open_clipboard():
        for _ in range(20):
            if user32.OpenClipboard(None):
                return True
            time.sleep(0.03)
        return False

    def get_clipboard():
        if not _open_clipboard():
            return ""
        try:
            h = user32.GetClipboardData(13)  # CF_UNICODETEXT
            if not h:
                return ""
            p = kernel32.GlobalLock(h)
            try:
                return ctypes.wstring_at(p) if p else ""
            finally:
                kernel32.GlobalUnlock(h)
        finally:
            user32.CloseClipboard()

    def set_clipboard(text):
        data = text.encode("utf-16-le") + b"\0\0"
        h = kernel32.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
        p = kernel32.GlobalLock(h)
        ctypes.memmove(p, data, len(data))
        kernel32.GlobalUnlock(h)
        if not _open_clipboard():
            kernel32.GlobalFree(h)
            return
        try:
            user32.EmptyClipboard()
            if not user32.SetClipboardData(13, h):
                kernel32.GlobalFree(h)
        finally:
            user32.CloseClipboard()

    # ---- Volume (Core Audio) ---------------------------------------------
    CLSID_MMDeviceEnumerator = _guid("bcde0395-e52f-467c-8e3d-c4579291692e")
    IID_IMMDeviceEnumerator = _guid("a95664d2-9614-4f35-a746-de8db63617e6")
    IID_IAudioEndpointVolume = _guid("5cdf2c82-841e-4546-9722-0cf74078229a")
    ole32.CoCreateInstance.argtypes = [POINTER(GUID), c_void_p, wintypes.DWORD, POINTER(GUID), POINTER(c_void_p)]

    def _endpoint_volume():
        ole32.CoInitializeEx(None, 0)  # fine to call more than once per thread
        enum, dev, vol = c_void_p(), c_void_p(), c_void_p()
        hr = ole32.CoCreateInstance(byref(CLSID_MMDeviceEnumerator), None, 0x17,
                                    byref(IID_IMMDeviceEnumerator), byref(enum))
        if hr != 0:
            raise OSError(f"no audio device enumerator ({hr:#x})")
        try:
            _com(enum, 4, ctypes.HRESULT, c_int, c_int, POINTER(c_void_p))(enum, 0, 1, byref(dev))  # speakers
            try:
                _com(dev, 3, ctypes.HRESULT, POINTER(GUID), wintypes.DWORD, c_void_p, POINTER(c_void_p))(
                    dev, byref(IID_IAudioEndpointVolume), 0x17, None, byref(vol))
            finally:
                _release(dev)
        finally:
            _release(enum)
        return vol

    def get_volume():
        vol = _endpoint_volume()
        try:
            level, muted = ctypes.c_float(), wintypes.BOOL()
            _com(vol, 9, ctypes.HRESULT, POINTER(ctypes.c_float))(vol, byref(level))
            _com(vol, 15, ctypes.HRESULT, POINTER(wintypes.BOOL))(vol, byref(muted))
            return round(level.value * 100), bool(muted.value)
        finally:
            _release(vol)

    def set_volume(percent):
        vol = _endpoint_volume()
        try:
            _com(vol, 7, ctypes.HRESULT, ctypes.c_float, c_void_p)(vol, clamp(percent, 0, 100) / 100, None)
        finally:
            _release(vol)

    def set_mute(muted):
        vol = _endpoint_volume()
        try:
            _com(vol, 14, ctypes.HRESULT, wintypes.BOOL, c_void_p)(vol, bool(muted), None)
        finally:
            _release(vol)

    # ---- PC stats --------------------------------------------------------
    class FILETIME(ctypes.Structure):
        _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                    ("ullTotalPhys", c_ulonglong), ("ullAvailPhys", c_ulonglong),
                    ("ullTotalPageFile", c_ulonglong), ("ullAvailPageFile", c_ulonglong),
                    ("ullTotalVirtual", c_ulonglong), ("ullAvailVirtual", c_ulonglong),
                    ("ullAvailExtendedVirtual", c_ulonglong)]

    class SYSTEM_POWER_STATUS(ctypes.Structure):
        _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                    ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                    ("BatteryLifeTime", wintypes.DWORD), ("BatteryFullLifeTime", wintypes.DWORD)]

    CPU_PREV = {}

    def _cpu_sample():
        idle, kern, user = FILETIME(), FILETIME(), FILETIME()
        kernel32.GetSystemTimes(byref(idle), byref(kern), byref(user))
        f = lambda t: (t.hi << 32) | t.lo
        return f(idle), f(kern) + f(user)  # kernel time includes idle time

    def raw_stats():
        if not CPU_PREV:
            CPU_PREV["s"] = _cpu_sample()
            time.sleep(0.25)
        idle, total = _cpu_sample()
        pi, pt = CPU_PREV["s"]
        CPU_PREV["s"] = (idle, total)
        cpu = 100 * (1 - (idle - pi) / (total - pt)) if total > pt else 0
        m = MEMORYSTATUSEX()
        m.dwLength = sizeof(m)
        kernel32.GlobalMemoryStatusEx(byref(m))
        ps = SYSTEM_POWER_STATUS()
        battery = None
        if kernel32.GetSystemPowerStatus(byref(ps)) and not ps.BatteryFlag & 128 and ps.BatteryLifePercent <= 100:
            battery = {"percent": ps.BatteryLifePercent, "charging": ps.ACLineStatus == 1}
        return {"cpu": round(max(0, min(100, cpu))), "mem_used": m.ullTotalPhys - m.ullAvailPhys,
                "mem_total": m.ullTotalPhys, "uptime": kernel32.GetTickCount64() // 1000, "battery": battery}

    def open_url(u):
        os.startfile(u)

    def open_folder(path):
        os.startfile(str(path))

    def screen_off():
        # ask the monitor(s) to switch off; any mouse/keyboard input turns them back on
        user32.PostMessageW(0xFFFF, 0x0112, 0xF170, 2)  # HWND_BROADCAST, WM_SYSCOMMAND, SC_MONITORPOWER, off

    def stay_awake_tick():
        kernel32.SetThreadExecutionState(0x00000001)    # ES_SYSTEM_REQUIRED: resets the sleep timer

    def run_power(action):
        cmds = {"sleep": ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
                "shutdown": ["shutdown", "/s", "/t", "30"],
                "restart": ["shutdown", "/r", "/t", "30"],
                "cancel": ["shutdown", "/a"]}
        if action == "lock":
            lock()
        elif action in cmds:
            subprocess.Popen(cmds[action], creationflags=NO_WINDOW)

else:
    # ======================================================================
    # Dry run (not Windows): log everything, fake the rest, so the phone UI
    # can be developed and tested anywhere.
    # ======================================================================
    DPI_OK = True
    FAKE = {"cursor": [840, 330], "clip": "Hello from the PC clipboard", "vol": 40, "muted": False}

    def _log(*a):
        print("[dry-run]", *a, flush=True)

    def key_tap(vk, mods=()):
        _log("key", hex(vk), [hex(m) for m in mods])

    def key_down(vk):
        _log("keydown", hex(vk))

    def key_up(vk):
        _log("keyup", hex(vk))

    def type_text(s):
        _log("type", repr(s))

    def cursor_pos():
        return tuple(FAKE["cursor"])

    def mouse_move(dx, dy):
        _log("move", dx, dy)
        FAKE["cursor"][0] += dx
        FAKE["cursor"][1] += dy

    def mouse_button(button, action):
        _log("button", button, action)

    def mouse_scroll(dy, dx):
        _log("scroll", dy, dx)

    def click_at(x, y, button):
        FAKE["cursor"][:] = [x, y]
        _log("click_at", x, y, button)

    def capture(mode, max_w, quality=60):
        w, h = (1280, 800) if mode != "window" else FAKE.get("win", (900, 600))
        ow = min(w, int(max_w))
        oh = h * ow // w
        row = bytes((x * 255 // ow, 90, 200 - x * 150 // ow, 255)[i] for x in range(ow) for i in range(4))
        return encode_png(ow, oh, row * oh), "image/png", (0, 0, w, h)

    def list_windows():
        return [{"id": "101", "title": "Weekend trail guide - Chrome", "app": "Chrome", "min": False},
                {"id": "102", "title": "Spotify Premium", "app": "Spotify", "min": False},
                {"id": "103", "title": "#general - Discord", "app": "Discord", "min": True},
                {"id": "104", "title": "Downloads", "app": "File Explorer", "min": False}]

    def window_action(win_id, action):
        _log("window", win_id, action)

    def phone_size(aspect):
        _log("phone size", round(float(aspect), 2))
        FAKE["win"] = (460, int(460 * max(0.4, min(2.6, float(aspect)))))

    def normal_size():
        _log("normal size")
        FAKE.pop("win", None)

    def get_clipboard():
        return FAKE["clip"]

    def set_clipboard(text):
        FAKE["clip"] = text
        _log("clipboard", repr(text))

    def get_volume():
        return FAKE["vol"], FAKE["muted"]

    def set_volume(percent):
        FAKE["vol"] = clamp(percent, 0, 100)
        _log("volume", FAKE["vol"])

    def set_mute(muted):
        FAKE["muted"] = bool(muted)
        _log("mute", FAKE["muted"])

    def raw_stats():
        t = time.time()
        return {"cpu": int(20 + 15 * abs((t % 10) - 5) / 5), "mem_used": 9_700_000_000,
                "mem_total": 16_000_000_000, "uptime": 3 * 3600 + 1234,
                "battery": None}

    def open_url(u):
        _log("open url", u)

    def open_folder(path):
        _log("open folder", path)

    def run_power(action):
        _log("power", action)

    def screen_off():
        _log("screen off")

    def stay_awake_tick():
        pass


# ==========================================================================
# PNG encoder (used when JPEG isn't available, and for the dry-run picture)
# ==========================================================================
def encode_png(w, h, bgra):
    rgb = bytearray(w * h * 3)
    rgb[0::3], rgb[1::3], rgb[2::3] = bgra[2::4], bgra[1::4], bgra[0::4]
    stride = w * 3
    raw = b"".join(b"\x00" + bytes(rgb[i * stride:(i + 1) * stride]) for i in range(h))

    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 1)) + chunk(b"IEND", b""))


# ==========================================================================
# PC stats (+ disk, which works everywhere)
# ==========================================================================
def stats():
    s = raw_stats()
    try:
        du = shutil.disk_usage((os.environ.get("SystemDrive", "C:") + "\\") if IS_WINDOWS else "/")
        s.update(disk_used=du.used, disk_total=du.total)
    except OSError:
        pass
    s["timer"] = timer_info()
    return s


# ==========================================================================
# Now Playing: song info + album art from Windows' media controls, read by a
# small PowerShell helper that runs only while the phone is asking for it.
# ==========================================================================
MEDIA_PS = r"""
$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
  $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, [Type]$type) { $t = $asTask.MakeGenericMethod($type).Invoke($null, @($op)); [void]$t.Wait(-1); $t.Result }
[void][Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager, Windows.Media.Control, ContentType = WindowsRuntime]
[void][Windows.Storage.Streams.DataReader, Windows.Storage.Streams, ContentType = WindowsRuntime]
$mgr = Await ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]::RequestAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager])
$last = ''
while ($true) {
  if (-not (Get-Process -Id __PARENT__ -ErrorAction SilentlyContinue)) { exit }
  $o = @{ ok = $true }
  $s = $mgr.GetCurrentSession()
  if ($s) {
    $p = Await ($s.TryGetMediaPropertiesAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionMediaProperties])
    $o.title = $p.Title; $o.artist = $p.Artist; $o.album = $p.AlbumTitle
    $o.app = $s.SourceAppUserModelId
    $o.status = [string]$s.GetPlaybackInfo().PlaybackStatus
    $key = "$($o.app)|$($o.title)|$($o.artist)"
    if ($key -ne $last) {
      $o.art = ''
      if ($p.Thumbnail) {
        try {
          $st = Await ($p.Thumbnail.OpenReadAsync()) ([Windows.Storage.Streams.IRandomAccessStreamWithContentType])
          $n = [uint32]$st.Size
          $r = New-Object Windows.Storage.Streams.DataReader -ArgumentList $st.GetInputStreamAt(0)
          [void](Await ($r.LoadAsync($n)) ([uint32]))
          $b = New-Object byte[] $n
          $r.ReadBytes($b)
          $o.art = [Convert]::ToBase64String($b)
          $r.Dispose(); $st.Dispose()
          $last = $key
        } catch {}
      }
    }
  }
  [Console]::Out.WriteLine(($o | ConvertTo-Json -Compress))
  [Console]::Out.Flush()
  Start-Sleep -Milliseconds 1500
}
"""
NOW = {"data": None, "art": b"", "art_id": "", "proc": None, "started": 0.0, "last_req": 0.0}
APP_IDS = {"spotify": "Spotify", "chrome": "Chrome", "msedge": "Edge", "firefox": "Firefox",
           "microsoft.zunemusic": "Media Player", "vlc": "VLC", "discord": "Discord"}


def _pretty_source(app_id):
    base = re.split(r"[_!]", (app_id or "").replace(".exe", "").replace(".EXE", ""))[0]
    return APP_IDS.get(base.lower(), base[:1].upper() + base[1:] if len(base) < 25 else "")


def _read_media(proc):
    for line in proc.stdout:
        try:
            d = json.loads(line.decode("utf-8", "replace").strip().lstrip("﻿"))
        except ValueError:
            continue
        if "art" in d:
            art = d.pop("art")
            NOW["art"] = base64.b64decode(art) if art else b""
            NOW["art_id"] = hashlib.md5(NOW["art"]).hexdigest()[:10] if NOW["art"] else ""
        if d.get("title"):
            d["app"] = _pretty_source(d.get("app"))
            d["art_id"] = NOW["art_id"]
            NOW["data"] = d
        else:
            NOW["data"] = None


def _media_watchdog(proc):
    while proc.poll() is None:
        time.sleep(10)
        if time.time() - NOW["last_req"] > 60:  # nobody is looking: stop the helper
            proc.kill()


def media_now():
    NOW["last_req"] = time.time()
    if not IS_WINDOWS:
        return {"title": "Midnight Drive", "artist": "The Example Band", "album": "Night Lights",
                "app": "Spotify", "status": "Playing", "art_id": "demo"}
    p = NOW["proc"]
    if (p is None or p.poll() is not None) and time.time() - NOW["started"] > 20:
        NOW["started"] = time.time()
        script = MEDIA_PS.replace("__PARENT__", str(os.getpid()))
        try:
            p = subprocess.Popen(
                ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                 "-EncodedCommand", base64.b64encode(script.encode("utf-16-le")).decode()],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                creationflags=NO_WINDOW)
            NOW["proc"] = p
            threading.Thread(target=_read_media, args=(p,), daemon=True).start()
            threading.Thread(target=_media_watchdog, args=(p,), daemon=True).start()
        except OSError as e:
            print(" Now Playing unavailable:", e)
    return NOW["data"]


def media_art():
    if not IS_WINDOWS:
        w = h = 96
        row = bytes((60 + x, 80 + x // 2, 200 - x, 255)[i] for x in range(w) for i in range(4))
        return encode_png(w, h, row * h)
    return NOW["art"]


@atexit.register
def _stop_helpers():
    p = NOW.get("proc")
    if p and p.poll() is None:
        p.kill()


# ==========================================================================
# Start with Windows (hidden, no black window) — uses the normal per-user
# "Run at sign-in" list, the same place apps like Discord and Spotify use.
# ==========================================================================
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "PC Remote"
BACKGROUND = "--background" in sys.argv


def autostart_command():
    exe = Path(sys.executable)
    hidden = exe.with_name("pythonw.exe")   # pythonw = Python without a console window
    return f'"{hidden if hidden.exists() else exe}" "{Path(__file__).resolve()}" --background'


if IS_WINDOWS:
    import winreg

    def get_autostart():
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
                winreg.QueryValueEx(k, RUN_NAME)
                return True
        except OSError:
            return False

    def set_autostart(on):
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            if on:
                winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, autostart_command())
            else:
                try:
                    winreg.DeleteValue(k, RUN_NAME)
                except FileNotFoundError:
                    pass
else:
    def get_autostart():
        return FAKE.get("autostart", False)

    def set_autostart(on):
        FAKE["autostart"] = bool(on)
        _log("autostart", bool(on), autostart_command())


def quit_soon():
    """Stop PC Remote (after the phone has had its answer)."""
    def bye():
        time.sleep(0.5)
        release_keys()
        os._exit(0)
    threading.Thread(target=bye, daemon=True).start()


# ==========================================================================
# Sleep timer
# ==========================================================================
TIMER = {"t": None, "action": None, "ends": 0.0}


def set_timer(action, minutes):
    cancel_timer()
    secs = clamp(minutes, 1, 600) * 60
    t = threading.Timer(secs, _timer_fire, args=(action,))
    t.daemon = True
    t.start()
    TIMER.update(t=t, action=action, ends=time.time() + secs)


def _timer_fire(action):
    TIMER.update(t=None, action=None, ends=0.0)
    run_power(action)


def cancel_timer():
    if TIMER["t"]:
        TIMER["t"].cancel()
    TIMER.update(t=None, action=None, ends=0.0)


def timer_info():
    if not TIMER["action"]:
        return None
    return {"action": TIMER["action"], "left": max(0, int(TIMER["ends"] - time.time()))}


# ==========================================================================
# Files sent between phone and PC  (Downloads\PC Remote)
# ==========================================================================
def safe_name(name):
    name = Path(str(name).replace("\\", "/")).name
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    return name[:150] or "file"


def unique_path(folder, name):
    p = folder / name
    stem, suffix, i = p.stem, p.suffix, 1
    while p.exists():
        p = folder / f"{stem} ({i}){suffix}"
        i += 1
    return p


def list_files():
    if not SHARE_DIR.is_dir():
        return []
    files = [f for f in SHARE_DIR.iterdir() if f.is_file() and not f.name.endswith(".part")]
    files.sort(key=lambda f: f.stat().st_mtime, reverse=True)
    return [{"name": f.name, "size": f.stat().st_size, "time": int(f.stat().st_mtime)} for f in files[:300]]


# ==========================================================================
# Custom buttons (saved on the PC, so every phone sees the same ones)
# ==========================================================================
DEFAULT_BUTTONS = [
    {"label": "Discord mute", "kind": "keys", "value": "ctrl+shift+m"},
    {"label": "Screenshot", "kind": "keys", "value": "win+shift+s"},
    {"label": "YouTube", "kind": "url", "value": "https://www.youtube.com"},
]
BUTTON_KINDS = ("keys", "url", "app", "text")


def _clean_button(b):
    if not isinstance(b, dict):
        return None
    label, kind, value = str(b.get("label", "")).strip()[:30], b.get("kind"), str(b.get("value", ""))[:500]
    if not label or kind not in BUTTON_KINDS or not value.strip():
        return None
    return {"label": label, "kind": kind, "value": value}


def load_buttons():
    try:
        data = json.loads(BUTTONS_FILE.read_text(encoding="utf-8"))
        return [b for b in map(_clean_button, data) if b][:60]
    except (OSError, ValueError, TypeError):
        return [dict(b) for b in DEFAULT_BUTTONS]


def save_buttons(items):
    clean = [b for b in map(_clean_button, items if isinstance(items, list) else []) if b][:60]
    BUTTONS_FILE.write_text(json.dumps(clean, indent=1), encoding="utf-8")


def press_combo(combo):
    parts = [p for p in str(combo).lower().replace(" ", "").split("+") if p]
    if not parts:
        return
    *mods, key = parts
    vk = VK.get(key) or MODS.get(key)
    if vk:
        key_tap(vk, [MODS[m] for m in mods if m in MODS])


def run_button(index):
    items = load_buttons()
    if not 0 <= index < len(items):
        return
    b = items[index]
    if b["kind"] == "keys":
        press_combo(b["value"])
    elif b["kind"] == "url":
        if re.match(r"^https?://", b["value"].strip(), re.I):
            open_url(b["value"].strip())
    elif b["kind"] == "app":
        open_app_by_name(b["value"])
    elif b["kind"] == "text":
        type_text(b["value"])


# ==========================================================================
# Commands from the phone (everything is whitelisted)
# ==========================================================================
VK = {
    "enter": 0x0D, "backspace": 0x08, "tab": 0x09, "esc": 0x1B, "space": 0x20,
    "delete": 0x2E, "insert": 0x2D, "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28, "win": 0x5B, "menu": 0x5D,
    "capslock": 0x14, "printscreen": 0x2C, "comma": 0xBC, "period": 0xBE, "minus": 0xBD,
    "equals": 0xBB, "slash": 0xBF, "semicolon": 0xBA, "quote": 0xDE, "backquote": 0xC0,
    "bracketleft": 0xDB, "bracketright": 0xDD, "backslash": 0xDC,
    **{f"f{n}": 0x6F + n for n in range(1, 25)},
    **{c: ord(c.upper()) for c in "abcdefghijklmnopqrstuvwxyz0123456789"},
}
MODS = {"ctrl": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B}
MEDIA = {"playpause": 0xB3, "next": 0xB0, "prev": 0xB1, "stop": 0xB2,
         "volup": 0xAF, "voldown": 0xAE, "mute": 0xAD}
HELD = set()            # keys held down by the game pad
HELD_LOCK = threading.Lock()


def release_keys():
    with HELD_LOCK:
        for vk in list(HELD):
            key_up(vk)
        HELD.clear()


def run_command(c):
    t = c.get("t")
    if t == "move":
        mouse_move(clamp(c.get("dx", 0), -3000, 3000), clamp(c.get("dy", 0), -3000, 3000))
    elif t == "button":
        btn, action = c.get("b", "left"), c.get("a", "click")
        if btn in BTN_NAMES and action in ("click", "double", "down", "up"):
            mouse_button(btn, action)
    elif t == "scroll":
        mouse_scroll(clamp(c.get("dy", 0), -3000, 3000), clamp(c.get("dx", 0), -3000, 3000))
    elif t == "text":
        type_text(str(c.get("s", ""))[:5000])
    elif t == "key":
        k = c.get("k")
        mods = [MODS[m] for m in c.get("mods", []) if m in MODS]
        if k in VK:
            key_tap(VK[k], mods)
    elif t in ("keydown", "keyup"):
        vk = VK.get(c.get("k")) or MODS.get(c.get("k"))
        if vk:
            with HELD_LOCK:
                if t == "keydown" and vk not in HELD:
                    HELD.add(vk)
                    key_down(vk)
                elif t == "keyup" and vk in HELD:
                    HELD.discard(vk)
                    key_up(vk)
    elif t == "release_all":
        release_keys()
    elif t == "media":
        if c.get("k") in MEDIA:
            key_tap(MEDIA[c["k"]])
    elif t == "volume":
        set_volume(c.get("v", 50))
    elif t == "setmute":
        set_mute(c.get("m"))
    elif t == "tap":
        if c.get("b", "left") in ("left", "right"):
            click_at(int(c.get("x", 0)), int(c.get("y", 0)), c.get("b", "left"))
    elif t == "app":
        open_app(c.get("id"))
    elif t == "system":
        if c.get("a") in ("lock", "sleep", "shutdown", "restart", "cancel"):
            if c.get("a") == "cancel":
                cancel_timer()
            run_power(c["a"])
        elif c.get("a") == "screen_off":
            screen_off()
    elif t == "awake":
        set_setting("awake", bool(c.get("on")))
    elif t == "timer":
        if c.get("a") in ("sleep", "shutdown"):
            set_timer(c["a"], c.get("min", 30))
    elif t == "timer_cancel":
        cancel_timer()
    elif t == "clip_set":
        set_clipboard(str(c.get("s", ""))[:100_000])
        if c.get("paste"):
            time.sleep(0.05)
            key_tap(VK["v"], [MODS["ctrl"]])
    elif t == "open_url":
        u = str(c.get("u", "")).strip()
        if re.match(r"^https?://[^\s]+$", u, re.I):
            open_url(u)
    elif t == "open_folder":
        SHARE_DIR.mkdir(parents=True, exist_ok=True)
        open_folder(SHARE_DIR)
    elif t == "win":
        if c.get("a") in ("focus", "close", "minimize", "maximize"):
            window_action(c.get("id"), c["a"])
    elif t == "win_phone":
        try:
            phone_size(float(c.get("aspect", 2)))
        except (TypeError, ValueError):
            pass
    elif t == "win_normal":
        normal_size()
    elif t == "autostart":
        set_autostart(bool(c.get("on")))
    elif t == "quit":
        quit_soon()
    elif t == "button_run":
        run_button(clamp(c.get("i", -1), -1, 1000))
    elif t == "buttons_save":
        save_buttons(c.get("items"))


BTN_NAMES = ("left", "right", "middle")


# ==========================================================================
# Apps (everything in the Start menu, found with PowerShell Get-StartApps)
# ==========================================================================
SKIP_APP = re.compile(r"uninstall|readme|read me|release notes|license|documentation|manual", re.I)
APPS = {}          # id -> {"name", "kind", "target"}
APPS_LOCK = threading.Lock()


def scan_apps():
    found = {}

    def add(name, kind, target):
        if name and target and not SKIP_APP.search(name) and name.lower() not in found:
            found[name.lower()] = {"name": name, "kind": kind, "target": target}

    if IS_WINDOWS:
        ps = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
              "Get-StartApps | Select-Object Name,AppID | ConvertTo-Json -Compress")
        try:
            out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                                 capture_output=True, timeout=60, creationflags=NO_WINDOW).stdout
            data = json.loads(out.decode("utf-8-sig").strip() or "[]")
            for a in ([data] if isinstance(data, dict) else data):
                add(a.get("Name"), "appid", a.get("AppID"))
        except Exception as e:
            print(" Could not list apps with PowerShell:", e)
        if not found:  # fallback: Start menu shortcut files
            for base in (os.environ.get("APPDATA", ""), os.environ.get("PROGRAMDATA", "")):
                root = Path(base) / "Microsoft/Windows/Start Menu/Programs"
                if root.is_dir():
                    for f in root.rglob("*.lnk"):
                        add(f.stem, "file", str(f))
    else:
        for n in ["Calculator", "Chrome", "Discord", "File Explorer", "Notepad",
                  "Settings", "Spotify", "Steam", "Task Manager", "Uninstall Foo"]:
            add(n, "appid", n)

    apps = {str(i): a for i, a in enumerate(sorted(found.values(), key=lambda a: a["name"].lower()))}
    with APPS_LOCK:
        APPS.clear()
        APPS.update(apps)
    return len(apps)


def app_list():
    with APPS_LOCK:
        return [{"id": k, "name": v["name"]} for k, v in APPS.items()]


def open_app(app_id):
    with APPS_LOCK:
        a = APPS.get(str(app_id))
    if not a:
        return
    if not IS_WINDOWS:
        print("[dry-run] open app", a["name"], flush=True)
    elif a["kind"] == "file":
        os.startfile(a["target"])
    else:
        subprocess.Popen(["explorer.exe", "shell:AppsFolder\\" + a["target"]])


def open_app_by_name(name):
    name = str(name).strip().lower()
    with APPS_LOCK:
        items = list(APPS.items())
    for exact in (True, False):
        for k, v in items:
            if (v["name"].lower() == name) if exact else (name in v["name"].lower()):
                return open_app(k)


# ==========================================================================
# QR code (byte mode, error correction M) so the phone can scan to connect
# ==========================================================================
_QR_ECC = [None, 10, 16, 26, 18, 24, 16, 18, 22, 22, 26]      # EC codewords per block, level M
_QR_BLOCKS = [None, 1, 1, 1, 2, 2, 4, 4, 4, 5, 5]               # number of blocks, level M


def _gf_mul(x, y):
    z = 0
    for i in range(7, -1, -1):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> i) & 1) * x
    return z


def _rs_divisor(degree):
    result = [0] * (degree - 1) + [1]
    root = 1
    for _ in range(degree):
        for j in range(degree):
            result[j] = _gf_mul(result[j], root)
            if j + 1 < degree:
                result[j] ^= result[j + 1]
        root = _gf_mul(root, 0x02)
    return result


def _rs_remainder(data, divisor):
    result = [0] * len(divisor)
    for b in data:
        factor = b ^ result.pop(0)
        result.append(0)
        for i, coef in enumerate(divisor):
            result[i] ^= _gf_mul(coef, factor)
    return result


def _qr_raw_modules(ver):
    result = (16 * ver + 128) * ver + 64
    if ver >= 2:
        n = ver // 7 + 2
        result -= (25 * n - 10) * n - 55
        if ver >= 7:
            result -= 36
    return result


def _qr_align(ver):
    if ver == 1:
        return []
    n = ver // 7 + 2
    step = (ver * 8 + n * 3 + 5) // (n * 4 - 4) * 2
    size = ver * 4 + 17
    result = [0] * n
    result[0] = 6
    pos = size - 7
    for i in range(n - 1, 0, -1):
        result[i] = pos
        pos -= step
    return result


def qr_matrix(text):
    data = text.encode("utf-8")
    for ver in range(1, 11):
        cap = _qr_raw_modules(ver) // 8 - _QR_ECC[ver] * _QR_BLOCKS[ver]
        if 4 + (8 if ver < 10 else 16) + len(data) * 8 <= cap * 8:
            break
    else:
        raise ValueError("text too long for QR")
    # --- data bits ---
    bits = [0, 1, 0, 0]
    bits += [(len(data) >> i) & 1 for i in range((8 if ver < 10 else 16) - 1, -1, -1)]
    for byte in data:
        bits += [(byte >> i) & 1 for i in range(7, -1, -1)]
    bits += [0] * min(4, cap * 8 - len(bits))
    bits += [0] * (-len(bits) % 8)
    words = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    pad = 0xEC
    while len(words) < cap:
        words.append(pad)
        pad ^= 0xEC ^ 0x11
    # --- error correction + interleave ---
    nblocks, ecc_len = _QR_BLOCKS[ver], _QR_ECC[ver]
    raw_words = _qr_raw_modules(ver) // 8
    n_short = nblocks - raw_words % nblocks
    short_len = raw_words // nblocks
    div = _rs_divisor(ecc_len)
    blocks, k = [], 0
    for i in range(nblocks):
        dat = words[k:k + short_len - ecc_len + (0 if i < n_short else 1)]
        k += len(dat)
        ecc = _rs_remainder(dat, div)
        if i < n_short:
            dat = dat + [0]
        blocks.append(dat + ecc)
    final = []
    for i in range(len(blocks[0])):
        for j, blk in enumerate(blocks):
            if i != short_len - ecc_len or j >= n_short:
                final.append(blk[i])
    # --- draw ---
    size = ver * 4 + 17
    mod = [[False] * size for _ in range(size)]
    fn = [[False] * size for _ in range(size)]

    def setf(x, y, dark):
        mod[y][x] = dark
        fn[y][x] = True

    for i in range(size):
        setf(6, i, i % 2 == 0)
        setf(i, 6, i % 2 == 0)
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                x, y = cx + dx, cy + dy
                if 0 <= x < size and 0 <= y < size:
                    setf(x, y, max(abs(dx), abs(dy)) not in (2, 4))
    al = _qr_align(ver)
    for i, ax in enumerate(al):
        for j, ay in enumerate(al):
            if (i == 0 and j == 0) or (i == 0 and j == len(al) - 1) or (i == len(al) - 1 and j == 0):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    setf(ax + dx, ay + dy, max(abs(dx), abs(dy)) != 1)

    def draw_format(mask):
        d = (0 << 3) | mask        # level M = 0b00
        rem = d
        for _ in range(10):
            rem = (rem << 1) ^ ((rem >> 9) * 0x537)
        b = ((d << 10) | rem) ^ 0x5412
        bit = lambda i: (b >> i) & 1 == 1
        for i in range(6):
            setf(8, i, bit(i))
        setf(8, 7, bit(6))
        setf(8, 8, bit(7))
        setf(7, 8, bit(8))
        for i in range(9, 15):
            setf(14 - i, 8, bit(i))
        for i in range(8):
            setf(size - 1 - i, 8, bit(i))
        for i in range(8, 15):
            setf(8, size - 15 + i, bit(i))
        setf(8, size - 8, True)

    draw_format(0)
    if ver >= 7:
        rem = ver
        for _ in range(12):
            rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
        vb = (ver << 12) | rem
        for i in range(18):
            dark = (vb >> i) & 1 == 1
            a, b2 = size - 11 + i % 3, i // 3
            setf(a, b2, dark)
            setf(b2, a, dark)
    i = 0
    right = size - 1
    while right >= 1:
        if right == 6:
            right = 5
        for vert in range(size):
            for j in range(2):
                x = right - j
                upward = ((right + 1) & 2) == 0
                y = size - 1 - vert if upward else vert
                if not fn[y][x] and i < len(final) * 8:
                    mod[y][x] = (final[i >> 3] >> (7 - (i & 7))) & 1 == 1
                    i += 1
        right -= 2
    masks = [lambda x, y: (x + y) % 2 == 0, lambda x, y: y % 2 == 0, lambda x, y: x % 3 == 0,
             lambda x, y: (x + y) % 3 == 0, lambda x, y: (x // 3 + y // 2) % 2 == 0,
             lambda x, y: x * y % 2 + x * y % 3 == 0, lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
             lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0]

    def apply(m):
        for y in range(size):
            for x in range(size):
                if not fn[y][x] and masks[m](x, y):
                    mod[y][x] = not mod[y][x]

    def penalty():
        p = 0
        for grid in (mod, [list(c) for c in zip(*mod)]):
            for row in grid:
                run, prev = 0, None
                for v in row:
                    run = run + 1 if v == prev else 1
                    prev = v
                    if run == 5:
                        p += 3
                    elif run > 5:
                        p += 1
                s = "".join("1" if v else "0" for v in row)
                p += 40 * (s.count("1011101" + "0000") + s.count("0000" + "1011101"))
        for y in range(size - 1):
            for x in range(size - 1):
                if mod[y][x] == mod[y][x + 1] == mod[y + 1][x] == mod[y + 1][x + 1]:
                    p += 3
        dark = sum(map(sum, mod))
        p += abs(dark * 20 - size * size * 10) // (size * size) * 10
        return p

    best, best_p = 0, None
    for m in range(8):
        apply(m)
        draw_format(m)
        pen = penalty()
        if best_p is None or pen < best_p:
            best, best_p = m, pen
        apply(m)
    apply(best)
    draw_format(best)
    return mod


def qr_text(text):
    """QR code drawn with block characters, light modules = '█' (for a dark console)."""
    m = qr_matrix(text)
    size, q = len(m), 2
    dark = lambda x, y: 0 <= x < size and 0 <= y < size and m[y][x]
    lines = []
    for y in range(-q, size + q, 2):
        line = ""
        for x in range(-q, size + q):
            top, bottom = not dark(x, y), not dark(x, y + 1) if y + 1 < size + q else False
            line += "█" if top and bottom else "▀" if top else "▄" if bottom else " "
        lines.append("   " + line)
    return "\n".join(lines)


# ==========================================================================
# HTTP + WebSocket server
# ==========================================================================
def load_key():
    # 1) the fixed settings folder, 2) a config.json next to server.py from an older
    # version (moved over, so existing phone links keep working), 3) a brand-new key
    for f in (CONFIG, OLD_CONFIG):
        try:
            key = json.loads(f.read_text())["key"]
            if key:
                if f != CONFIG:
                    CONFIG.write_text(json.dumps({"key": key}))
                return key
        except (OSError, ValueError, KeyError, TypeError):
            pass
    # no look-alike characters (O/0, l/1/I) so it's easy to type on a phone
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    key = "".join(secrets.choice(alphabet) for _ in range(10))
    CONFIG.write_text(json.dumps({"key": key}))
    return key


def get_setting(name, default=None):
    try:
        return json.loads(CONFIG.read_text()).get(name, default)
    except (OSError, ValueError, AttributeError):
        return default


def set_setting(name, value):
    try:
        cfg = json.loads(CONFIG.read_text())
    except (OSError, ValueError):
        cfg = {}
    cfg[name] = value
    CONFIG.write_text(json.dumps(cfg))


def _stay_awake_loop():
    """'Keep the PC awake': stop Windows going to sleep on its own while PC Remote runs,
    so it can always be reached from away. The screen can still turn off."""
    while True:
        if get_setting("awake", False):
            stay_awake_tick()
        time.sleep(30)


def _move_old_buttons():
    if not BUTTONS_FILE.exists() and OLD_BUTTONS.exists() and OLD_BUTTONS != BUTTONS_FILE:
        try:
            BUTTONS_FILE.write_text(OLD_BUTTONS.read_text(encoding="utf-8"), encoding="utf-8")
        except OSError:
            pass


_move_old_buttons()


KEY = load_key()
TYPES = {".html": "text/html; charset=utf-8", ".json": "application/manifest+json",
         ".svg": "image/svg+xml", ".png": "image/png", ".js": "text/javascript"}
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_UPLOAD = 8 * 1024 ** 3


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive = lower latency

    def setup(self):
        super().setup()
        try:  # send small packets right away (smoother mouse)
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass

    def log_message(self, fmt, *args):
        pass  # keep the console quiet

    def _reply(self, code, body=b"", ctype="text/plain", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj):
        self._reply(200, json.dumps(obj).encode(), "application/json")

    def _query(self):
        return {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}

    def _length(self):
        try:
            return max(0, int(self.headers.get("Content-Length", 0) or 0))
        except ValueError:
            return 0

    def _body(self, limit=1_000_000):
        n = self._length()
        if n > limit:
            raise ValueError("too large")
        return self.rfile.read(n) if n else b""

    # ---------------- GET ----------------
    def do_GET(self):
        path, q = urlparse(self.path).path, self._query()
        if path in ("/ws", "/api/file", "/api/art", "/api/shot"):
            if not secrets.compare_digest(q.get("k", ""), KEY):
                return self._reply(403, b"bad key")
            if path == "/ws":
                return self._websocket()
            if path == "/api/shot":   # full-size screenshot, saved on the phone
                data, ctype, _ = capture("window" if q.get("mode") == "window" else "full", 3840, 90)
                name = time.strftime("PC screenshot %Y-%m-%d %H.%M.%S.") + ("png" if ctype == "image/png" else "jpg")
                return self._reply(200, data, ctype, {"Content-Disposition": "attachment; filename*=UTF-8''" + quote(name)})
            if path == "/api/art":
                art = media_art()
                if not art:
                    return self._reply(404)
                ctype = "image/png" if art[:4] == b"\x89PNG" else "image/jpeg"
                return self._reply(200, art, ctype, {"Cache-Control": "max-age=3600"})
            return self._download(q.get("name", ""))
        return self._static(path)

    # --- static files (built in) ---
    def _static(self, path):
        name = "index.html" if path in ("/", "") else path.lstrip("/")
        if name not in ASSETS:
            return self._reply(404, b"not found")
        self._reply(200, base64.b64decode(ASSETS[name]),
                    TYPES.get(Path(name).suffix, "application/octet-stream"))

    def _download(self, name):
        f = (SHARE_DIR / safe_name(name)).resolve()
        if SHARE_DIR.resolve() not in f.parents or not f.is_file():
            return self._reply(404, b"not found")
        self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(f.name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(f.stat().st_size))
        self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(f.name))
        self.end_headers()
        with open(f, "rb") as fh:
            shutil.copyfileobj(fh, self.wfile, 1 << 20)

    # ---------------- WebSocket: low-latency input stream ----------------
    def _websocket(self):
        key = self.headers.get("Sec-WebSocket-Key", "")
        if not key or "websocket" not in self.headers.get("Upgrade", "").lower():
            return self._reply(400, b"websocket expected")
        accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.wfile.flush()
        self.close_connection = True
        try:
            self._ws_loop()
        except (OSError, ValueError, struct.error):
            pass
        finally:
            release_keys()  # never leave a game-pad key stuck down

    def _ws_send(self, opcode, payload=b""):
        n = len(payload)
        head = bytes([0x80 | opcode]) + (bytes([n]) if n < 126 else bytes([126]) + struct.pack(">H", n))
        self.wfile.write(head + payload)

    def _ws_loop(self):
        rf, msg = self.rfile, b""
        while True:
            head = rf.read(2)
            if len(head) < 2:
                return
            fin, op, masked, n = head[0] & 0x80, head[0] & 0x0F, head[1] & 0x80, head[1] & 0x7F
            if n == 126:
                n = struct.unpack(">H", rf.read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", rf.read(8))[0]
            if not masked or n > 2_000_000:
                return
            mask = rf.read(4)
            data = rf.read(n)
            if len(data) < n:
                return
            data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
            if op == 0x8:          # close
                self._ws_send(0x8, data[:2])
                return
            if op == 0x9:          # ping
                self._ws_send(0xA, data)
                continue
            if op in (0x0, 0x1):   # text (or continuation)
                msg += data
                if fin:
                    self._ws_handle(msg)
                    msg = b""

    def _ws_handle(self, raw):
        # Run the commands, then always answer right away with where the pointer is.
        # Answering every message also stops the network from holding back the next
        # small mouse message while it waits for an acknowledgement (Nagle/delayed-ACK).
        try:
            cmds = json.loads(raw or b"[]")
        except ValueError:
            return
        reply = {}
        for c in (cmds if isinstance(cmds, list) else [cmds])[:300]:
            if not isinstance(c, dict):
                continue
            if c.get("t") == "ping":
                reply["pong"] = c.get("id")
                continue
            try:
                run_command(c)
            except Exception as e:
                print(" command failed:", c.get("t"), e)
        try:
            reply["c"] = list(cursor_pos())
        except Exception:
            pass
        self._ws_send(0x1, json.dumps(reply).encode())

    def _run_json(self, raw):
        try:
            cmds = json.loads(raw or b"[]")
        except ValueError:
            return
        for c in (cmds if isinstance(cmds, list) else [cmds])[:300]:
            if isinstance(c, dict):
                try:
                    run_command(c)
                except Exception as e:
                    print(" command failed:", c.get("t"), e)

    # ---------------- POST ----------------
    ROUTES = ("/api", "/api/apps", "/api/screen", "/api/upload", "/api/files", "/api/clipboard",
              "/api/windows", "/api/stats", "/api/media", "/api/buttons", "/api/info",
              "/api/wakeinfo", "/api/wakehelper")

    def do_POST(self):
        path, q = urlparse(self.path).path, self._query()
        if path not in self.ROUTES:
            return self._reply(404)
        if not secrets.compare_digest(self.headers.get("X-Key", ""), KEY):
            if self._length() < 1_000_000:
                self.rfile.read(self._length())
            else:
                self.close_connection = True
            return self._reply(403, b"bad key")
        if path == "/api/upload":
            return self._upload(q.get("name", "file"))
        try:
            body = self._body()
        except ValueError:
            self.close_connection = True
            return self._reply(413, b"too large")
        try:
            if path == "/api":
                self._run_json(body)
                return self._reply(200, b"ok")
            if path == "/api/screen":
                return self._screen(q)
            if path == "/api/apps":
                if q.get("refresh"):
                    scan_apps()
                return self._json(app_list())
            if path == "/api/files":
                return self._json({"folder": str(SHARE_DIR), "files": list_files()})
            if path == "/api/clipboard":
                return self._json({"text": get_clipboard()[:100_000]})
            if path == "/api/windows":
                return self._json(list_windows())
            if path == "/api/stats":
                return self._json(stats())
            if path == "/api/media":
                try:
                    vol, muted = get_volume()
                except Exception:
                    vol, muted = None, False
                return self._json({"volume": vol, "muted": muted, "now": media_now()})
            if path == "/api/buttons":
                return self._json(load_buttons())
            if path == "/api/info":
                return self._json({"name": socket.gethostname(), "version": VERSION,
                                   "dryRun": not IS_WINDOWS, "autostart": get_autostart(),
                                   "background": BACKGROUND, "away": AWAY.get("url"),
                                   "home": f"http://{lan_ip()}:{PORT}/?k={KEY}",
                                   "awake": bool(get_setting("awake", False)),
                                   "wake": get_setting("wake")})
            if path == "/api/wakeinfo":    # what a Wake PC helper needs, plus a readiness check
                return self._json(wake_info())
            if path == "/api/wakehelper":  # a Wake PC helper tells us its page link
                d = json.loads(body or b"{}")
                clean = lambda u: u if isinstance(u, str) and re.match(r"https?://[^\s]{1,300}$", u) else None
                helper = {"url": clean(d.get("url")), "away": clean(d.get("away")),
                          "host": str(d.get("host") or "")[:60], "seen": int(time.time())}
                if not helper["url"]:
                    return self._reply(400, b"bad url")
                set_setting("wake", helper)
                return self._json({"ok": True})
        except Exception as e:
            return self._reply(500, str(e).encode())

    def _screen(self, q):
        mode = "window" if q.get("mode", "window") == "window" else "full"
        data, ctype, rect = capture(mode, clamp(q.get("w", "1280"), 200, 2560))
        headers = {"X-Rect": ",".join(map(str, rect))}
        try:
            headers["X-Cursor"] = ",".join(map(str, cursor_pos()))
        except Exception:
            pass
        self._reply(200, data, ctype, headers)

    def _upload(self, name):
        n = self._length()
        if n <= 0 or n > MAX_UPLOAD:
            self.close_connection = True
            return self._reply(413, b"file too large (max 8 GB)")
        SHARE_DIR.mkdir(parents=True, exist_ok=True)
        dest = unique_path(SHARE_DIR, safe_name(name))
        part = dest.with_name(dest.name + ".part")
        left = n
        try:
            with open(part, "wb") as f:
                while left:
                    chunk = self.rfile.read(min(1 << 20, left))
                    if not chunk:
                        break
                    f.write(chunk)
                    left -= len(chunk)
            if left:
                raise OSError("upload interrupted")
            part.rename(dest)
        except OSError as e:
            part.unlink(missing_ok=True)
            self.close_connection = True
            return self._reply(400, str(e).encode())
        print(f" Received {dest.name} ({n // 1024} KB) -> {SHARE_DIR}", flush=True)
        self._json({"name": dest.name})


def tailscale_ip():
    """This PC's Tailscale address (100.64.x.x - 100.127.x.x), if Tailscale is installed and on.
    With it, the phone can reach PC Remote from anywhere, over mobile data, privately."""
    def is_ts(ip):
        try:
            a, b = (int(x) for x in ip.split(".")[:2])
            return a == 100 and 64 <= b <= 127
        except ValueError:
            return False
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if is_ts(ip):
                return ip
    except OSError:
        pass
    if IS_WINDOWS:   # ask the Tailscale app itself
        for exe in ("tailscale", os.path.expandvars(r"%ProgramFiles%\Tailscale\tailscale.exe")):
            try:
                out = subprocess.run([exe, "ip", "-4"], capture_output=True, timeout=4,
                                     creationflags=NO_WINDOW).stdout.decode().split()
                if out and is_ts(out[0]):
                    return out[0]
            except (OSError, subprocess.SubprocessError):
                pass
    return None


# --------------------------------------------------------------------------
# Wake PC (Wake-on-LAN). A PC that is off can't run PC Remote, so a small
# helper (wake_helper.py) on an always-on device at home sends the "magic
# packet" that turns it on. The PC tells the helper its network card
# addresses (MAC) and the phone app whether Windows is set up for it.
# --------------------------------------------------------------------------
SKIP_ADAPTER = re.compile(r"bluetooth|virtual|vpn|tailscale|wintun|hyper-v|vmware|virtualbox|tap-|loopback|wan miniport", re.I)
WAKE_CACHE = {"t": 0.0, "info": None}


def _adapters():
    """The PC's real network cards: [{"name", "desc", "mac", "wired", "connected"}]."""
    if not IS_WINDOWS:   # dry run: pretend
        return [{"name": "Ethernet", "desc": "Fake Ethernet Controller", "mac": "AA:BB:CC:DD:EE:01",
                 "wired": True, "connected": True},
                {"name": "Wi-Fi", "desc": "Fake Wi-Fi 6 Adapter", "mac": "AA:BB:CC:DD:EE:02",
                 "wired": False, "connected": True}]
    out = []
    try:
        # columns: connection name, adapter, MAC, transport (or "Media disconnected")
        raw = subprocess.run(["getmac", "/fo", "csv", "/v", "/nh"], capture_output=True, timeout=8,
                             creationflags=NO_WINDOW).stdout.decode(errors="replace")
    except (OSError, subprocess.SubprocessError):
        return out
    for line in raw.splitlines():
        cols = [c.strip().strip('"') for c in line.split('","')]
        if len(cols) < 4 or not re.match(r"^([0-9A-F]{2}-){5}[0-9A-F]{2}$", cols[2], re.I):
            continue
        name, desc, mac, transport = cols[:4]
        if SKIP_ADAPTER.search(name + " " + desc):
            continue
        wireless = re.search(r"wi-?fi|wireless|wlan|802\.11", name + " " + desc, re.I)
        out.append({"name": name, "desc": desc, "mac": mac.replace("-", ":").upper(),
                    "wired": not wireless, "connected": "disconnected" not in transport.lower()})
    return out


def _wake_armed():
    """Names of devices Windows lets wake the PC (None if it can't tell)."""
    if not IS_WINDOWS:
        return ["Fake Ethernet Controller"]
    try:
        raw = subprocess.run(["powercfg", "/devicequery", "wake_armed"], capture_output=True, timeout=8,
                             creationflags=NO_WINDOW).stdout.decode(errors="replace")
        return [l.strip() for l in raw.splitlines() if l.strip() and l.strip().upper() != "NONE"]
    except (OSError, subprocess.SubprocessError):
        return None


def _fast_startup():
    """True if Windows Fast Startup is on (it stops Wake-on-LAN from a full shutdown)."""
    if not IS_WINDOWS:
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SYSTEM\CurrentControlSet\Control\Session Manager\Power") as k:
            return bool(winreg.QueryValueEx(k, "HiberbootEnabled")[0])
    except OSError:
        return None


def wake_info():
    if WAKE_CACHE["info"] and time.time() - WAKE_CACHE["t"] < 60:
        return WAKE_CACHE["info"]
    armed = _wake_armed()
    adapters = _adapters()
    for a in adapters:
        a["armed"] = None if armed is None else any(a["desc"].lower() == d.lower() for d in armed)
    info = {"name": socket.gethostname(), "ip": lan_ip(), "port": PORT, "adapters": adapters,
            "fastStartup": _fast_startup(), "wiredConnected": any(a["wired"] and a["connected"] for a in adapters)}
    WAKE_CACHE.update(t=time.time(), info=info)
    return info


def away_url():
    ip = tailscale_ip()
    return f"http://{ip}:{PORT}/?k={KEY}" if ip else None


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))  # no packets are sent
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def show_connect_info(url, intro=" Scan this with your phone camera (phone on the same Wi-Fi):"):
    if intro:
        print(intro + "\n")
    try:
        print(qr_text(url))
    except (UnicodeEncodeError, ValueError):
        pass
    print("\n Or type this link into your phone's browser:\n")
    print("   " + url + "\n")


AWAY = {}   # the away-from-home (Tailscale) link, checked now and then


def _watch_tailscale():
    while True:
        AWAY["url"] = away_url()
        time.sleep(60)


def main():
    url = f"http://{lan_ip()}:{PORT}/?k={KEY}"
    AWAY["url"] = away_url()
    threading.Thread(target=_watch_tailscale, daemon=True).start()
    threading.Thread(target=_stay_awake_loop, daemon=True).start()
    try:
        server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    except OSError:
        if BACKGROUND:   # started at sign-in, but it's already running: nothing to do
            return
        print("=" * 62)
        print(" PC Remote is already running" + (" in the background." if get_autostart() else "."))
        show_connect_info(url)
        if AWAY.get("url"):
            print(" Away from home (Tailscale on, Wi-Fi or mobile data):\n")
            show_connect_info(AWAY["url"], intro="")
        print(" (To stop it: phone app > More > Settings > Stop PC Remote.)")
        print("=" * 62)
        try:
            input("\n Press Enter to close this window...")
        except (EOFError, RuntimeError):
            pass
        return
    n_apps = scan_apps()
    if BACKGROUND:       # hidden: no window to print to
        try:
            server.serve_forever()
        finally:
            release_keys()
        return
    print("=" * 62)
    print(" PC Remote " + VERSION + " is running" + ("" if IS_WINDOWS else "  (DRY RUN - not Windows)"))
    show_connect_info(url)
    print(f" Then add it to your Home Screen.   Apps found: {n_apps}")
    if AWAY.get("url"):
        print("-" * 62)
        print(" AWAY FROM HOME (Tailscale is on). Scan this with your phone and add")
        print(" it to the Home Screen too. With Tailscale on, it works anywhere,")
        print(" on Wi-Fi or mobile data:\n")
        show_connect_info(AWAY["url"], intro="")
    else:
        print(" Away from home: install Tailscale (free) on this PC and your phone.")
    print("-" * 62)
    print(f" Files from your phone go to: {SHARE_DIR}")
    if not DPI_OK:
        print(" Note: display scaling could not be set; screen taps may be slightly off.")
    if get_autostart():
        print(" Starts automatically (hidden) when you sign in to Windows.")
    else:
        print(" Tip: to start it automatically with the PC, turn on")
        print("      phone app > More > Settings > Start when the PC turns on.")
    print(" Keep this window open. Press Ctrl+C to stop.")
    print("=" * 62, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


# Phone app files (built in, so this is the only file you need)
ASSETS = {
 "index.html": "PCFkb2N0eXBlIGh0bWw+CjxodG1sIGxhbmc9ImVuIj4KPGhlYWQ+CjxtZXRhIGNoYXJzZXQ9InV0Zi04Ij4KPG1ldGEgbmFtZT0idmlld3BvcnQiIGNvbnRlbnQ9IndpZHRoPWRldmljZS13aWR0aCwgaW5pdGlhbC1zY2FsZT0xLCBtYXhpbXVtLXNjYWxlPTEsIHVzZXItc2NhbGFibGU9bm8sIHZpZXdwb3J0LWZpdD1jb3ZlciI+CjxtZXRhIG5hbWU9ImFwcGxlLW1vYmlsZS13ZWItYXBwLWNhcGFibGUiIGNvbnRlbnQ9InllcyI+CjxtZXRhIG5hbWU9Im1vYmlsZS13ZWItYXBwLWNhcGFibGUiIGNvbnRlbnQ9InllcyI+CjxtZXRhIG5hbWU9ImFwcGxlLW1vYmlsZS13ZWItYXBwLXN0YXR1cy1iYXItc3R5bGUiIGNvbnRlbnQ9ImJsYWNrLXRyYW5zbHVjZW50Ij4KPG1ldGEgbmFtZT0iYXBwbGUtbW9iaWxlLXdlYi1hcHAtdGl0bGUiIGNvbnRlbnQ9IlBDIFJlbW90ZSI+CjxtZXRhIG5hbWU9InRoZW1lLWNvbG9yIiBjb250ZW50PSIjMTExMzE3Ij4KPCEtLSB0ZWxsIFNhbXN1bmcgSW50ZXJuZXQgLyBDaHJvbWUgdGhlIHBhZ2UgaXMgYWxyZWFkeSBkYXJrLCBzbyB0aGVpciBmb3JjZWQgImRhcmsgbW9kZSIgbGVhdmVzIGl0IGFsb25lIC0tPgo8bWV0YSBuYW1lPSJjb2xvci1zY2hlbWUiIGNvbnRlbnQ9ImRhcmsiPgo8bWV0YSBuYW1lPSJkYXJrcmVhZGVyLWxvY2siPgo8bGluayByZWw9Im1hbmlmZXN0IiBocmVmPSJtYW5pZmVzdC5qc29uIj4KPGxpbmsgcmVsPSJpY29uIiBocmVmPSJpY29uLnN2ZyI+CjxsaW5rIHJlbD0iYXBwbGUtdG91Y2gtaWNvbiIgaHJlZj0iYXBwbGUtdG91Y2gtaWNvbi5wbmciPgo8dGl0bGU+UEMgUmVtb3RlPC90aXRsZT4KPHN0eWxlPgogIDpyb290IHsKICAgIC0tYmc6ICMxMTEzMTc7IC0tcGFuZWw6ICMxYjFlMjQ7IC0tYnRuOiAjMjYyYTMyOyAtLWJ0bi1vbjogIzNhN2FmZTsgLS1saW5lOiAjMmYzNDNkOwogICAgLS10ZXh0OiAjZThlYWVmOyAtLW11dGVkOiAjOGI5MTljOyAtLWRhbmdlcjogI2U1NDg0ZDsgLS1vazogIzMwYTQ2YzsgLS1yYWRpdXM6IDE0cHg7CiAgICBjb2xvci1zY2hlbWU6IGRhcms7CiAgfQogICogeyBib3gtc2l6aW5nOiBib3JkZXItYm94OyAtd2Via2l0LXRhcC1oaWdobGlnaHQtY29sb3I6IHRyYW5zcGFyZW50OyB9CiAgaHRtbCwgYm9keSB7IG1hcmdpbjogMDsgaGVpZ2h0OiAxMDAlOyBiYWNrZ3JvdW5kOiB2YXIoLS1iZyk7IGNvbG9yOiB2YXIoLS10ZXh0KTsKICAgIGZvbnQ6IDE2cHggLWFwcGxlLXN5c3RlbSwgc3lzdGVtLXVpLCAiU2Ftc3VuZyBPbmUiLCAiU2Ftc3VuZ09uZSIsIFJvYm90bywgc2Fucy1zZXJpZjsKICAgIG92ZXJzY3JvbGwtYmVoYXZpb3I6IG5vbmU7ICAvKiBubyBwdWxsLXRvLXJlZnJlc2ggd2hpbGUgdXNpbmcgdGhlIHRyYWNrcGFkICovCiAgICAtd2Via2l0LXRleHQtc2l6ZS1hZGp1c3Q6IDEwMCU7IHRleHQtc2l6ZS1hZGp1c3Q6IDEwMCU7IH0KICBodG1sLCBib2R5IHsgaGVpZ2h0OiAxMDBkdmg7IH0gIC8qIGZpdCBiZXR3ZWVuIG1vYmlsZSBicm93c2VyIGJhcnMgKi8KICBodG1sIHsgb3ZlcmZsb3c6IGhpZGRlbjsgfQogIGJvZHkgeyBkaXNwbGF5OiBmbGV4OyBmbGV4LWRpcmVjdGlvbjogY29sdW1uOyBwYWRkaW5nOiBlbnYoc2FmZS1hcmVhLWluc2V0LXRvcCkgMCBlbnYoc2FmZS1hcmVhLWluc2V0LWJvdHRvbSk7CiAgICB1c2VyLXNlbGVjdDogbm9uZTsgLXdlYmtpdC11c2VyLXNlbGVjdDogbm9uZTsgfQogIGhlYWRlciB7IGRpc3BsYXk6IGZsZXg7IGFsaWduLWl0ZW1zOiBjZW50ZXI7IGp1c3RpZnktY29udGVudDogc3BhY2UtYmV0d2VlbjsgcGFkZGluZzogMTBweCAxNnB4OyBnYXA6IDEwcHg7IH0KICBoZWFkZXIgaDEgeyBmb250LXNpemU6IDE3cHg7IG1hcmdpbjogMDsgZm9udC13ZWlnaHQ6IDYwMDsgd2hpdGUtc3BhY2U6IG5vd3JhcDsgb3ZlcmZsb3c6IGhpZGRlbjsgdGV4dC1vdmVyZmxvdzogZWxsaXBzaXM7IH0KICAjcGNOYW1lIHsgY29sb3I6IHZhcigtLW11dGVkKTsgZm9udC13ZWlnaHQ6IDUwMDsgZm9udC1zaXplOiAxNHB4OyBtYXJnaW4tbGVmdDogNHB4OyB9CiAgI3N0YXR1cyB7IGZvbnQtc2l6ZTogMTNweDsgY29sb3I6IHZhcigtLW11dGVkKTsgZGlzcGxheTogZmxleDsgYWxpZ24taXRlbXM6IGNlbnRlcjsgZ2FwOiA2cHg7IGZsZXg6IG5vbmU7IH0KICAjc3RhdHVzOjpiZWZvcmUgeyBjb250ZW50OiAiIjsgd2lkdGg6IDhweDsgaGVpZ2h0OiA4cHg7IGJvcmRlci1yYWRpdXM6IDUwJTsgYmFja2dyb3VuZDogdmFyKC0tbXV0ZWQpOyB9CiAgI3N0YXR1cy5vazo6YmVmb3JlIHsgYmFja2dyb3VuZDogdmFyKC0tb2spOyB9CiAgI3N0YXR1cy5lcnI6OmJlZm9yZSB7IGJhY2tncm91bmQ6IHZhcigtLWRhbmdlcik7IH0KICAvKiBXaS1GaSAvIFZQTiBzd2l0Y2ggKi8KICAjbmV0UGlsbCB7IGJhY2tncm91bmQ6IHZhcigtLWJ0bik7IGNvbG9yOiB2YXIoLS10ZXh0KTsgYm9yZGVyOiAwOyBib3JkZXItcmFkaXVzOiA5OTlweDsgZm9udDogaW5oZXJpdDsKICAgIGZvbnQtc2l6ZTogMTNweDsgZm9udC13ZWlnaHQ6IDYwMDsgcGFkZGluZzogNnB4IDExcHg7IHdoaXRlLXNwYWNlOiBub3dyYXA7IH0KICAjbmV0UGlsbC52cG4geyBiYWNrZ3JvdW5kOiByZ2JhKDQ4LCAxNjQsIDEwOCwgLjE4KTsgY29sb3I6ICM1ZmQ0OWE7IH0KICAjbmV0QmFyIHsgZGlzcGxheTogZmxleDsgYWxpZ24taXRlbXM6IGNlbnRlcjsganVzdGlmeS1jb250ZW50OiBzcGFjZS1iZXR3ZWVuOyBnYXA6IDEwcHg7IG1hcmdpbjogMCAxNnB4IDEwcHg7CiAgICBiYWNrZ3JvdW5kOiAjM2EyYTFhOyBjb2xvcjogI2ZmZDZhMzsgYm9yZGVyLXJhZGl1czogMTJweDsgcGFkZGluZzogMTBweCAxMnB4OyBmb250LXNpemU6IDE0cHg7IH0KICAjbmV0QmFyW2hpZGRlbl0sICNuZXRQaWxsW2hpZGRlbl0sICNuZXRCYXIgYnV0dG9uW2hpZGRlbl0geyBkaXNwbGF5OiBub25lOyB9CiAgI25ldEJhciBidXR0b24geyBiYWNrZ3JvdW5kOiB2YXIoLS1idG4tb24pOyBjb2xvcjogI2ZmZjsgYm9yZGVyOiAwOyBib3JkZXItcmFkaXVzOiAxMHB4OyBmb250OiBpbmhlcml0OwogICAgZm9udC1zaXplOiAxNHB4OyBmb250LXdlaWdodDogNjAwOyBwYWRkaW5nOiA4cHggMTJweDsgd2hpdGUtc3BhY2U6IG5vd3JhcDsgfQogIG1haW4geyBmbGV4OiAxOyBkaXNwbGF5OiBmbGV4OyBmbGV4LWRpcmVjdGlvbjogY29sdW1uOyBtaW4taGVpZ2h0OiAwOyBwYWRkaW5nOiAwIDE2cHg7IH0KICAudmlldyB7IGRpc3BsYXk6IG5vbmU7IGZsZXg6IDE7IGZsZXgtZGlyZWN0aW9uOiBjb2x1bW47IGdhcDogMTJweDsgbWluLWhlaWdodDogMDsgb3ZlcmZsb3cteTogYXV0bzsKICAgIHBhZGRpbmctYm90dG9tOiAxMnB4OyAtd2Via2l0LW92ZXJmbG93LXNjcm9sbGluZzogdG91Y2g7IH0KICAudmlldy5hY3RpdmUgeyBkaXNwbGF5OiBmbGV4OyB9CiAgLyogb24gbG9uZyBwYWdlcywgc2Nyb2xsIGluc3RlYWQgb2Ygc3F1YXNoaW5nIGJveGVzICh6ZXJvIHNwZWNpZmljaXR5OiBhbnl0aGluZyB0aGF0IHNldHMgZmxleCB3aW5zKSAqLwogIDp3aGVyZSgudmlldyA+ICopIHsgZmxleC1zaHJpbms6IDA7IH0KICBuYXYgeyBkaXNwbGF5OiBncmlkOyBncmlkLXRlbXBsYXRlLWNvbHVtbnM6IHJlcGVhdCg2LCAxZnIpOyBib3JkZXItdG9wOiAxcHggc29saWQgIzJhMmUzNjsgYmFja2dyb3VuZDogIzE1MTcxYzsKICAgIHBhZGRpbmc6IDRweCA0cHggMnB4OyB9CiAgbmF2IGJ1dHRvbiB7IGJhY2tncm91bmQ6IG5vbmU7IGJvcmRlcjogMDsgY29sb3I6IHZhcigtLW11dGVkKTsgcGFkZGluZzogOXB4IDAgMTBweDsgZm9udC1zaXplOiAxMi41cHg7IGZvbnQtd2VpZ2h0OiA1MDA7CiAgICBkaXNwbGF5OiBmbGV4OyBmbGV4LWRpcmVjdGlvbjogY29sdW1uOyBhbGlnbi1pdGVtczogY2VudGVyOyBnYXA6IDVweDsgZm9udC1mYW1pbHk6IGluaGVyaXQ7IG1pbi1oZWlnaHQ6IDY4cHg7CiAgICBib3JkZXItcmFkaXVzOiAxNHB4OyB9CiAgbmF2IGJ1dHRvbiBzcGFuIHsgZm9udC1zaXplOiAyOHB4OyBsaW5lLWhlaWdodDogMTsgfQogIG5hdiBidXR0b24uYWN0aXZlIHsgY29sb3I6IHZhcigtLWJ0bi1vbik7IGJhY2tncm91bmQ6IHJnYmEoNTgsIDEyMiwgMjU0LCAuMTQpOyB9CgogIC5rIHsgYmFja2dyb3VuZDogdmFyKC0tYnRuKTsgY29sb3I6IHZhcigtLXRleHQpOyBib3JkZXI6IDA7IGJvcmRlci1yYWRpdXM6IHZhcigtLXJhZGl1cyk7CiAgICBmb250LXNpemU6IDE2cHg7IHBhZGRpbmc6IDE0cHggOHB4OyBtaW4taGVpZ2h0OiA1MnB4OyBmb250LWZhbWlseTogaW5oZXJpdDsgfQogIC5rOmFjdGl2ZSwgLmsub24geyBiYWNrZ3JvdW5kOiB2YXIoLS1idG4tb24pOyB9CiAgLmsuZGFuZ2VyIHsgY29sb3I6ICNmZjhhOGQ7IH0KICAuay5iaWcgeyBmb250LXNpemU6IDI2cHg7IH0KICAuay5wcmltYXJ5IHsgYmFja2dyb3VuZDogdmFyKC0tYnRuLW9uKTsgfQogIC5rLnNtYWxsIHsgbWluLWhlaWdodDogNDBweDsgcGFkZGluZzogOHB4IDEycHg7IGZvbnQtc2l6ZTogMTRweDsgfQogIC5rOmRpc2FibGVkIHsgb3BhY2l0eTogLjQ1OyB9CiAgLnJvdyB7IGRpc3BsYXk6IGdyaWQ7IGdhcDogMTBweDsgZ3JpZC10ZW1wbGF0ZS1jb2x1bW5zOiByZXBlYXQodmFyKC0tbiwgMyksIDFmcik7IH0KICAuZmllbGQgeyB3aWR0aDogMTAwJTsgYmFja2dyb3VuZDogdmFyKC0tcGFuZWwpOyBjb2xvcjogdmFyKC0tdGV4dCk7IGJvcmRlcjogMXB4IHNvbGlkIHZhcigtLWxpbmUpOwogICAgYm9yZGVyLXJhZGl1czogdmFyKC0tcmFkaXVzKTsgcGFkZGluZzogMTJweCAxNHB4OyBmb250OiBpbmhlcml0OyBmb250LXNpemU6IDE2cHg7IG91dGxpbmU6IG5vbmU7CiAgICB1c2VyLXNlbGVjdDogdGV4dDsgLXdlYmtpdC11c2VyLXNlbGVjdDogdGV4dDsgfQogIC5maWVsZDpmb2N1cyB7IGJvcmRlci1jb2xvcjogdmFyKC0tYnRuLW9uKTsgfQogIHRleHRhcmVhLmZpZWxkIHsgcmVzaXplOiBub25lOyBtaW4taGVpZ2h0OiA5MHB4OyB9CiAgc2VsZWN0LmZpZWxkIHsgYXBwZWFyYW5jZTogbm9uZTsgLXdlYmtpdC1hcHBlYXJhbmNlOiBub25lOyB9CiAgcC5oaW50LCAuaGludCB7IGNvbG9yOiB2YXIoLS1tdXRlZCk7IGZvbnQtc2l6ZTogMTNweDsgbWFyZ2luOiAwOyBsaW5lLWhlaWdodDogMS40NTsgfQogIGgyIHsgZm9udC1zaXplOiAxM3B4OyB0ZXh0LXRyYW5zZm9ybTogdXBwZXJjYXNlOyBsZXR0ZXItc3BhY2luZzogLjA2ZW07IGNvbG9yOiB2YXIoLS1tdXRlZCk7IG1hcmdpbjogNnB4IDAgMDsgfQogIC5jYXJkIHsgYmFja2dyb3VuZDogdmFyKC0tcGFuZWwpOyBib3JkZXItcmFkaXVzOiB2YXIoLS1yYWRpdXMpOyBwYWRkaW5nOiAxNHB4OyB9CiAgLnNsaWRlciB7IGRpc3BsYXk6IGZsZXg7IGFsaWduLWl0ZW1zOiBjZW50ZXI7IGdhcDogMTBweDsgY29sb3I6IHZhcigtLW11dGVkKTsgZm9udC1zaXplOiAxM3B4OyB9CiAgLnNsaWRlciBpbnB1dCB7IGZsZXg6IDE7IH0KICBpbnB1dFt0eXBlPXJhbmdlXSB7IGFjY2VudC1jb2xvcjogdmFyKC0tYnRuLW9uKTsgfQoKICAvKiBzdWItcGFnZXMgdW5kZXIgIk1vcmUiICovCiAgLnN1YmhlYWQgeyBkaXNwbGF5OiBmbGV4OyBhbGlnbi1pdGVtczogY2VudGVyOyBnYXA6IDZweDsgbWFyZ2luLXRvcDogLTJweDsgfQogIC5zdWJoZWFkIC5iYWNrIHsgYmFja2dyb3VuZDogbm9uZTsgYm9yZGVyOiAwOyBjb2xvcjogdmFyKC0tYnRuLW9uKTsgZm9udDogaW5oZXJpdDsgZm9udC1zaXplOiAxNnB4OyBwYWRkaW5nOiA2cHggOHB4IDZweCAwOyB9CiAgLnN1YmhlYWQgaDMgeyBtYXJnaW46IDA7IGZvbnQtc2l6ZTogMThweDsgZm9udC13ZWlnaHQ6IDYwMDsgfQogIC50aWxlcyB7IGRpc3BsYXk6IGdyaWQ7IGdyaWQtdGVtcGxhdGUtY29sdW1uczogcmVwZWF0KDMsIDFmcik7IGdhcDogMTBweDsgfQogIC50aWxlIHsgYmFja2dyb3VuZDogdmFyKC0tYnRuKTsgYm9yZGVyOiAwOyBib3JkZXItcmFkaXVzOiB2YXIoLS1yYWRpdXMpOyBjb2xvcjogdmFyKC0tdGV4dCk7IGZvbnQ6IGluaGVyaXQ7CiAgICBmb250LXNpemU6IDEzcHg7IHBhZGRpbmc6IDE0cHggNnB4IDEycHg7IGRpc3BsYXk6IGZsZXg7IGZsZXgtZGlyZWN0aW9uOiBjb2x1bW47IGFsaWduLWl0ZW1zOiBjZW50ZXI7IGdhcDogNnB4OyB9CiAgLnRpbGUgc3BhbiB7IGZvbnQtc2l6ZTogMjZweDsgbGluZS1oZWlnaHQ6IDE7IH0KICAudGlsZTphY3RpdmUgeyBiYWNrZ3JvdW5kOiB2YXIoLS1idG4tb24pOyB9CgogIC8qIGxpc3RzICovCiAgLmxpc3QgeyBkaXNwbGF5OiBmbGV4OyBmbGV4LWRpcmVjdGlvbjogY29sdW1uOyBnYXA6IDhweDsgfQogIC5pdGVtIHsgZGlzcGxheTogZmxleDsgYWxpZ24taXRlbXM6IGNlbnRlcjsgZ2FwOiAxMnB4OyBiYWNrZ3JvdW5kOiB2YXIoLS1idG4pOyBib3JkZXItcmFkaXVzOiB2YXIoLS1yYWRpdXMpOwogICAgcGFkZGluZzogOHB4IDhweCA4cHggMTBweDsgdHJhbnNpdGlvbjogYmFja2dyb3VuZCAuMnM7IG1pbi1oZWlnaHQ6IDU2cHg7IH0KICAuaXRlbSAubWFpbiB7IGZsZXg6IDE7IGRpc3BsYXk6IGZsZXg7IGFsaWduLWl0ZW1zOiBjZW50ZXI7IGdhcDogMTJweDsgYmFja2dyb3VuZDogbm9uZTsgYm9yZGVyOiAwOyBjb2xvcjogdmFyKC0tdGV4dCk7CiAgICBmb250OiBpbmhlcml0OyB0ZXh0LWFsaWduOiBsZWZ0OyBwYWRkaW5nOiA0cHggMDsgbWluLXdpZHRoOiAwOyB0ZXh0LWRlY29yYXRpb246IG5vbmU7IH0KICAuaXRlbSAudHh0IHsgbWluLXdpZHRoOiAwOyBkaXNwbGF5OiBmbGV4OyBmbGV4LWRpcmVjdGlvbjogY29sdW1uOyB9CiAgLml0ZW0gLnR4dCBiLCAuaXRlbSAudHh0IHNtYWxsLCAuaXRlbSAub25lIHsgb3ZlcmZsb3c6IGhpZGRlbjsgdGV4dC1vdmVyZmxvdzogZWxsaXBzaXM7IHdoaXRlLXNwYWNlOiBub3dyYXA7IH0KICAuaXRlbSAudHh0IGIgeyBmb250LXdlaWdodDogNjAwOyB9CiAgLml0ZW0gLnR4dCBzbWFsbCB7IGNvbG9yOiB2YXIoLS1tdXRlZCk7IGZvbnQtc2l6ZTogMTNweDsgbWFyZ2luLXRvcDogMnB4OyB9CiAgLml0ZW0uZmxhc2ggeyBiYWNrZ3JvdW5kOiB2YXIoLS1idG4tb24pOyB9CiAgLmljb24tYnRuIHsgYmFja2dyb3VuZDogbm9uZTsgYm9yZGVyOiAwOyBjb2xvcjogdmFyKC0tbXV0ZWQpOyBmb250LXNpemU6IDIwcHg7IHBhZGRpbmc6IDhweCAxMHB4OyBmb250LWZhbWlseTogaW5oZXJpdDsgfQogIC5hdmF0YXIgeyB3aWR0aDogMzhweDsgaGVpZ2h0OiAzOHB4OyBib3JkZXItcmFkaXVzOiAxMHB4OyBmbGV4OiBub25lOyBkaXNwbGF5OiBncmlkOyBwbGFjZS1pdGVtczogY2VudGVyOwogICAgZm9udC13ZWlnaHQ6IDcwMDsgZm9udC1zaXplOiAxN3B4OyBjb2xvcjogI2ZmZjsgfQogIC5zdGFyIHsgYmFja2dyb3VuZDogbm9uZTsgYm9yZGVyOiAwOyBmb250LXNpemU6IDIycHg7IGNvbG9yOiAjNGE0ZjU5OyBwYWRkaW5nOiA2cHggOHB4OyB9CiAgLnN0YXIub24geyBjb2xvcjogI2Y1YzU0MjsgfQoKICAvKiB0cmFja3BhZCAqLwogICNwYWQgeyBmbGV4OiAxOyBiYWNrZ3JvdW5kOiB2YXIoLS1wYW5lbCk7IGJvcmRlci1yYWRpdXM6IHZhcigtLXJhZGl1cyk7IHRvdWNoLWFjdGlvbjogbm9uZTsKICAgIGRpc3BsYXk6IGZsZXg7IGFsaWduLWl0ZW1zOiBjZW50ZXI7IGp1c3RpZnktY29udGVudDogY2VudGVyOyBjb2xvcjogIzRhNGY1OTsgZm9udC1zaXplOiAxNHB4OwogICAgdGV4dC1hbGlnbjogY2VudGVyOyBsaW5lLWhlaWdodDogMS42OyBtaW4taGVpZ2h0OiAxNDBweDsgfQoKICAvKiBrZXlib2FyZCAqLwogICN0eXBlciB7IHdpZHRoOiAxMDAlOyBiYWNrZ3JvdW5kOiB2YXIoLS1wYW5lbCk7IGNvbG9yOiB2YXIoLS10ZXh0KTsgYm9yZGVyOiAxcHggc29saWQgdmFyKC0tbGluZSk7CiAgICBib3JkZXItcmFkaXVzOiB2YXIoLS1yYWRpdXMpOyBwYWRkaW5nOiAxNHB4OyBmb250LXNpemU6IDE4cHg7IG1pbi1oZWlnaHQ6IDUycHg7IG91dGxpbmU6IG5vbmU7CiAgICB1c2VyLXNlbGVjdDogdGV4dDsgLXdlYmtpdC11c2VyLXNlbGVjdDogdGV4dDsgfQogICN0eXBlcjpmb2N1cyB7IGJvcmRlci1jb2xvcjogdmFyKC0tYnRuLW9uKTsgfQogIC8qIHRoZSBib3ggYWx3YXlzIGhvbGRzIG9uZSBoaWRkZW4gc3BhY2UgKHNlZSB0eXBpbmcgY29kZSksIHNvIGRyYXcgdGhlIGhpbnQgb3Vyc2VsdmVzICovCiAgLnR5cGV3cmFwIHsgcG9zaXRpb246IHJlbGF0aXZlOyBmbGV4OiBub25lOyB9CiAgLnR5cGV3cmFwLmVtcHR5OjphZnRlciB7IGNvbnRlbnQ6IGF0dHIoZGF0YS1oaW50KTsgcG9zaXRpb246IGFic29sdXRlOyBsZWZ0OiAxNXB4OyByaWdodDogMTVweDsgdG9wOiA1MCU7CiAgICB0cmFuc2Zvcm06IHRyYW5zbGF0ZVkoLTUwJSk7IGNvbG9yOiB2YXIoLS1tdXRlZCk7IGZvbnQtc2l6ZTogMThweDsgcG9pbnRlci1ldmVudHM6IG5vbmU7CiAgICB3aGl0ZS1zcGFjZTogbm93cmFwOyBvdmVyZmxvdzogaGlkZGVuOyB0ZXh0LW92ZXJmbG93OiBlbGxpcHNpczsgfQoKICAvKiBsaXZlIHNjcmVlbiBwaWN0dXJlICovCiAgLnByZXZpZXctc2xvdCB7IGZsZXg6IG5vbmU7IGhlaWdodDogMzB2aDsgZGlzcGxheTogZmxleDsgZmxleC1kaXJlY3Rpb246IGNvbHVtbjsgfQogIC5wcmV2aWV3LXNsb3QuYmlnIHsgZmxleDogMTsgaGVpZ2h0OiBhdXRvOyBtaW4taGVpZ2h0OiAwOyB9CiAgLnByZXZpZXctc2xvdC5jb2xsYXBzZWQgeyBoZWlnaHQ6IGF1dG87IH0KICAucHJldmlldy1zbG90OmVtcHR5IHsgZGlzcGxheTogbm9uZTsgfQogICNzY3JlZW5XcmFwIHsgZmxleDogMTsgbWluLWhlaWdodDogMDsgYmFja2dyb3VuZDogIzAwMDsgYm9yZGVyLXJhZGl1czogdmFyKC0tcmFkaXVzKTsgb3ZlcmZsb3c6IGhpZGRlbjsKICAgIGRpc3BsYXk6IGZsZXg7IGFsaWduLWl0ZW1zOiBjZW50ZXI7IGp1c3RpZnktY29udGVudDogY2VudGVyOyBwb3NpdGlvbjogcmVsYXRpdmU7IH0KICAjc2NyZWVuSW1nIHsgZGlzcGxheTogbm9uZTsgbWF4LXdpZHRoOiAxMDAlOyBtYXgtaGVpZ2h0OiAxMDAlOyB0b3VjaC1hY3Rpb246IG5vbmU7CiAgICAtd2Via2l0LXRvdWNoLWNhbGxvdXQ6IG5vbmU7IC13ZWJraXQtdXNlci1kcmFnOiBub25lOyB9CiAgI3NjcmVlbk1zZyB7IHBvc2l0aW9uOiBhYnNvbHV0ZTsgcGFkZGluZzogMTZweDsgdGV4dC1hbGlnbjogY2VudGVyOyB9CiAgI2N1cnNvckRvdCB7IHBvc2l0aW9uOiBhYnNvbHV0ZTsgZGlzcGxheTogbm9uZTsgd2lkdGg6IDE4cHg7IGhlaWdodDogMThweDsgcG9pbnRlci1ldmVudHM6IG5vbmU7CiAgICBmaWx0ZXI6IGRyb3Atc2hhZG93KDAgMCAxLjVweCAjMDAwKTsgfQogICNwdkhpZGUgeyBwb3NpdGlvbjogYWJzb2x1dGU7IHRvcDogNnB4OyByaWdodDogNnB4OyBkaXNwbGF5OiBub25lOyBiYWNrZ3JvdW5kOiByZ2JhKDAsMCwwLC41NSk7CiAgICBjb2xvcjogI2ZmZjsgYm9yZGVyOiAwOyBib3JkZXItcmFkaXVzOiAxMHB4OyBmb250LXNpemU6IDEycHg7IHBhZGRpbmc6IDZweCAxMHB4OyBmb250LWZhbWlseTogaW5oZXJpdDsgfQogICNzY3JlZW5XcmFwLm1pbmkgI3B2SGlkZSB7IGRpc3BsYXk6IGJsb2NrOyB9CiAgLmsucHYtc2hvdyB7IG1pbi1oZWlnaHQ6IDQwcHg7IHBhZGRpbmc6IDhweDsgZm9udC1zaXplOiAxNHB4OyBjb2xvcjogdmFyKC0tbXV0ZWQpOyB3aWR0aDogMTAwJTsgfQogICN2LXNjcmVlbiAucm93IC5rIHsgbWluLWhlaWdodDogNDRweDsgcGFkZGluZzogMTBweCA2cHg7IGZvbnQtc2l6ZTogMTVweDsgfQoKICAvKiBub3cgcGxheWluZyAqLwogIC5ucCB7IGRpc3BsYXk6IG5vbmU7IGFsaWduLWl0ZW1zOiBjZW50ZXI7IGdhcDogMTRweDsgfQogIC5ucC5zaG93IHsgZGlzcGxheTogZmxleDsgfQogIC5ucCBpbWcgeyB3aWR0aDogNjRweDsgaGVpZ2h0OiA2NHB4OyBib3JkZXItcmFkaXVzOiAxMHB4OyBvYmplY3QtZml0OiBjb3ZlcjsgYmFja2dyb3VuZDogdmFyKC0tYnRuKTsgZmxleDogbm9uZTsgfQogIC5ucCAudHh0IHsgbWluLXdpZHRoOiAwOyBmbGV4OiAxOyB9CiAgLm5wIGIsIC5ucCBzbWFsbCB7IGRpc3BsYXk6IGJsb2NrOyBvdmVyZmxvdzogaGlkZGVuOyB0ZXh0LW92ZXJmbG93OiBlbGxpcHNpczsgd2hpdGUtc3BhY2U6IG5vd3JhcDsgfQogIC5ucCBzbWFsbCB7IGNvbG9yOiB2YXIoLS1tdXRlZCk7IGZvbnQtc2l6ZTogMTNweDsgbWFyZ2luLXRvcDogM3B4OyB9CiAgLnZvbCB7IGRpc3BsYXk6IGZsZXg7IGFsaWduLWl0ZW1zOiBjZW50ZXI7IGdhcDogMTBweDsgfQogIC52b2wgaW5wdXQgeyBmbGV4OiAxOyBoZWlnaHQ6IDMycHg7IH0KICAudm9sIC5udW0geyB3aWR0aDogMzhweDsgdGV4dC1hbGlnbjogcmlnaHQ7IGNvbG9yOiB2YXIoLS1tdXRlZCk7IGZvbnQtdmFyaWFudC1udW1lcmljOiB0YWJ1bGFyLW51bXM7IGZvbnQtc2l6ZTogMTRweDsgfQoKICAvKiBzdGF0cyAqLwogIC5tZXRlciB7IGhlaWdodDogOHB4OyBib3JkZXItcmFkaXVzOiA0cHg7IGJhY2tncm91bmQ6IHZhcigtLWJ0bik7IG92ZXJmbG93OiBoaWRkZW47IG1hcmdpbi10b3A6IDhweDsgfQogIC5tZXRlciBpIHsgZGlzcGxheTogYmxvY2s7IGhlaWdodDogMTAwJTsgYmFja2dyb3VuZDogdmFyKC0tYnRuLW9uKTsgYm9yZGVyLXJhZGl1czogNHB4OyB0cmFuc2l0aW9uOiB3aWR0aCAuNXM7IH0KICAuc3RhdCB7IGRpc3BsYXk6IGZsZXg7IGp1c3RpZnktY29udGVudDogc3BhY2UtYmV0d2VlbjsgYWxpZ24taXRlbXM6IGJhc2VsaW5lOyB9CiAgLnN0YXQgYiB7IGZvbnQtc2l6ZTogMjJweDsgZm9udC12YXJpYW50LW51bWVyaWM6IHRhYnVsYXItbnVtczsgfQoKICAvKiBmaWxlcyAqLwogIC5wcm9nIHsgaGVpZ2h0OiA0cHg7IGJvcmRlci1yYWRpdXM6IDJweDsgYmFja2dyb3VuZDogdmFyKC0tbGluZSk7IG1hcmdpbi10b3A6IDZweDsgb3ZlcmZsb3c6IGhpZGRlbjsgfQogIC5wcm9nIGkgeyBkaXNwbGF5OiBibG9jazsgaGVpZ2h0OiAxMDAlOyB3aWR0aDogMDsgYmFja2dyb3VuZDogdmFyKC0tYnRuLW9uKTsgfQoKICAvKiB0aW1lciAqLwogIC5iaWctdGltZSB7IGZvbnQtc2l6ZTogNDBweDsgZm9udC13ZWlnaHQ6IDYwMDsgdGV4dC1hbGlnbjogY2VudGVyOyBmb250LXZhcmlhbnQtbnVtZXJpYzogdGFidWxhci1udW1zOyBtYXJnaW46IDRweCAwOyB9CgogIC8qIHByZXNlbnRhdGlvbiAqLwogIC5wcmVzZW50IHsgZmxleDogMTsgZGlzcGxheTogZ3JpZDsgZ3JpZC10ZW1wbGF0ZS1jb2x1bW5zOiAxZnIgMS42ZnI7IGdhcDogMTBweDsgbWluLWhlaWdodDogMjIwcHg7IH0KICAucHJlc2VudCAuayB7IGZvbnQtc2l6ZTogMjJweDsgfQoKICAvKiBnYW1lIHBhZCAqLwogIC5ncCB7IGZsZXg6IDE7IGRpc3BsYXk6IGdyaWQ7IGdyaWQtdGVtcGxhdGUtY29sdW1uczogMWZyIDFmcjsgZ2FwOiAxNHB4OyBhbGlnbi1jb250ZW50OiBjZW50ZXI7IG1pbi1oZWlnaHQ6IDI2MHB4OyB9CiAgLmRwYWQsIC5hYnRuIHsgZGlzcGxheTogZ3JpZDsgZ2FwOiA4cHg7IHRvdWNoLWFjdGlvbjogbm9uZTsgfQogIC5kcGFkIHsgZ3JpZC10ZW1wbGF0ZS1jb2x1bW5zOiByZXBlYXQoMywgMWZyKTsgZ3JpZC10ZW1wbGF0ZS1yb3dzOiByZXBlYXQoMywgMWZyKTsgYXNwZWN0LXJhdGlvOiAxOyB9CiAgLmFidG4geyBncmlkLXRlbXBsYXRlLWNvbHVtbnM6IHJlcGVhdCgyLCAxZnIpOyBhbGlnbi1jb250ZW50OiBjZW50ZXI7IH0KICAuZ2sgeyBiYWNrZ3JvdW5kOiB2YXIoLS1idG4pOyBib3JkZXI6IDA7IGJvcmRlci1yYWRpdXM6IDE2cHg7IGNvbG9yOiB2YXIoLS10ZXh0KTsgZm9udDogaW5oZXJpdDsgZm9udC1zaXplOiAxOHB4OwogICAgZm9udC13ZWlnaHQ6IDYwMDsgdG91Y2gtYWN0aW9uOiBub25lOyBtaW4taGVpZ2h0OiA1OHB4OyB9CiAgLmdrLmRvd24geyBiYWNrZ3JvdW5kOiB2YXIoLS1idG4tb24pOyB9CiAgLmRwYWQgLmdrOm50aC1jaGlsZCgxKSB7IGdyaWQtYXJlYTogMSAvIDI7IH0gLmRwYWQgLmdrOm50aC1jaGlsZCgyKSB7IGdyaWQtYXJlYTogMiAvIDE7IH0KICAuZHBhZCAuZ2s6bnRoLWNoaWxkKDMpIHsgZ3JpZC1hcmVhOiAyIC8gMzsgfSAuZHBhZCAuZ2s6bnRoLWNoaWxkKDQpIHsgZ3JpZC1hcmVhOiAzIC8gMjsgfQoKICAvKiBwaG9uZSB0dXJuZWQgc2lkZXdheXMgKi8KICBAbWVkaWEgKG9yaWVudGF0aW9uOiBsYW5kc2NhcGUpIGFuZCAobWF4LWhlaWdodDogNTAwcHgpIHsKICAgIGJvZHk6aGFzKCN2LXNjcmVlbi5hY3RpdmUpIGhlYWRlciwgI3Ytc2NyZWVuIC5oaW50LCAjdi1zY3JlZW4gLnJvdywgI3Ytc2NyZWVuICNwaG9uZUJ0biwKICAgIGJvZHk6aGFzKCN2LWdhbWVwYWQuYWN0aXZlKSBoZWFkZXIsICN2LWdhbWVwYWQgLmhpbnQsICN2LWdhbWVwYWQgLnN1YmhlYWQgeyBkaXNwbGF5OiBub25lOyB9CiAgICBib2R5Omhhcygjdi1zY3JlZW4uYWN0aXZlKSBuYXYgYnV0dG9uLCBib2R5Omhhcygjdi1nYW1lcGFkLmFjdGl2ZSkgbmF2IGJ1dHRvbiB7IHBhZGRpbmc6IDRweCAwOyBmbGV4LWRpcmVjdGlvbjogcm93OyBqdXN0aWZ5LWNvbnRlbnQ6IGNlbnRlcjsgfQogICAgYm9keTpoYXMoI3Ytc2NyZWVuLmFjdGl2ZSkgbWFpbiwgYm9keTpoYXMoI3YtZ2FtZXBhZC5hY3RpdmUpIG1haW4geyBwYWRkaW5nLXRvcDogNnB4OyB9CiAgICAjdi1nYW1lcGFkIHsgb3ZlcmZsb3c6IGhpZGRlbjsgfQogICAgI3YtZ2FtZXBhZCAuZ3AgeyBtaW4taGVpZ2h0OiAwOyBoZWlnaHQ6IDEwMCU7IGFsaWduLWNvbnRlbnQ6IHN0cmV0Y2g7IGdyaWQtdGVtcGxhdGUtY29sdW1uczogMWZyIDFmcjsgfQogICAgI3YtZ2FtZXBhZCAuZHBhZCB7IGFzcGVjdC1yYXRpbzogYXV0bzsgaGVpZ2h0OiAxMDAlOyBtaW4taGVpZ2h0OiAwOyBtYXgtd2lkdGg6IDMwMHB4OyBqdXN0aWZ5LXNlbGY6IGNlbnRlcjsgd2lkdGg6IDEwMCU7IH0KICAgICN2LWdhbWVwYWQgLmFidG4geyBoZWlnaHQ6IDEwMCU7IGdyaWQtYXV0by1yb3dzOiAxZnI7IH0KICAgICN2LWdhbWVwYWQgLmdrIHsgbWluLWhlaWdodDogMDsgfQogIH0KICAjbm9rZXkgeyBkaXNwbGF5OiBub25lOyBwYWRkaW5nOiAyNHB4IDE2cHg7IGNvbG9yOiB2YXIoLS1tdXRlZCk7IGxpbmUtaGVpZ2h0OiAxLjU7IH0KICAvKiBzZXR0aW5ncyAqLwogIC5zZXRyb3cgeyBkaXNwbGF5OiBmbGV4OyBhbGlnbi1pdGVtczogY2VudGVyOyBqdXN0aWZ5LWNvbnRlbnQ6IHNwYWNlLWJldHdlZW47IGdhcDogMTJweDsgYmFja2dyb3VuZDogdmFyKC0tcGFuZWwpOwogICAgYm9yZGVyLXJhZGl1czogdmFyKC0tcmFkaXVzKTsgcGFkZGluZzogMTRweDsgbWluLWhlaWdodDogNTZweDsgfQogIC5zZXRyb3cgc21hbGwgeyBkaXNwbGF5OiBibG9jazsgY29sb3I6IHZhcigtLW11dGVkKTsgZm9udC1zaXplOiAxM3B4OyBtYXJnaW4tdG9wOiAzcHg7IH0KICAuc3dpdGNoIHsgYXBwZWFyYW5jZTogbm9uZTsgLXdlYmtpdC1hcHBlYXJhbmNlOiBub25lOyB3aWR0aDogNTBweDsgaGVpZ2h0OiAzMHB4OyBib3JkZXItcmFkaXVzOiAxNXB4OyBiYWNrZ3JvdW5kOiB2YXIoLS1saW5lKTsKICAgIHBvc2l0aW9uOiByZWxhdGl2ZTsgZmxleDogbm9uZTsgdHJhbnNpdGlvbjogYmFja2dyb3VuZCAuMnM7IG1hcmdpbjogMDsgfQogIC5zd2l0Y2g6OmFmdGVyIHsgY29udGVudDogIiI7IHBvc2l0aW9uOiBhYnNvbHV0ZTsgdG9wOiAzcHg7IGxlZnQ6IDNweDsgd2lkdGg6IDI0cHg7IGhlaWdodDogMjRweDsgYm9yZGVyLXJhZGl1czogNTAlOwogICAgYmFja2dyb3VuZDogI2ZmZjsgdHJhbnNpdGlvbjogdHJhbnNmb3JtIC4yczsgfQogIC5zd2l0Y2g6Y2hlY2tlZCB7IGJhY2tncm91bmQ6IHZhcigtLW9rKTsgfQogIC5zd2l0Y2g6Y2hlY2tlZDo6YWZ0ZXIgeyB0cmFuc2Zvcm06IHRyYW5zbGF0ZVgoMjBweCk7IH0KICAuc2V0cm93IGlucHV0W3R5cGU9cmFuZ2VdIHsgd2lkdGg6IDQ1JTsgfQogIC8qIHNjcmVlbiB6b29tICovCiAgI3NjcmVlbkltZyB7IHRyYW5zZm9ybS1vcmlnaW46IDAgMDsgd2lsbC1jaGFuZ2U6IHRyYW5zZm9ybTsgfQogICN6b29tUmVzZXQgeyBwb3NpdGlvbjogYWJzb2x1dGU7IGJvdHRvbTogOHB4OyByaWdodDogOHB4OyBkaXNwbGF5OiBub25lOyBiYWNrZ3JvdW5kOiByZ2JhKDAsMCwwLC42KTsgY29sb3I6ICNmZmY7CiAgICBib3JkZXI6IDA7IGJvcmRlci1yYWRpdXM6IDEwcHg7IGZvbnQ6IGluaGVyaXQ7IGZvbnQtc2l6ZTogMTNweDsgcGFkZGluZzogN3B4IDExcHg7IH0KICAjem9vbVJlc2V0LnNob3cgeyBkaXNwbGF5OiBibG9jazsgfQogIC8qIGV4dHJhIGtleXMgKi8KICAjbW9yZUtleXMgeyBkaXNwbGF5OiBub25lOyB9CiAgI21vcmVLZXlzLnNob3cgeyBkaXNwbGF5OiBncmlkOyB9CiAgI21vcmVLZXlzIC5rIHsgbWluLWhlaWdodDogNDRweDsgcGFkZGluZzogOHB4IDJweDsgZm9udC1zaXplOiAxNHB4OyB9CiAgI3RvYXN0IHsgcG9zaXRpb246IGZpeGVkOyBsZWZ0OiA1MCU7IGJvdHRvbTogY2FsYyg4MHB4ICsgZW52KHNhZmUtYXJlYS1pbnNldC1ib3R0b20pKTsgdHJhbnNmb3JtOiB0cmFuc2xhdGVYKC01MCUpOwogICAgYmFja2dyb3VuZDogIzJjMzE0MDsgY29sb3I6IHZhcigtLXRleHQpOyBwYWRkaW5nOiAxMHB4IDE2cHg7IGJvcmRlci1yYWRpdXM6IDEycHg7IGZvbnQtc2l6ZTogMTRweDsKICAgIG9wYWNpdHk6IDA7IHRyYW5zaXRpb246IG9wYWNpdHkgLjI1czsgcG9pbnRlci1ldmVudHM6IG5vbmU7IG1heC13aWR0aDogOTB2dzsgdGV4dC1hbGlnbjogY2VudGVyOyB6LWluZGV4OiA5OyB9CiAgI3RvYXN0LnNob3cgeyBvcGFjaXR5OiAxOyB9Cjwvc3R5bGU+CjwvaGVhZD4KPGJvZHk+CjxoZWFkZXI+CiAgPGgxPlBDIFJlbW90ZTxzcGFuIGlkPSJwY05hbWUiPjwvc3Bhbj48L2gxPgogIDxkaXYgc3R5bGU9ImRpc3BsYXk6ZmxleDthbGlnbi1pdGVtczpjZW50ZXI7Z2FwOjhweDtmbGV4Om5vbmUiPgogICAgPGJ1dHRvbiBpZD0ibmV0UGlsbCIgdHlwZT0iYnV0dG9uIiBoaWRkZW4+PC9idXR0b24+CiAgICA8ZGl2IGlkPSJzdGF0dXMiPkNvbm5lY3RpbmfigKY8L2Rpdj4KICA8L2Rpdj4KPC9oZWFkZXI+CjxkaXYgaWQ9Im5ldEJhciIgaGlkZGVuPgogIDxzcGFuIGlkPSJuZXRCYXJUZXh0Ij48L3NwYW4+CiAgPHNwYW4gc3R5bGU9ImRpc3BsYXk6ZmxleDtnYXA6OHB4O2ZsZXg6bm9uZSI+CiAgICA8YnV0dG9uIGlkPSJ3YWtlQmFyQnRuIiB0eXBlPSJidXR0b24iIGhpZGRlbj7imqEgV2FrZSBQQzwvYnV0dG9uPgogICAgPGJ1dHRvbiBpZD0ibmV0QmFyQnRuIiB0eXBlPSJidXR0b24iPjwvYnV0dG9uPgogIDwvc3Bhbj4KPC9kaXY+Cgo8ZGl2IGlkPSJub2tleSI+CiAgPHN0cm9uZyBzdHlsZT0iY29sb3I6dmFyKC0tdGV4dCkiPk1pc3NpbmcgYWNjZXNzIGtleS48L3N0cm9uZz48YnI+CiAgU2NhbiB0aGUgUVIgY29kZSBpbiB0aGUgUEMgUmVtb3RlIHdpbmRvdyBvbiB5b3VyIFBDLCBvciB0eXBlIHRoZSBmdWxsIGxpbmsgaXQgc2hvd3MgKGl0IGVuZHMgaW4gPGNvZGU+P2s94oCmPC9jb2RlPikuCjwvZGl2PgoKPG1haW4+CiAgPCEtLSBUUkFDS1BBRCAtLT4KICA8c2VjdGlvbiBjbGFzcz0idmlldyBhY3RpdmUiIGlkPSJ2LXBhZCI+CiAgICA8ZGl2IGNsYXNzPSJwcmV2aWV3LXNsb3QiPjwvZGl2PgogICAgPGRpdiBpZD0icGFkIj4xIGZpbmdlcjogbW92ZSDCtyB0YXA6IGNsaWNrPGJyPjIgZmluZ2Vyczogc2Nyb2xsIMK3IDItZmluZ2VyIHRhcDogcmlnaHQtY2xpY2s8L2Rpdj4KICAgIDxkaXYgY2xhc3M9InJvdyI+CiAgICAgIDxidXR0b24gY2xhc3M9ImsiIGRhdGEtYnRuPSJsZWZ0Ij5MZWZ0PC9idXR0b24+CiAgICAgIDxidXR0b24gY2xhc3M9ImsiIGlkPSJkcmFnIj5Ib2xkPC9idXR0b24+CiAgICAgIDxidXR0b24gY2xhc3M9ImsiIGRhdGEtYnRuPSJyaWdodCI+UmlnaHQ8L2J1dHRvbj4KICAgIDwvZGl2PgogICAgPGRpdiBjbGFzcz0ic2xpZGVyIj5TcGVlZCA8aW5wdXQgdHlwZT0icmFuZ2UiIGlkPSJzcGVlZCIgbWluPSIwLjUiIG1heD0iNCIgc3RlcD0iMC4xIiB2YWx1ZT0iMS42Ij48L2Rpdj4KICA8L3NlY3Rpb24+CgogIDwhLS0gS0VZQk9BUkQgLS0+CiAgPHNlY3Rpb24gY2xhc3M9InZpZXciIGlkPSJ2LWtleXMiPgogICAgPGRpdiBjbGFzcz0icHJldmlldy1zbG90Ij48L2Rpdj4KICAgIDxkaXYgY2xhc3M9InR5cGV3cmFwIGVtcHR5IiBkYXRhLWhpbnQ9IlRhcCBoZXJlIGFuZCB0eXBlIHRvIHRoZSBQQyI+CiAgICAgIDxpbnB1dCBpZD0idHlwZXIiIGFyaWEtbGFiZWw9IlR5cGUgdG8gdGhlIFBDIiBhdXRvY29tcGxldGU9Im9mZiIgYXV0b2NvcnJlY3Q9Im9mZiIgYXV0b2NhcGl0YWxpemU9Im9mZiIgc3BlbGxjaGVjaz0iZmFsc2UiPgogICAgPC9kaXY+CiAgICA8ZGl2IGNsYXNzPSJyb3ciIHN0eWxlPSItLW46NCI+CiAgICAgIDxidXR0b24gY2xhc3M9ImsiIGRhdGEta2V5PSJlc2MiPkVzYzwvYnV0dG9uPgogICAgICA8YnV0dG9uIGNsYXNzPSJrIiBkYXRhLWtleT0idGFiIj5UYWI8L2J1dHRvbj4KICAgICAgPGJ1dHRvbiBjbGFzcz0iayIgZGF0YS1rZXk9ImJhY2tzcGFjZSI+4oyrPC9idXR0b24+CiAgICAgIDxidXR0b24gY2xhc3M9ImsiIGRhdGEta2V5PSJlbnRlciI+RW50ZXI8L2J1dHRvbj4KICAgIDwvZGl2PgogICAgPGRpdiBjbGFzcz0icm93IiBzdHlsZT0iLS1uOjQiPgogICAgICA8YnV0dG9uIGNsYXNzPSJrIiBkYXRhLW1vZD0iY3RybCI+Q3RybDwvYnV0dG9uPgogICAgICA8YnV0dG9uIGNsYXNzPSJrIiBkYXRhLW1vZD0iYWx0Ij5BbHQ8L2J1dHRvbj4KICAgICAgPGJ1dHRvbiBjbGFzcz0iayIgZGF0YS1tb2Q9InNoaWZ0Ij5TaGlmdDwvYnV0dG9uPgogICAgICA8YnV0dG9uIGNsYXNzPSJrIiBkYXRhLWtleT0id2luIj7iip4gV2luPC9idXR0b24+CiAgICA8L2Rpdj4KICAgIDxkaXYgY2xhc3M9InJvdyIgc3R5bGU9Ii0tbjo0Ij4KICAgICAgPGJ1dHRvbiBjbGFzcz0iayIgZGF0YS1rZXk9ImxlZnQiPuKGkDwvYnV0dG9uPgogICAgICA8YnV0dG9uIGNsYXNzPSJrIiBkYXRhLWtleT0idXAiPuKGkTwvYnV0dG9uPgogICAgICA8YnV0dG9uIGNsYXNzPSJrIiBkYXRhLWtleT0iZG93biI+4oaTPC9idXR0b24+CiAgICAgIDxidXR0b24gY2xhc3M9ImsiIGRhdGEta2V5PSJyaWdodCI+4oaSPC9idXR0b24+CiAgICA8L2Rpdj4KICAgIDxidXR0b24gY2xhc3M9Imsgc21hbGwiIGlkPSJtb3JlS2V5c0J0biI+TW9yZSBrZXlzIOKWvjwvYnV0dG9uPgogICAgPGRpdiBjbGFzcz0icm93IiBpZD0ibW9yZUtleXMiIHN0eWxlPSItLW46NCI+CiAgICAgIDxidXR0b24gY2xhc3M9ImsiIGRhdGEta2V5PSJob21lIj5Ib21lPC9idXR0b24+CiAgICAgIDxidXR0b24gY2xhc3M9ImsiIGRhdGEta2V5PSJlbmQiPkVuZDwvYnV0dG9uPgogICAgICA8YnV0dG9uIGNsYXNzPSJrIiBkYXRhLWtleT0icGFnZXVwIj5QZ1VwPC9idXR0b24+CiAgICAgIDxidXR0b24gY2xhc3M9ImsiIGRhdGEta2V5PSJwYWdlZG93biI+UGdEbjwvYnV0dG9uPgogICAgICA8YnV0dG9uIGNsYXNzPSJrIiBkYXRhLWtleT0iZGVsZXRlIj5EZWxldGU8L2J1dHRvbj4KICAgICAgPGJ1dHRvbiBjbGFzcz0iayIgZGF0YS1rZXk9Imluc2VydCI+SW5zZXJ0PC9idXR0b24+CiAgICAgIDxidXR0b24gY2xhc3M9ImsiIGRhdGEta2V5PSJwcmludHNjcmVlbiI+UHJ0U2M8L2J1dHRvbj4KICAgICAgPGJ1dHRvbiBjbGFzcz0iayIgZGF0YS1rZXk9Im1lbnUiPk1lbnU8L2J1dHRvbj4KICAgICAgPGJ1dHRvbiBjbGFzcz0iayIgZGF0YS1rZXk9ImYxIj5GMTwvYnV0dG9uPjxidXR0b24gY2xhc3M9ImsiIGRhdGEta2V5PSJmMiI+RjI8L2J1dHRvbj4KICAgICAgPGJ1dHRvbiBjbGFzcz0iayIgZGF0YS1rZXk9ImYzIj5GMzwvYnV0dG9uPjxidXR0b24gY2xhc3M9ImsiIGRhdGEta2V5PSJmNCI+RjQ8L2J1dHRvbj4KICAgICAgPGJ1dHRvbiBjbGFzcz0iayIgZGF0YS1rZXk9ImY1Ij5GNTwvYnV0dG9uPjxidXR0b24gY2xhc3M9ImsiIGRhdGEta2V5PSJmNiI+RjY8L2J1dHRvbj4KICAgICAgPGJ1dHRvbiBjbGFzcz0iayIgZGF0YS1rZXk9ImY3Ij5GNzwvYnV0dG9uPjxidXR0b24gY2xhc3M9ImsiIGRhdGEta2V5PSJmOCI+Rjg8L2J1dHRvbj4KICAgICAgPGJ1dHRvbiBjbGFzcz0iayIgZGF0YS1rZXk9ImY5Ij5GOTwvYnV0dG9uPjxidXR0b24gY2xhc3M9ImsiIGRhdGEta2V5PSJmMTAiPkYxMDwvYnV0dG9uPgogICAgICA8YnV0dG9uIGNsYXNzPSJrIiBkYXRhLWtleT0iZjExIj5GMTE8L2J1dHRvbj48YnV0dG9uIGNsYXNzPSJrIiBkYXRhLWtleT0iZjEyIj5GMTI8L2J1dHRvbj4KICAgIDwvZGl2PgogICAgPHAgY2xhc3M9ImhpbnQiPlRhcCBDdHJsL0FsdC9TaGlmdCwgdGhlbiBhIGxldHRlciBpbiB0aGUgYm94IChlLmcuIEN0cmwgKyBDKS48L3A+CiAgICA8aDI+U2VuZCBhIGJsb2NrIG9mIHRleHQ8L2gyPgogICAgPHRleHRhcmVhIGlkPSJidWxrIiBjbGFzcz0iZmllbGQiIHBsYWNlaG9sZGVyPSJQYXN0ZSBvciB3cml0ZSB0ZXh0IGhlcmUsIHRoZW4gdGFwIFNlbmQiPjwvdGV4dGFyZWE+CiAgICA8YnV0dG9uIGNsYXNzPSJrIiBpZD0ic2VuZEJ1bGsiPlNlbmQgdGV4dDwvYnV0dG9uPgogIDwvc2VjdGlvbj4KCiAgPCEtLSBNRURJQSAtLT4KICA8c2VjdGlvbiBjbGFzcz0idmlldyIgaWQ9InYtbWVkaWEiPgogICAgPGRpdiBjbGFzcz0icHJldmlldy1zbG90Ij48L2Rpdj4KICAgIDxkaXYgY2xhc3M9ImNhcmQgbnAiIGlkPSJucCI+CiAgICAgIDxpbWcgaWQ9Im5wQXJ0IiBhbHQ9IiI+CiAgICAgIDxkaXYgY2xhc3M9InR4dCI+PGIgaWQ9Im5wVGl0bGUiPjwvYj48c21hbGwgaWQ9Im5wU3ViIj48L3NtYWxsPjwvZGl2PgogICAgPC9kaXY+CiAgICA8ZGl2IGNsYXNzPSJyb3ciPgogICAgICA8YnV0dG9uIGNsYXNzPSJrIGJpZyIgZGF0YS1tZWRpYT0icHJldiIgYXJpYS1sYWJlbD0iUHJldmlvdXMiPuKPrjwvYnV0dG9uPgogICAgICA8YnV0dG9uIGNsYXNzPSJrIGJpZyIgZGF0YS1tZWRpYT0icGxheXBhdXNlIiBhcmlhLWxhYmVsPSJQbGF5IG9yIHBhdXNlIj7ij688L2J1dHRvbj4KICAgICAgPGJ1dHRvbiBjbGFzcz0iayBiaWciIGRhdGEtbWVkaWE9Im5leHQiIGFyaWEtbGFiZWw9Ik5leHQiPuKPrTwvYnV0dG9uPgogICAgPC9kaXY+CiAgICA8ZGl2IGNsYXNzPSJjYXJkIHZvbCI+CiAgICAgIDxidXR0b24gY2xhc3M9Imljb24tYnRuIiBpZD0ibXV0ZUJ0biIgYXJpYS1sYWJlbD0iTXV0ZSI+8J+UijwvYnV0dG9uPgogICAgICA8aW5wdXQgdHlwZT0icmFuZ2UiIGlkPSJ2b2x1bWUiIG1pbj0iMCIgbWF4PSIxMDAiIHZhbHVlPSI1MCIgYXJpYS1sYWJlbD0iUEMgdm9sdW1lIj4KICAgICAgPHNwYW4gY2xhc3M9Im51bSIgaWQ9InZvbE51bSI+4oCTPC9zcGFuPgogICAgPC9kaXY+CiAgICA8aDI+U2hvcnRjdXRzPC9oMj4KICAgIDxkaXYgY2xhc3M9InJvdyIgc3R5bGU9Ii0tbjoyIj4KICAgICAgPGJ1dHRvbiBjbGFzcz0iayIgZGF0YS1rZXk9InNwYWNlIj5TcGFjZSAocGF1c2UgdmlkZW8pPC9idXR0b24+CiAgICAgIDxidXR0b24gY2xhc3M9ImsiIGRhdGEta2V5PSJmIj5GIChmdWxsc2NyZWVuKTwvYnV0dG9uPgogICAgICA8YnV0dG9uIGNsYXNzPSJrIiBkYXRhLWNvbWJvPSJhbHQrZjQiPkNsb3NlIHdpbmRvdzwvYnV0dG9uPgogICAgICA8YnV0dG9uIGNsYXNzPSJrIiBkYXRhLWNvbWJvPSJhbHQrdGFiIj5Td2l0Y2ggd2luZG93PC9idXR0b24+CiAgICAgIDxidXR0b24gY2xhc3M9ImsiIGRhdGEtY29tYm89IndpbitkIj5TaG93IGRlc2t0b3A8L2J1dHRvbj4KICAgICAgPGJ1dHRvbiBjbGFzcz0iayIgZGF0YS1jb21ibz0iY3RybCtzaGlmdCtlc2MiPlRhc2sgTWFuYWdlcjwvYnV0dG9uPgogICAgPC9kaXY+CiAgPC9zZWN0aW9uPgoKICA8IS0tIEFQUFMgLS0+CiAgPHNlY3Rpb24gY2xhc3M9InZpZXciIGlkPSJ2LWFwcHMiPgogICAgPGRpdiBjbGFzcz0icm93IiBzdHlsZT0iZ3JpZC10ZW1wbGF0ZS1jb2x1bW5zOiAxZnIgYXV0byI+CiAgICAgIDxpbnB1dCBpZD0iYXBwU2VhcmNoIiBjbGFzcz0iZmllbGQiIHR5cGU9InNlYXJjaCIgcGxhY2Vob2xkZXI9IlNlYXJjaCBhcHBzIiBhdXRvY29tcGxldGU9Im9mZiIgYXV0b2NvcnJlY3Q9Im9mZiIKICAgICAgICBhdXRvY2FwaXRhbGl6ZT0ib2ZmIiBzcGVsbGNoZWNrPSJmYWxzZSI+CiAgICAgIDxidXR0b24gY2xhc3M9ImsiIGlkPSJhcHBSZWZyZXNoIiBhcmlhLWxhYmVsPSJSZWZyZXNoIGxpc3QiIHN0eWxlPSJtaW4taGVpZ2h0OjA7cGFkZGluZzowIDE2cHgiPuKGuzwvYnV0dG9uPgogICAgPC9kaXY+CiAgICA8ZGl2IGlkPSJhcHBMaXN0IiBjbGFzcz0ibGlzdCI+PHAgY2xhc3M9ImhpbnQiPkxvYWRpbmcgYXBwc+KApjwvcD48L2Rpdj4KICA8L3NlY3Rpb24+CgogIDwhLS0gU0NSRUVOIC0tPgogIDxzZWN0aW9uIGNsYXNzPSJ2aWV3IiBpZD0idi1zY3JlZW4iPgogICAgPGRpdiBjbGFzcz0icHJldmlldy1zbG90IGJpZyI+CiAgICAgIDxkaXYgaWQ9InNjcmVlbldyYXAiPgogICAgICAgIDxpbWcgaWQ9InNjcmVlbkltZyIgYWx0PSJQQyBzY3JlZW4iPgogICAgICAgIDxzdmcgaWQ9ImN1cnNvckRvdCIgdmlld0JveD0iMCAwIDE4IDE4IiBhcmlhLWhpZGRlbj0idHJ1ZSI+CiAgICAgICAgICA8cGF0aCBkPSJNMSAxIEwxIDE1IEw1IDExIEw4IDE3IEwxMC41IDE2IEw3LjUgMTAgTDEzIDEwIFoiIGZpbGw9IiNmZmYiIHN0cm9rZT0iIzAwMCIgc3Ryb2tlLXdpZHRoPSIxLjIiIHN0cm9rZS1saW5lam9pbj0icm91bmQiLz4KICAgICAgICA8L3N2Zz4KICAgICAgICA8cCBpZD0ic2NyZWVuTXNnIiBjbGFzcz0iaGludCI+TG9hZGluZyBzY3JlZW7igKY8L3A+CiAgICAgICAgPGJ1dHRvbiBpZD0icHZIaWRlIiB0eXBlPSJidXR0b24iPkhpZGU8L2J1dHRvbj4KICAgICAgICA8YnV0dG9uIGlkPSJ6b29tUmVzZXQiIHR5cGU9ImJ1dHRvbiI+Wm9vbSBvdXQg4qSiPC9idXR0b24+CiAgICAgIDwvZGl2PgogICAgPC9kaXY+CiAgICA8ZGl2IGNsYXNzPSJyb3ciIHN0eWxlPSJncmlkLXRlbXBsYXRlLWNvbHVtbnM6IDFmciAxZnIgYXV0byBhdXRvIj4KICAgICAgPGJ1dHRvbiBjbGFzcz0iayIgZGF0YS1zbW9kZT0id2luZG93Ij5XaW5kb3c8L2J1dHRvbj4KICAgICAgPGJ1dHRvbiBjbGFzcz0iayIgZGF0YS1zbW9kZT0iZnVsbCI+RnVsbCBzY3JlZW48L2J1dHRvbj4KICAgICAgPGJ1dHRvbiBjbGFzcz0iayIgaWQ9InBob25lQnRuIiBzdHlsZT0icGFkZGluZzowIDE0cHgiIGFyaWEtbGFiZWw9IlBob25lIHNpemUiPvCfk7E8L2J1dHRvbj4KICAgICAgPGEgY2xhc3M9ImsiIGlkPSJzaG90QnRuIiBzdHlsZT0iZGlzcGxheTpncmlkO3BsYWNlLWl0ZW1zOmNlbnRlcjt0ZXh0LWRlY29yYXRpb246bm9uZTtwYWRkaW5nOjAgMTRweCIgYXJpYS1sYWJlbD0iU2F2ZSBhIHNjcmVlbnNob3QgdG8gdGhpcyBwaG9uZSI+8J+TuDwvYT4KICAgIDwvZGl2PgogICAgPHAgY2xhc3M9ImhpbnQiPvCfk7EgZml0cyB0aGUgYXBwIHRvIHlvdXIgcGhvbmUgwrcgdGFwID0gY2xpY2sgwrcgaG9sZCA9IHJpZ2h0LWNsaWNrIMK3IHBpbmNoID0gem9vbTwvcD4KICA8L3NlY3Rpb24+CgogIDwhLS0gTU9SRSAtLT4KICA8c2VjdGlvbiBjbGFzcz0idmlldyIgaWQ9InYtbW9yZSI+CiAgICA8aDI+UG93ZXI8L2gyPgogICAgPGRpdiBjbGFzcz0icm93IiBzdHlsZT0iLS1uOjQiPgogICAgICA8YnV0dG9uIGNsYXNzPSJrIHNtYWxsIiBkYXRhLXN5cz0ibG9jayI+8J+Ukjxicj5Mb2NrPC9idXR0b24+CiAgICAgIDxidXR0b24gY2xhc3M9Imsgc21hbGwiIGRhdGEtc3lzPSJzbGVlcCIgZGF0YS1jb25maXJtPSJQdXQgdGhlIFBDIHRvIHNsZWVwPyI+8J+MmTxicj5TbGVlcDwvYnV0dG9uPgogICAgICA8YnV0dG9uIGNsYXNzPSJrIHNtYWxsIGRhbmdlciIgZGF0YS1zeXM9InJlc3RhcnQiIGRhdGEtY29uZmlybT0iUmVzdGFydCB0aGUgUEMgaW4gMzAgc2Vjb25kcz8iPuKGuzxicj5SZXN0YXJ0PC9idXR0b24+CiAgICAgIDxidXR0b24gY2xhc3M9Imsgc21hbGwgZGFuZ2VyIiBkYXRhLXN5cz0ic2h1dGRvd24iIGRhdGEtY29uZmlybT0iU2h1dCBkb3duIHRoZSBQQyBpbiAzMCBzZWNvbmRzPyI+4o+7PGJyPk9mZjwvYnV0dG9uPgogICAgPC9kaXY+CiAgICA8ZGl2IGNsYXNzPSJyb3ciIHN0eWxlPSItLW46MiI+CiAgICAgIDxidXR0b24gY2xhc3M9Imsgc21hbGwiIGRhdGEtc3lzPSJzY3JlZW5fb2ZmIj7wn4yRIFNjcmVlbiBvZmY8L2J1dHRvbj4KICAgICAgPGJ1dHRvbiBjbGFzcz0iayBzbWFsbCIgZGF0YS1zeXM9ImNhbmNlbCI+Q2FuY2VsIHNodXRkb3duIC8gdGltZXI8L2J1dHRvbj4KICAgIDwvZGl2PgogICAgPGgyPlRvb2xzPC9oMj4KICAgIDxkaXYgY2xhc3M9InRpbGVzIj4KICAgICAgPGJ1dHRvbiBjbGFzcz0idGlsZSIgZGF0YS1nbz0idi1maWxlcyI+PHNwYW4+8J+TgTwvc3Bhbj5GaWxlczwvYnV0dG9uPgogICAgICA8YnV0dG9uIGNsYXNzPSJ0aWxlIiBkYXRhLWdvPSJ2LWNsaXAiPjxzcGFuPvCfk4s8L3NwYW4+Q2xpcGJvYXJkICZhbXA7IGxpbmtzPC9idXR0b24+CiAgICAgIDxidXR0b24gY2xhc3M9InRpbGUiIGRhdGEtZ289InYtd2luZG93cyI+PHNwYW4+8J+qnzwvc3Bhbj5PcGVuIHdpbmRvd3M8L2J1dHRvbj4KICAgICAgPGJ1dHRvbiBjbGFzcz0idGlsZSIgZGF0YS1nbz0idi1idXR0b25zIj48c3Bhbj7irZA8L3NwYW4+TXkgYnV0dG9uczwvYnV0dG9uPgogICAgICA8YnV0dG9uIGNsYXNzPSJ0aWxlIiBkYXRhLWdvPSJ2LXRpbWVyIj48c3Bhbj7ij7LvuI88L3NwYW4+U2xlZXAgdGltZXI8L2J1dHRvbj4KICAgICAgPGJ1dHRvbiBjbGFzcz0idGlsZSIgZGF0YS1nbz0idi1zdGF0cyI+PHNwYW4+8J+Tijwvc3Bhbj5QQyBzdGF0czwvYnV0dG9uPgogICAgICA8YnV0dG9uIGNsYXNzPSJ0aWxlIiBkYXRhLWdvPSJ2LXByZXNlbnQiPjxzcGFuPvCfk73vuI88L3NwYW4+UHJlc2VudGF0aW9uPC9idXR0b24+CiAgICAgIDxidXR0b24gY2xhc3M9InRpbGUiIGRhdGEtZ289InYtZ2FtZXBhZCI+PHNwYW4+8J+Orjwvc3Bhbj5HYW1lIHBhZDwvYnV0dG9uPgogICAgICA8YnV0dG9uIGNsYXNzPSJ0aWxlIiBkYXRhLWdvPSJ2LXBjcyI+PHNwYW4+8J+Suzwvc3Bhbj5NeSBQQ3M8L2J1dHRvbj4KICAgICAgPGJ1dHRvbiBjbGFzcz0idGlsZSIgZGF0YS1nbz0idi1zZXR0aW5ncyI+PHNwYW4+4pqZ77iPPC9zcGFuPlNldHRpbmdzPC9idXR0b24+CiAgICA8L2Rpdj4KICA8L3NlY3Rpb24+CgogIDwhLS0gU0VUVElOR1MgLS0+CiAgPHNlY3Rpb24gY2xhc3M9InZpZXcgc3ViIiBpZD0idi1zZXR0aW5ncyI+CiAgICA8ZGl2IGNsYXNzPSJzdWJoZWFkIj48YnV0dG9uIGNsYXNzPSJiYWNrIj7igLkgTW9yZTwvYnV0dG9uPjxoMz5TZXR0aW5nczwvaDM+PC9kaXY+CiAgICA8aDI+VHJhY2twYWQ8L2gyPgogICAgPGxhYmVsIGNsYXNzPSJzZXRyb3ciPjxzcGFuPlRhcCB0byBjbGljazxzbWFsbD5UYXAgdGhlIHRyYWNrcGFkIHRvIGNsaWNrLiBUYXAgdHdpY2UgYW5kIGhvbGQgdG8gZHJhZy48L3NtYWxsPjwvc3Bhbj4KICAgICAgPGlucHV0IHR5cGU9ImNoZWNrYm94IiBjbGFzcz0ic3dpdGNoIiBkYXRhLXNldD0idGFwQ2xpY2siPjwvbGFiZWw+CiAgICA8bGFiZWwgY2xhc3M9InNldHJvdyI+PHNwYW4+TmF0dXJhbCBzY3JvbGxpbmc8c21hbGw+Q29udGVudCBmb2xsb3dzIHlvdXIgZmluZ2VycywgbGlrZSBvbiBhIHBob25lLjwvc21hbGw+PC9zcGFuPgogICAgICA8aW5wdXQgdHlwZT0iY2hlY2tib3giIGNsYXNzPSJzd2l0Y2giIGRhdGEtc2V0PSJuYXR1cmFsIj48L2xhYmVsPgogICAgPGxhYmVsIGNsYXNzPSJzZXRyb3ciPjxzcGFuPlNjcm9sbCBzcGVlZDwvc3Bhbj4KICAgICAgPGlucHV0IHR5cGU9InJhbmdlIiBtaW49IjEiIG1heD0iMTIiIHN0ZXA9IjAuNSIgZGF0YS1zZXQ9InNjcm9sbFNwZWVkIj48L2xhYmVsPgogICAgPGgyPlNjcmVlbjwvaDI+CiAgICA8bGFiZWwgY2xhc3M9InNldHJvdyI+PHNwYW4+T3BlbiBhcHBzIGluIHBob25lIHNpemU8c21hbGw+QXBwcyB5b3Ugb3BlbiBvciBzd2l0Y2ggdG8gZnJvbSB0aGUgcGhvbmUgZ2V0IGEgdGFsbCwgcGhvbmUtc2hhcGVkIHdpbmRvdyBvbiB0aGUgUEMsIHNvIHRoZXkncmUgZWFzeSB0byByZWFkIGhlcmUuIFdlYnNpdGVzIHN3aXRjaCB0byB0aGVpciBtb2JpbGUgbGF5b3V0Ljwvc21hbGw+PC9zcGFuPgogICAgICA8aW5wdXQgdHlwZT0iY2hlY2tib3giIGNsYXNzPSJzd2l0Y2giIGRhdGEtc2V0PSJhdXRvUGhvbmUiPjwvbGFiZWw+CiAgICA8aDI+QXdheSBmcm9tIGhvbWUgKG1vYmlsZSBkYXRhKTwvaDI+CiAgICA8ZGl2IGNsYXNzPSJjYXJkIiBpZD0iYXdheUJveCIgc3R5bGU9ImRpc3BsYXk6ZmxleDtmbGV4LWRpcmVjdGlvbjpjb2x1bW47Z2FwOjEwcHgiPjwvZGl2PgogICAgPGgyPlR1cm4gdGhlIFBDIG9uIGZyb20geW91ciBwaG9uZTwvaDI+CiAgICA8ZGl2IGNsYXNzPSJjYXJkIiBpZD0id2FrZUJveCIgc3R5bGU9ImRpc3BsYXk6ZmxleDtmbGV4LWRpcmVjdGlvbjpjb2x1bW47Z2FwOjEwcHgiPjwvZGl2PgogICAgPGgyPlBDPC9oMj4KICAgIDxsYWJlbCBjbGFzcz0ic2V0cm93Ij48c3Bhbj5TdGFydCB3aGVuIHRoZSBQQyB0dXJucyBvbjxzbWFsbD5QQyBSZW1vdGUgc3RhcnRzIGJ5IGl0c2VsZiwgaGlkZGVuIChubyBibGFjayB3aW5kb3cpLCBldmVyeSB0aW1lIHlvdSBzaWduIGluIHRvIFdpbmRvd3MuPC9zbWFsbD48L3NwYW4+CiAgICAgIDxpbnB1dCB0eXBlPSJjaGVja2JveCIgY2xhc3M9InN3aXRjaCIgaWQ9ImF1dG9TdGFydCI+PC9sYWJlbD4KICAgIDxsYWJlbCBjbGFzcz0ic2V0cm93Ij48c3Bhbj5LZWVwIHRoZSBQQyBhd2FrZTxzbWFsbD5UaGUgUEMgd29uJ3QgZ28gdG8gc2xlZXAgb24gaXRzIG93biwgc28geW91IGNhbiBhbHdheXMgcmVhY2ggaXQgZnJvbSBhd2F5LiBVc2Ug8J+MkSBTY3JlZW4gb2ZmIChNb3JlIOKGkiBQb3dlcikgdG8gdHVybiBqdXN0IHRoZSBtb25pdG9yIG9mZi48L3NtYWxsPjwvc3Bhbj4KICAgICAgPGlucHV0IHR5cGU9ImNoZWNrYm94IiBjbGFzcz0ic3dpdGNoIiBpZD0ia2VlcEF3YWtlIj48L2xhYmVsPgogICAgPGJ1dHRvbiBjbGFzcz0iayBzbWFsbCBkYW5nZXIiIGlkPSJxdWl0QnRuIj5TdG9wIFBDIFJlbW90ZSBvbiB0aGUgUEM8L2J1dHRvbj4KICAgIDxoMj5BcHA8L2gyPgogICAgPGxhYmVsIGNsYXNzPSJzZXRyb3ciPjxzcGFuPlZpYnJhdGUgb24gdGFwczxzbWFsbD5BbmRyb2lkIG9ubHk7IGlQaG9uZXMgZG9uJ3QgYWxsb3cgaXQuPC9zbWFsbD48L3NwYW4+CiAgICAgIDxpbnB1dCB0eXBlPSJjaGVja2JveCIgY2xhc3M9InN3aXRjaCIgZGF0YS1zZXQ9ImhhcHRpY3MiPjwvbGFiZWw+CiAgICA8bGFiZWwgY2xhc3M9InNldHJvdyI+PHNwYW4+TGl2ZSBzY3JlZW4gb24gVHJhY2twYWQsIEtleWJvYXJkIGFuZCBNZWRpYTxzbWFsbD5UdXJuIG9mZiB0byBzYXZlIGJhdHRlcnkgYW5kIFdpLUZpLjwvc21hbGw+PC9zcGFuPgogICAgICA8aW5wdXQgdHlwZT0iY2hlY2tib3giIGNsYXNzPSJzd2l0Y2giIGRhdGEtc2V0PSJwcmV2aWV3Ij48L2xhYmVsPgogICAgPHAgY2xhc3M9ImhpbnQiIGlkPSJhYm91dExpbmUiIHN0eWxlPSJ0ZXh0LWFsaWduOmNlbnRlcjttYXJnaW4tdG9wOjhweCI+PC9wPgogIDwvc2VjdGlvbj4KCiAgPCEtLSBGSUxFUyAtLT4KICA8c2VjdGlvbiBjbGFzcz0idmlldyBzdWIiIGlkPSJ2LWZpbGVzIj4KICAgIDxkaXYgY2xhc3M9InN1YmhlYWQiPjxidXR0b24gY2xhc3M9ImJhY2siPuKAuSBNb3JlPC9idXR0b24+PGgzPkZpbGVzPC9oMz48L2Rpdj4KICAgIDxsYWJlbCBjbGFzcz0iayBwcmltYXJ5IiBzdHlsZT0iZGlzcGxheTpmbGV4O2FsaWduLWl0ZW1zOmNlbnRlcjtqdXN0aWZ5LWNvbnRlbnQ6Y2VudGVyO2JvcmRlci1yYWRpdXM6dmFyKC0tcmFkaXVzKTttaW4taGVpZ2h0OjUycHgiPgogICAgICDwn5OkIFNlbmQgcGhvdG9zIG9yIGZpbGVzIHRvIHRoZSBQQwogICAgICA8aW5wdXQgdHlwZT0iZmlsZSIgaWQ9ImZpbGVQaWNrIiBtdWx0aXBsZSBoaWRkZW4+CiAgICA8L2xhYmVsPgogICAgPGRpdiBpZD0idXBsb2FkcyIgY2xhc3M9Imxpc3QiPjwvZGl2PgogICAgPGRpdiBzdHlsZT0iZGlzcGxheTpmbGV4O2FsaWduLWl0ZW1zOmNlbnRlcjtqdXN0aWZ5LWNvbnRlbnQ6c3BhY2UtYmV0d2VlbiI+CiAgICAgIDxoMj5PbiB0aGUgUEM8L2gyPgogICAgICA8YnV0dG9uIGNsYXNzPSJpY29uLWJ0biIgaWQ9ImZpbGVzUmVmcmVzaCIgYXJpYS1sYWJlbD0iUmVmcmVzaCI+4oa7PC9idXR0b24+CiAgICA8L2Rpdj4KICAgIDxwIGNsYXNzPSJoaW50IiBpZD0iZmlsZXNGb2xkZXIiPkZpbGVzIHlvdSBzZW5kIGdvIGludG8gRG93bmxvYWRzIOKWuCBQQyBSZW1vdGUuIFRvIGdldCBhIGZpbGUgZnJvbSB0aGUgUEMgb250byB5b3VyIHBob25lLCBwdXQgaXQgaW4gdGhhdCBmb2xkZXIsIHRoZW4gdGFwIGl0IGhlcmUuPC9wPgogICAgPGRpdiBpZD0iZmlsZUxpc3QiIGNsYXNzPSJsaXN0Ij48L2Rpdj4KICAgIDxidXR0b24gY2xhc3M9Imsgc21hbGwiIGlkPSJvcGVuRm9sZGVyIj5PcGVuIHRoZSBmb2xkZXIgb24gdGhlIFBDPC9idXR0b24+CiAgPC9zZWN0aW9uPgoKICA8IS0tIENMSVBCT0FSRCAmIExJTktTIC0tPgogIDxzZWN0aW9uIGNsYXNzPSJ2aWV3IHN1YiIgaWQ9InYtY2xpcCI+CiAgICA8ZGl2IGNsYXNzPSJzdWJoZWFkIj48YnV0dG9uIGNsYXNzPSJiYWNrIj7igLkgTW9yZTwvYnV0dG9uPjxoMz5DbGlwYm9hcmQgJmFtcDsgbGlua3M8L2gzPjwvZGl2PgogICAgPGgyPlBob25lIOKGkiBQQzwvaDI+CiAgICA8dGV4dGFyZWEgaWQ9ImNsaXBPdXQiIGNsYXNzPSJmaWVsZCIgcGxhY2Vob2xkZXI9IlBhc3RlIG9yIHR5cGUgdGV4dCBoZXJlIj48L3RleHRhcmVhPgogICAgPGRpdiBjbGFzcz0icm93IiBzdHlsZT0iLS1uOjIiPgogICAgICA8YnV0dG9uIGNsYXNzPSJrIHNtYWxsIiBpZD0iY2xpcENvcHkiPkNvcHkgdG8gUEMgY2xpcGJvYXJkPC9idXR0b24+CiAgICAgIDxidXR0b24gY2xhc3M9Imsgc21hbGwgcHJpbWFyeSIgaWQ9ImNsaXBQYXN0ZSI+UGFzdGUgb24gUEM8L2J1dHRvbj4KICAgIDwvZGl2PgogICAgPGgyPlBDIOKGkiBQaG9uZTwvaDI+CiAgICA8YnV0dG9uIGNsYXNzPSJrIHNtYWxsIiBpZD0iY2xpcEdldCI+R2V0IHRoZSBQQydzIGNsaXBib2FyZDwvYnV0dG9uPgogICAgPHRleHRhcmVhIGlkPSJjbGlwSW4iIGNsYXNzPSJmaWVsZCIgcmVhZG9ubHkgcGxhY2Vob2xkZXI9IlRoZSBQQydzIGNsaXBib2FyZCB0ZXh0IHdpbGwgYXBwZWFyIGhlcmUiIHN0eWxlPSJtaW4taGVpZ2h0OjcwcHgiPjwvdGV4dGFyZWE+CiAgICA8YnV0dG9uIGNsYXNzPSJrIHNtYWxsIiBpZD0iY2xpcFRvUGhvbmUiIGRpc2FibGVkPkNvcHkgdG8gdGhpcyBwaG9uZTwvYnV0dG9uPgogICAgPGgyPk9wZW4gYSBsaW5rIG9uIHRoZSBQQzwvaDI+CiAgICA8aW5wdXQgaWQ9ImxpbmtVcmwiIGNsYXNzPSJmaWVsZCIgdHlwZT0idXJsIiBpbnB1dG1vZGU9InVybCIgcGxhY2Vob2xkZXI9Imh0dHBzOi8v4oCmIiBhdXRvY29tcGxldGU9Im9mZiIgYXV0b2NhcGl0YWxpemU9Im9mZiI+CiAgICA8YnV0dG9uIGNsYXNzPSJrIHNtYWxsIHByaW1hcnkiIGlkPSJsaW5rT3BlbiI+T3BlbiBpbiB0aGUgUEMncyBicm93c2VyPC9idXR0b24+CiAgPC9zZWN0aW9uPgoKICA8IS0tIE9QRU4gV0lORE9XUyAtLT4KICA8c2VjdGlvbiBjbGFzcz0idmlldyBzdWIiIGlkPSJ2LXdpbmRvd3MiPgogICAgPGRpdiBjbGFzcz0ic3ViaGVhZCIgc3R5bGU9Imp1c3RpZnktY29udGVudDpzcGFjZS1iZXR3ZWVuIj4KICAgICAgPGRpdiBzdHlsZT0iZGlzcGxheTpmbGV4O2FsaWduLWl0ZW1zOmNlbnRlcjtnYXA6NnB4Ij48YnV0dG9uIGNsYXNzPSJiYWNrIj7igLkgTW9yZTwvYnV0dG9uPjxoMz5PcGVuIHdpbmRvd3M8L2gzPjwvZGl2PgogICAgICA8YnV0dG9uIGNsYXNzPSJpY29uLWJ0biIgaWQ9IndpblJlZnJlc2giIGFyaWEtbGFiZWw9IlJlZnJlc2giPuKGuzwvYnV0dG9uPgogICAgPC9kaXY+CiAgICA8cCBjbGFzcz0iaGludCI+VGFwIGEgd2luZG93IHRvIGJyaW5nIGl0IHRvIHRoZSBmcm9udCBhbmQgc2VlIGl0LiDinJUgY2xvc2VzIGl0ICh0aGUgYXBwIG1heSBhc2sgdG8gc2F2ZSBmaXJzdCkuPC9wPgogICAgPGRpdiBpZD0id2luTGlzdCIgY2xhc3M9Imxpc3QiPjwvZGl2PgogIDwvc2VjdGlvbj4KCiAgPCEtLSBNWSBCVVRUT05TIC0tPgogIDxzZWN0aW9uIGNsYXNzPSJ2aWV3IHN1YiIgaWQ9InYtYnV0dG9ucyI+CiAgICA8ZGl2IGNsYXNzPSJzdWJoZWFkIiBzdHlsZT0ianVzdGlmeS1jb250ZW50OnNwYWNlLWJldHdlZW4iPgogICAgICA8ZGl2IHN0eWxlPSJkaXNwbGF5OmZsZXg7YWxpZ24taXRlbXM6Y2VudGVyO2dhcDo2cHgiPjxidXR0b24gY2xhc3M9ImJhY2siPuKAuSBNb3JlPC9idXR0b24+PGgzPk15IGJ1dHRvbnM8L2gzPjwvZGl2PgogICAgICA8YnV0dG9uIGNsYXNzPSJrIHNtYWxsIiBpZD0iYnRuRWRpdCI+RWRpdDwvYnV0dG9uPgogICAgPC9kaXY+CiAgICA8ZGl2IGlkPSJidG5HcmlkIiBjbGFzcz0icm93IiBzdHlsZT0iLS1uOjIiPjwvZGl2PgogICAgPGRpdiBpZD0iYnRuRWRpdG9yIiBzdHlsZT0iZGlzcGxheTpub25lO2ZsZXgtZGlyZWN0aW9uOmNvbHVtbjtnYXA6MTBweCI+CiAgICAgIDxkaXYgaWQ9ImJ0bkVkaXRMaXN0IiBjbGFzcz0ibGlzdCI+PC9kaXY+CiAgICAgIDxoMj5BZGQgYSBidXR0b248L2gyPgogICAgICA8aW5wdXQgaWQ9Im5iTGFiZWwiIGNsYXNzPSJmaWVsZCIgcGxhY2Vob2xkZXI9Ik5hbWUsIGUuZy4gRGlzY29yZCBtdXRlIiBtYXhsZW5ndGg9IjMwIj4KICAgICAgPHNlbGVjdCBpZD0ibmJLaW5kIiBjbGFzcz0iZmllbGQiPgogICAgICAgIDxvcHRpb24gdmFsdWU9ImtleXMiPktleWJvYXJkIHNob3J0Y3V0PC9vcHRpb24+CiAgICAgICAgPG9wdGlvbiB2YWx1ZT0idXJsIj5PcGVuIGEgd2Vic2l0ZTwvb3B0aW9uPgogICAgICAgIDxvcHRpb24gdmFsdWU9ImFwcCI+T3BlbiBhbiBhcHA8L29wdGlvbj4KICAgICAgICA8b3B0aW9uIHZhbHVlPSJ0ZXh0Ij5UeXBlIHNvbWUgdGV4dDwvb3B0aW9uPgogICAgICA8L3NlbGVjdD4KICAgICAgPGlucHV0IGlkPSJuYlZhbHVlIiBjbGFzcz0iZmllbGQiIGxpc3Q9ImFwcE5hbWVzIiBhdXRvY29tcGxldGU9Im9mZiIgYXV0b2NhcGl0YWxpemU9Im9mZiI+CiAgICAgIDxkYXRhbGlzdCBpZD0iYXBwTmFtZXMiPjwvZGF0YWxpc3Q+CiAgICAgIDxwIGNsYXNzPSJoaW50IiBpZD0ibmJIaW50Ij48L3A+CiAgICAgIDxidXR0b24gY2xhc3M9ImsgcHJpbWFyeSIgaWQ9Im5iQWRkIj5BZGQgYnV0dG9uPC9idXR0b24+CiAgICA8L2Rpdj4KICA8L3NlY3Rpb24+CgogIDwhLS0gU0xFRVAgVElNRVIgLS0+CiAgPHNlY3Rpb24gY2xhc3M9InZpZXcgc3ViIiBpZD0idi10aW1lciI+CiAgICA8ZGl2IGNsYXNzPSJzdWJoZWFkIj48YnV0dG9uIGNsYXNzPSJiYWNrIj7igLkgTW9yZTwvYnV0dG9uPjxoMz5TbGVlcCB0aW1lcjwvaDM+PC9kaXY+CiAgICA8ZGl2IGNsYXNzPSJjYXJkIiBpZD0idGltZXJBY3RpdmUiIHN0eWxlPSJkaXNwbGF5Om5vbmU7dGV4dC1hbGlnbjpjZW50ZXIiPgogICAgICA8ZGl2IGNsYXNzPSJoaW50IiBpZD0idGltZXJXaGF0Ij48L2Rpdj4KICAgICAgPGRpdiBjbGFzcz0iYmlnLXRpbWUiIGlkPSJ0aW1lckxlZnQiPjwvZGl2PgogICAgICA8YnV0dG9uIGNsYXNzPSJrIHNtYWxsIGRhbmdlciIgaWQ9InRpbWVyQ2FuY2VsIiBzdHlsZT0id2lkdGg6MTAwJSI+Q2FuY2VsIHRpbWVyPC9idXR0b24+CiAgICA8L2Rpdj4KICAgIDxoMj5XaGVuIHRoZSB0aW1lIGlzIHVwPC9oMj4KICAgIDxkaXYgY2xhc3M9InJvdyIgc3R5bGU9Ii0tbjoyIj4KICAgICAgPGJ1dHRvbiBjbGFzcz0iayBvbiIgZGF0YS10YWN0aW9uPSJzbGVlcCI+8J+MmSBTbGVlcDwvYnV0dG9uPgogICAgICA8YnV0dG9uIGNsYXNzPSJrIiBkYXRhLXRhY3Rpb249InNodXRkb3duIj7ij7sgU2h1dCBkb3duPC9idXR0b24+CiAgICA8L2Rpdj4KICAgIDxoMj5TdGFydCBhIHRpbWVyPC9oMj4KICAgIDxkaXYgY2xhc3M9InJvdyI+CiAgICAgIDxidXR0b24gY2xhc3M9ImsiIGRhdGEtdG1pbj0iMTUiPjE1IG1pbjwvYnV0dG9uPgogICAgICA8YnV0dG9uIGNsYXNzPSJrIiBkYXRhLXRtaW49IjMwIj4zMCBtaW48L2J1dHRvbj4KICAgICAgPGJ1dHRvbiBjbGFzcz0iayIgZGF0YS10bWluPSI0NSI+NDUgbWluPC9idXR0b24+CiAgICAgIDxidXR0b24gY2xhc3M9ImsiIGRhdGEtdG1pbj0iNjAiPjEgaG91cjwvYnV0dG9uPgogICAgICA8YnV0dG9uIGNsYXNzPSJrIiBkYXRhLXRtaW49IjkwIj4xwr0gaG91cnM8L2J1dHRvbj4KICAgICAgPGJ1dHRvbiBjbGFzcz0iayIgZGF0YS10bWluPSIxMjAiPjIgaG91cnM8L2J1dHRvbj4KICAgIDwvZGl2PgogICAgPHAgY2xhc3M9ImhpbnQiPkdvb2QgZm9yIGZhbGxpbmcgYXNsZWVwIHRvIGEgZmlsbSBvciBtdXNpYy4gVGhlIHRpbWVyIHJ1bnMgb24gdGhlIFBDLCBzbyB5b3UgY2FuIGNsb3NlIHRoZSBhcHAuPC9wPgogIDwvc2VjdGlvbj4KCiAgPCEtLSBQQyBTVEFUUyAtLT4KICA8c2VjdGlvbiBjbGFzcz0idmlldyBzdWIiIGlkPSJ2LXN0YXRzIj4KICAgIDxkaXYgY2xhc3M9InN1YmhlYWQiPjxidXR0b24gY2xhc3M9ImJhY2siPuKAuSBNb3JlPC9idXR0b24+PGgzPlBDIHN0YXRzPC9oMz48L2Rpdj4KICAgIDxkaXYgY2xhc3M9ImNhcmQiPjxkaXYgY2xhc3M9InN0YXQiPjxzcGFuPlByb2Nlc3NvciAoQ1BVKTwvc3Bhbj48YiBpZD0ic3RDcHUiPuKAkzwvYj48L2Rpdj48ZGl2IGNsYXNzPSJtZXRlciI+PGkgaWQ9Im1DcHUiPjwvaT48L2Rpdj48L2Rpdj4KICAgIDxkaXYgY2xhc3M9ImNhcmQiPjxkaXYgY2xhc3M9InN0YXQiPjxzcGFuPk1lbW9yeTwvc3Bhbj48YiBpZD0ic3RNZW0iPuKAkzwvYj48L2Rpdj48ZGl2IGNsYXNzPSJtZXRlciI+PGkgaWQ9Im1NZW0iPjwvaT48L2Rpdj48c21hbGwgY2xhc3M9ImhpbnQiIGlkPSJzdE1lbTIiPjwvc21hbGw+PC9kaXY+CiAgICA8ZGl2IGNsYXNzPSJjYXJkIj48ZGl2IGNsYXNzPSJzdGF0Ij48c3Bhbj5EaXNrPC9zcGFuPjxiIGlkPSJzdERpc2siPuKAkzwvYj48L2Rpdj48ZGl2IGNsYXNzPSJtZXRlciI+PGkgaWQ9Im1EaXNrIj48L2k+PC9kaXY+PHNtYWxsIGNsYXNzPSJoaW50IiBpZD0ic3REaXNrMiI+PC9zbWFsbD48L2Rpdj4KICAgIDxkaXYgY2xhc3M9ImNhcmQiIGlkPSJzdEJhdENhcmQiIHN0eWxlPSJkaXNwbGF5Om5vbmUiPjxkaXYgY2xhc3M9InN0YXQiPjxzcGFuPkJhdHRlcnk8L3NwYW4+PGIgaWQ9InN0QmF0Ij7igJM8L2I+PC9kaXY+PGRpdiBjbGFzcz0ibWV0ZXIiPjxpIGlkPSJtQmF0Ij48L2k+PC9kaXY+PC9kaXY+CiAgICA8ZGl2IGNsYXNzPSJjYXJkIj48ZGl2IGNsYXNzPSJzdGF0Ij48c3Bhbj5PbiBmb3I8L3NwYW4+PGIgaWQ9InN0VXAiIHN0eWxlPSJmb250LXNpemU6MThweCI+4oCTPC9iPjwvZGl2PjwvZGl2PgogIDwvc2VjdGlvbj4KCiAgPCEtLSBQUkVTRU5UQVRJT04gLS0+CiAgPHNlY3Rpb24gY2xhc3M9InZpZXcgc3ViIiBpZD0idi1wcmVzZW50Ij4KICAgIDxkaXYgY2xhc3M9InN1YmhlYWQiPjxidXR0b24gY2xhc3M9ImJhY2siPuKAuSBNb3JlPC9idXR0b24+PGgzPlByZXNlbnRhdGlvbjwvaDM+PC9kaXY+CiAgICA8ZGl2IGNsYXNzPSJwcmVzZW50Ij4KICAgICAgPGJ1dHRvbiBjbGFzcz0iayIgZGF0YS1rZXk9ImxlZnQiPuKXgDxicj5CYWNrPC9idXR0b24+CiAgICAgIDxidXR0b24gY2xhc3M9ImsgcHJpbWFyeSIgZGF0YS1rZXk9InJpZ2h0Ij5OZXh0PGJyPuKWtjwvYnV0dG9uPgogICAgPC9kaXY+CiAgICA8ZGl2IGNsYXNzPSJyb3ciIHN0eWxlPSItLW46NCI+CiAgICAgIDxidXR0b24gY2xhc3M9Imsgc21hbGwiIGRhdGEta2V5PSJmNSI+U3RhcnQ8L2J1dHRvbj4KICAgICAgPGJ1dHRvbiBjbGFzcz0iayBzbWFsbCIgZGF0YS1jb21ibz0ic2hpZnQrZjUiPkZyb20gaGVyZTwvYnV0dG9uPgogICAgICA8YnV0dG9uIGNsYXNzPSJrIHNtYWxsIiBkYXRhLWtleT0iYiI+QmxhY2s8L2J1dHRvbj4KICAgICAgPGJ1dHRvbiBjbGFzcz0iayBzbWFsbCIgZGF0YS1rZXk9ImVzYyI+RW5kPC9idXR0b24+CiAgICA8L2Rpdj4KICAgIDxwIGNsYXNzPSJoaW50Ij5Xb3JrcyB3aXRoIFBvd2VyUG9pbnQsIEdvb2dsZSBTbGlkZXMgYW5kIG1vc3Qgc2xpZGUgc2hvd3MuIE9wZW4gdGhlIHNsaWRlcyBvbiB0aGUgUEMgZmlyc3QuPC9wPgogIDwvc2VjdGlvbj4KCiAgPCEtLSBHQU1FIFBBRCAtLT4KICA8c2VjdGlvbiBjbGFzcz0idmlldyBzdWIiIGlkPSJ2LWdhbWVwYWQiPgogICAgPGRpdiBjbGFzcz0ic3ViaGVhZCIgc3R5bGU9Imp1c3RpZnktY29udGVudDpzcGFjZS1iZXR3ZWVuIj4KICAgICAgPGRpdiBzdHlsZT0iZGlzcGxheTpmbGV4O2FsaWduLWl0ZW1zOmNlbnRlcjtnYXA6NnB4Ij48YnV0dG9uIGNsYXNzPSJiYWNrIj7igLkgTW9yZTwvYnV0dG9uPjxoMz5HYW1lIHBhZDwvaDM+PC9kaXY+CiAgICAgIDxidXR0b24gY2xhc3M9Imsgc21hbGwiIGlkPSJncE1hcCI+V0FTRDwvYnV0dG9uPgogICAgPC9kaXY+CiAgICA8ZGl2IGNsYXNzPSJncCI+CiAgICAgIDxkaXYgY2xhc3M9ImRwYWQiIGlkPSJkcGFkIj4KICAgICAgICA8YnV0dG9uIGNsYXNzPSJnayIgZGF0YS1kaXI9InVwIj7ilrI8L2J1dHRvbj4KICAgICAgICA8YnV0dG9uIGNsYXNzPSJnayIgZGF0YS1kaXI9ImxlZnQiPuKXgDwvYnV0dG9uPgogICAgICAgIDxidXR0b24gY2xhc3M9ImdrIiBkYXRhLWRpcj0icmlnaHQiPuKWtjwvYnV0dG9uPgogICAgICAgIDxidXR0b24gY2xhc3M9ImdrIiBkYXRhLWRpcj0iZG93biI+4pa8PC9idXR0b24+CiAgICAgIDwvZGl2PgogICAgICA8ZGl2IGNsYXNzPSJhYnRuIj4KICAgICAgICA8YnV0dG9uIGNsYXNzPSJnayIgZGF0YS1ob2xkPSJzcGFjZSI+SnVtcDxicj48c21hbGw+U3BhY2U8L3NtYWxsPjwvYnV0dG9uPgogICAgICAgIDxidXR0b24gY2xhc3M9ImdrIiBkYXRhLWhvbGQ9ImUiPkU8L2J1dHRvbj4KICAgICAgICA8YnV0dG9uIGNsYXNzPSJnayIgZGF0YS1ob2xkPSJzaGlmdCI+U2hpZnQ8L2J1dHRvbj4KICAgICAgICA8YnV0dG9uIGNsYXNzPSJnayIgZGF0YS1ob2xkPSJxIj5RPC9idXR0b24+CiAgICAgICAgPGJ1dHRvbiBjbGFzcz0iZ2siIGRhdGEtaG9sZD0iciI+UjwvYnV0dG9uPgogICAgICAgIDxidXR0b24gY2xhc3M9ImdrIiBkYXRhLWhvbGQ9ImVzYyI+RXNjPC9idXR0b24+CiAgICAgIDwvZGl2PgogICAgPC9kaXY+CiAgICA8cCBjbGFzcz0iaGludCI+SG9sZCBidXR0b25zIHRvIGtlZXAga2V5cyBwcmVzc2VkLiBUdXJuIHlvdXIgcGhvbmUgc2lkZXdheXMgZm9yIGEgYmlnZ2VyIHBhZC4gV29ya3MgYmVzdCBpbiBzaW1wbGUgZ2FtZXMgdGhhdCB1c2UgdGhlIGtleWJvYXJkLjwvcD4KICA8L3NlY3Rpb24+CgogIDwhLS0gTVkgUENzIC0tPgogIDxzZWN0aW9uIGNsYXNzPSJ2aWV3IHN1YiIgaWQ9InYtcGNzIj4KICAgIDxkaXYgY2xhc3M9InN1YmhlYWQiPjxidXR0b24gY2xhc3M9ImJhY2siPuKAuSBNb3JlPC9idXR0b24+PGgzPk15IFBDczwvaDM+PC9kaXY+CiAgICA8ZGl2IGlkPSJwY0xpc3QiIGNsYXNzPSJsaXN0Ij48L2Rpdj4KICAgIDxoMj5BZGQgYW5vdGhlciBQQzwvaDI+CiAgICA8cCBjbGFzcz0iaGludCI+UnVuIFBDIFJlbW90ZSBvbiB0aGUgb3RoZXIgUEMsIHRoZW4gcGFzdGUgaXRzIGxpbmsgaGVyZSAob3IganVzdCBzY2FuIGl0cyBRUiBjb2RlKS48L3A+CiAgICA8aW5wdXQgaWQ9InBjQWRkTmFtZSIgY2xhc3M9ImZpZWxkIiBwbGFjZWhvbGRlcj0iTmFtZSwgZS5nLiBMYXB0b3AiIG1heGxlbmd0aD0iMzAiPgogICAgPGlucHV0IGlkPSJwY0FkZFVybCIgY2xhc3M9ImZpZWxkIiB0eXBlPSJ1cmwiIHBsYWNlaG9sZGVyPSJodHRwOi8vMTkyLjE2OC7igKY6ODc2NS8/az3igKYiIGF1dG9jYXBpdGFsaXplPSJvZmYiPgogICAgPGJ1dHRvbiBjbGFzcz0iayBwcmltYXJ5IiBpZD0icGNBZGQiPkFkZCBQQzwvYnV0dG9uPgogIDwvc2VjdGlvbj4KPC9tYWluPgoKPG5hdj4KICA8YnV0dG9uIGNsYXNzPSJhY3RpdmUiIGRhdGEtdmlldz0idi1wYWQiPjxzcGFuPvCflrHvuI88L3NwYW4+VHJhY2twYWQ8L2J1dHRvbj4KICA8YnV0dG9uIGRhdGEtdmlldz0idi1rZXlzIj48c3Bhbj7ijKjvuI88L3NwYW4+S2V5Ym9hcmQ8L2J1dHRvbj4KICA8YnV0dG9uIGRhdGEtdmlldz0idi1tZWRpYSI+PHNwYW4+8J+OtTwvc3Bhbj5NZWRpYTwvYnV0dG9uPgogIDxidXR0b24gZGF0YS12aWV3PSJ2LWFwcHMiPjxzcGFuPvCfmoA8L3NwYW4+QXBwczwvYnV0dG9uPgogIDxidXR0b24gZGF0YS12aWV3PSJ2LXNjcmVlbiI+PHNwYW4+8J+Wpe+4jzwvc3Bhbj5TY3JlZW48L2J1dHRvbj4KICA8YnV0dG9uIGRhdGEtdmlldz0idi1tb3JlIj48c3Bhbj7imLA8L3NwYW4+TW9yZTwvYnV0dG9uPgo8L25hdj4KPGRpdiBpZD0idG9hc3QiPjwvZGl2PgoKPHNjcmlwdD4KKCgpID0+IHsKICBjb25zdCAkID0gKHMsIHIgPSBkb2N1bWVudCkgPT4gci5xdWVyeVNlbGVjdG9yKHMpOwogIGNvbnN0ICQkID0gKHMsIHIgPSBkb2N1bWVudCkgPT4gWy4uLnIucXVlcnlTZWxlY3RvckFsbChzKV07CiAgY29uc3Qgc2xlZXAgPSBtcyA9PiBuZXcgUHJvbWlzZShyID0+IHNldFRpbWVvdXQociwgbXMpKTsKICBjb25zdCBzdG9yZSA9IHsKICAgIGdldChrLCBkKSB7IHRyeSB7IHJldHVybiBsb2NhbFN0b3JhZ2UuZ2V0SXRlbShrKSA/PyBkOyB9IGNhdGNoIHsgcmV0dXJuIGQ7IH0gfSwKICAgIHNldChrLCB2KSB7IHRyeSB7IGxvY2FsU3RvcmFnZS5zZXRJdGVtKGssIHYpOyB9IGNhdGNoIHt9IH0sCiAgfTsKICAvLyAtLS0tIHNldHRpbmdzIChrZXB0IG9uIHRoaXMgcGhvbmUpIC0tLS0KICBjb25zdCBERUZBVUxUUyA9IHsgdGFwQ2xpY2s6IHRydWUsIG5hdHVyYWw6IGZhbHNlLCBzY3JvbGxTcGVlZDogNCwgaGFwdGljczogdHJ1ZSwgYXV0b1Bob25lOiB0cnVlIH07CiAgbGV0IHNldHRpbmdzOyB0cnkgeyBzZXR0aW5ncyA9IHsgLi4uREVGQVVMVFMsIC4uLkpTT04ucGFyc2Uoc3RvcmUuZ2V0KCJzZXR0aW5ncyIsICJ7fSIpKSB9OyB9IGNhdGNoIHsgc2V0dGluZ3MgPSB7IC4uLkRFRkFVTFRTIH07IH0KICBjb25zdCBzYXZlU2V0dGluZ3MgPSAoKSA9PiBzdG9yZS5zZXQoInNldHRpbmdzIiwgSlNPTi5zdHJpbmdpZnkoc2V0dGluZ3MpKTsKICBjb25zdCBidXp6ID0gbXMgPT4geyBpZiAoc2V0dGluZ3MuaGFwdGljcykgbmF2aWdhdG9yLnZpYnJhdGU/Lihtcyk7IH07CiAgY29uc3Qgc2Nyb2xsU3RlcCA9IChkeCwgZHkpID0+IHsgY29uc3QgayA9IHNldHRpbmdzLm5hdHVyYWwgPyAtMSA6IDEsIHMgPSBzZXR0aW5ncy5zY3JvbGxTcGVlZDsgcmV0dXJuIFtkeCAqIHMgKiBrLCAtZHkgKiBzICoga107IH07CiAgY29uc3QgZWwgPSAodGFnLCBjbHMsIHRleHQpID0+IHsgY29uc3QgZSA9IGRvY3VtZW50LmNyZWF0ZUVsZW1lbnQodGFnKTsgaWYgKGNscykgZS5jbGFzc05hbWUgPSBjbHM7IGlmICh0ZXh0ICE9IG51bGwpIGUudGV4dENvbnRlbnQgPSB0ZXh0OyByZXR1cm4gZTsgfTsKICBjb25zdCBDT0xPUlMgPSBbIiMzYTdhZmUiLCAiI2U1NDg0ZCIsICIjMzBhNDZjIiwgIiNmNzZiMTUiLCAiIzhlNGVjNiIsICIjMTJhNTk0IiwgIiNkNjQwOWYiLCAiI2FkN2Y1OCJdOwogIGNvbnN0IGNvbG9yRm9yID0gbiA9PiB7IGxldCBoID0gMDsgZm9yIChjb25zdCBjaCBvZiBuKSBoID0gKGggKiAzMSArIGNoLmNoYXJDb2RlQXQoMCkpID4+PiAwOyByZXR1cm4gQ09MT1JTW2ggJSBDT0xPUlMubGVuZ3RoXTsgfTsKICBjb25zdCBhdmF0YXIgPSBuYW1lID0+IHsgY29uc3QgYSA9IGVsKCJzcGFuIiwgImF2YXRhciIsIChTdHJpbmcobmFtZSkubWF0Y2goL1thLXowLTldL2kpIHx8IFsiPyJdKVswXS50b1VwcGVyQ2FzZSgpKTsgYS5zdHlsZS5iYWNrZ3JvdW5kID0gY29sb3JGb3IoU3RyaW5nKG5hbWUpKTsgcmV0dXJuIGE7IH07CiAgY29uc3QgZm10Qnl0ZXMgPSBuID0+IG4gPj0gMWU5ID8gKG4gLyAxZTkpLnRvRml4ZWQoMSkgKyAiIEdCIiA6IG4gPj0gMWU2ID8gKG4gLyAxZTYpLnRvRml4ZWQoMSkgKyAiIE1CIiA6IE1hdGgubWF4KDEsIE1hdGgucm91bmQobiAvIDFlMykpICsgIiBLQiI7CiAgbGV0IHRvYXN0VGltZXI7CiAgZnVuY3Rpb24gdG9hc3QobXNnKSB7IGNvbnN0IHQgPSAkKCIjdG9hc3QiKTsgdC50ZXh0Q29udGVudCA9IG1zZzsgdC5jbGFzc0xpc3QuYWRkKCJzaG93Iik7IGNsZWFyVGltZW91dCh0b2FzdFRpbWVyKTsgdG9hc3RUaW1lciA9IHNldFRpbWVvdXQoKCkgPT4gdC5jbGFzc0xpc3QucmVtb3ZlKCJzaG93IiksIDIyMDApOyB9CgogIC8vIC0tLS0gb3RoZXIgUENzOiBhIGxpc3QgY2FuIGFycml2ZSBpbiB0aGUgbGluayAoI3Bjcz0uLi4pIHdoZW4gc3dpdGNoaW5nIFBDcyAtLS0tCiAgZnVuY3Rpb24gbG9hZFBDcygpIHsgdHJ5IHsgcmV0dXJuIEpTT04ucGFyc2Uoc3RvcmUuZ2V0KCJwY3MiLCAiW10iKSkgfHwgW107IH0gY2F0Y2ggeyByZXR1cm4gW107IH0gfQogIGZ1bmN0aW9uIHNhdmVQQ3MobGlzdCkgeyBzdG9yZS5zZXQoInBjcyIsIEpTT04uc3RyaW5naWZ5KGxpc3QpKTsgfQogIGlmIChsb2NhdGlvbi5oYXNoLnN0YXJ0c1dpdGgoIiNwY3M9IikpIHsKICAgIHRyeSB7CiAgICAgIGNvbnN0IGluY29taW5nID0gSlNPTi5wYXJzZShkZWNvZGVVUklDb21wb25lbnQobG9jYXRpb24uaGFzaC5zbGljZSg1KSkpOwogICAgICBjb25zdCBsaXN0ID0gbG9hZFBDcygpOwogICAgICBmb3IgKGNvbnN0IHAgb2YgaW5jb21pbmcpIGlmIChwICYmIHAudXJsICYmICFsaXN0LnNvbWUocSA9PiBxLnVybCA9PT0gcC51cmwpKSBsaXN0LnB1c2goeyBuYW1lOiBTdHJpbmcocC5uYW1lIHx8ICJQQyIpLnNsaWNlKDAsIDMwKSwgdXJsOiBTdHJpbmcocC51cmwpIH0pOwogICAgICBzYXZlUENzKGxpc3QpOwogICAgfSBjYXRjaCB7fQogICAgaGlzdG9yeS5yZXBsYWNlU3RhdGUobnVsbCwgIiIsIGxvY2F0aW9uLnBhdGhuYW1lICsgbG9jYXRpb24uc2VhcmNoKTsKICB9CgogIC8vIC0tLS0gYWNjZXNzIGtleSAoaW4gdGhlIFVSTCBzbyBhIEhvbWUgU2NyZWVuIHNob3J0Y3V0IGtlZXBzIGl0KSAtLS0tCiAgY29uc3QgS0VZID0gbmV3IFVSTFNlYXJjaFBhcmFtcyhsb2NhdGlvbi5zZWFyY2gpLmdldCgiayIpIHx8IHN0b3JlLmdldCgia2V5IiwgIiIpOwogIGlmIChLRVkpIHN0b3JlLnNldCgia2V5IiwgS0VZKTsKICBlbHNlIHsgJCgiI25va2V5Iikuc3R5bGUuZGlzcGxheSA9ICJibG9jayI7ICQoIm1haW4iKS5zdHlsZS5kaXNwbGF5ID0gIm5vbmUiOyB9CiAgY29uc3QgSEVSRV9VUkwgPSBsb2NhdGlvbi5vcmlnaW4gKyAiLz9rPSIgKyBlbmNvZGVVUklDb21wb25lbnQoS0VZKTsKCiAgYXN5bmMgZnVuY3Rpb24gYXBpKHBhdGgsIG9wdHMgPSB7fSkgewogICAgY29uc3QgciA9IGF3YWl0IGZldGNoKHBhdGgsIHsgbWV0aG9kOiAiUE9TVCIsIC4uLm9wdHMsIGhlYWRlcnM6IHsgIlgtS2V5IjogS0VZLCAuLi4ob3B0cy5oZWFkZXJzIHx8IHt9KSB9IH0pOwogICAgaWYgKHIuc3RhdHVzID09PSA0MDMpIHsgc2V0U3RhdHVzKGZhbHNlLCAiV3Jvbmcga2V5Iik7IHRocm93IG5ldyBFcnJvcigid3Jvbmcga2V5Iik7IH0KICAgIGlmICghci5vaykgdGhyb3cgbmV3IEVycm9yKCJlcnJvciAiICsgci5zdGF0dXMpOwogICAgcmV0dXJuIHIuaGVhZGVycy5nZXQoImNvbnRlbnQtdHlwZSIpPy5pbmNsdWRlcygianNvbiIpID8gci5qc29uKCkgOiByOwogIH0KCiAgLy8gPT09PT09PT09PT09PT09PT0gc2VuZGluZyBjb21tYW5kcyA9PT09PT09PT09PT09PT09PQogIC8vIEEgV2ViU29ja2V0IHN0cmVhbXMgaW5wdXQgd2l0aCB2ZXJ5IGxpdHRsZSBkZWxheTsgcGxhaW4gd2ViIHJlcXVlc3RzIGFyZSB0aGUgYmFja3VwLgogIGNvbnN0IHN0YXR1c0VsID0gJCgiI3N0YXR1cyIpOwogIGZ1bmN0aW9uIHNldFN0YXR1cyhvaywgbXNnKSB7IHN0YXR1c0VsLmNsYXNzTmFtZSA9IG9rID8gIm9rIiA6ICJlcnIiOyBzdGF0dXNFbC50ZXh0Q29udGVudCA9IG1zZzsgfQogIGxldCBxdWV1ZSA9IFtdLCBidXN5ID0gZmFsc2UsIGZsdXNoUXVldWVkID0gZmFsc2UsIHdzID0gbnVsbCwgd3NSZWFkeSA9IGZhbHNlLCB3c1JldHJ5ID0gMDsKCiAgZnVuY3Rpb24gY29ubmVjdFdTKCkgewogICAgaWYgKCFLRVkgfHwgd3MgfHwgZG9jdW1lbnQuaGlkZGVuKSByZXR1cm47CiAgICB0cnkgeyB3cyA9IG5ldyBXZWJTb2NrZXQoYHdzOi8vJHtsb2NhdGlvbi5ob3N0fS93cz9rPSR7ZW5jb2RlVVJJQ29tcG9uZW50KEtFWSl9YCk7IH0gY2F0Y2ggeyB3cyA9IG51bGw7IHJldHVybjsgfQogICAgd3Mub25vcGVuID0gKCkgPT4geyB3c1JlYWR5ID0gdHJ1ZTsgd3NSZXRyeSA9IDA7IHNldFN0YXR1cyh0cnVlLCAiQ29ubmVjdGVkIik7IGZsdXNoKCk7IHBpbmcoKTsgfTsKICAgIHdzLm9ubWVzc2FnZSA9IGUgPT4gewogICAgICBsZXQgbTsgdHJ5IHsgbSA9IEpTT04ucGFyc2UoZS5kYXRhKTsgfSBjYXRjaCB7IHJldHVybjsgfQogICAgICBpZiAobS5wb25nICE9IG51bGwgJiYgcGluZ3NbbS5wb25nXSkgeyBzaG93RGVsYXkocGVyZm9ybWFuY2Uubm93KCkgLSBwaW5nc1ttLnBvbmddKTsgZGVsZXRlIHBpbmdzW20ucG9uZ107IH0KICAgICAgLy8gdGhlIFBDJ3MgcmVhbCBwb2ludGVyIHBvc2l0aW9uOyB3aGlsZSB0aGUgZmluZ2VyIGlzIG1vdmluZyB3ZSB0cnVzdCBvdXIgb3duIHByZWRpY3Rpb24KICAgICAgaWYgKG0uYyAmJiBwZXJmb3JtYW5jZS5ub3coKSAtIGxhc3RMb2NhbE1vdmUgPiAyNTApIHsgY3Vyc29yUG9zID0gbS5jOyBwbGFjZUN1cnNvcigpOyB9CiAgICB9OwogICAgd3Mub25jbG9zZSA9ICgpID0+IHsgd3NSZWFkeSA9IGZhbHNlOyB3cyA9IG51bGw7IGlmICghZG9jdW1lbnQuaGlkZGVuKSBzZXRUaW1lb3V0KGNvbm5lY3RXUywgTWF0aC5taW4oODAwMCwgODAwICogKyt3c1JldHJ5KSk7IH07CiAgICB3cy5vbmVycm9yID0gKCkgPT4ge307CiAgfQogIC8vIHJvdW5kLXRyaXAgZGVsYXksIHNob3duIG5leHQgdG8gIkNvbm5lY3RlZCIgc28gbGFnIGNhbiBiZSBzZWVuLCBub3QgZ3Vlc3NlZAogIGNvbnN0IHBpbmdzID0ge307IGxldCBwaW5nSWQgPSAwLCBkZWxheXMgPSBbXTsKICBmdW5jdGlvbiBwaW5nKCkgeyBpZiAoIXdzUmVhZHkpIHJldHVybjsgcGluZ3NbKytwaW5nSWRdID0gcGVyZm9ybWFuY2Uubm93KCk7IHNlbmQoeyB0OiAicGluZyIsIGlkOiBwaW5nSWQgfSk7IH0KICBmdW5jdGlvbiBzaG93RGVsYXkobXMpIHsKICAgIGRlbGF5cyA9IFsuLi5kZWxheXMuc2xpY2UoLTQpLCBtc107CiAgICBjb25zdCBhdmcgPSBNYXRoLnJvdW5kKGRlbGF5cy5yZWR1Y2UoKGEsIGIpID0+IGEgKyBiLCAwKSAvIGRlbGF5cy5sZW5ndGgpOwogICAgc2V0U3RhdHVzKHRydWUsIGBDb25uZWN0ZWQgwrcgJHthdmd9IG1zYCk7CiAgfQogIHNldEludGVydmFsKCgpID0+IHsgaWYgKCFkb2N1bWVudC5oaWRkZW4pIHBpbmcoKTsgfSwgMjAwMCk7CiAgY29uc3QgTUVSR0UgPSBuZXcgU2V0KFsibW92ZSIsICJzY3JvbGwiXSksIFJFUExBQ0UgPSBuZXcgU2V0KFsidm9sdW1lIl0pOwogIGZ1bmN0aW9uIHNlbmQoY21kKSB7CiAgICBjb25zdCBsYXN0ID0gcXVldWVbcXVldWUubGVuZ3RoIC0gMV07CiAgICBpZiAobGFzdCAmJiBsYXN0LnQgPT09IGNtZC50ICYmIE1FUkdFLmhhcyhjbWQudCkpIHsgbGFzdC5keCArPSBjbWQuZHg7IGxhc3QuZHkgKz0gY21kLmR5OyB9CiAgICBlbHNlIGlmIChSRVBMQUNFLmhhcyhjbWQudCkpIHsgcXVldWUgPSBxdWV1ZS5maWx0ZXIoYyA9PiBjLnQgIT09IGNtZC50KTsgcXVldWUucHVzaChjbWQpOyB9CiAgICBlbHNlIHF1ZXVlLnB1c2goY21kKTsKICAgIGlmICghZmx1c2hRdWV1ZWQpIHsgZmx1c2hRdWV1ZWQgPSB0cnVlOyBxdWV1ZU1pY3JvdGFzaygoKSA9PiB7IGZsdXNoUXVldWVkID0gZmFsc2U7IGZsdXNoKCk7IH0pOyB9CiAgfQogIGFzeW5jIGZ1bmN0aW9uIGZsdXNoKCkgewogICAgaWYgKCFxdWV1ZS5sZW5ndGgpIHJldHVybjsKICAgIGlmICh3c1JlYWR5ICYmIHdzICYmIHdzLnJlYWR5U3RhdGUgPT09IDEpIHsKICAgICAgaWYgKHdzLmJ1ZmZlcmVkQW1vdW50ID4gNDA5NikgeyBzZXRUaW1lb3V0KGZsdXNoLCA4KTsgcmV0dXJuOyB9ICAvLyBuZXR3b3JrIGJ1c3k6IGxldCBtb3ZlcyBwaWxlIHVwIGFuZCBtZXJnZQogICAgICB3cy5zZW5kKEpTT04uc3RyaW5naWZ5KHF1ZXVlKSk7IHF1ZXVlID0gW107CiAgICAgIHJldHVybjsKICAgIH0KICAgIGlmIChidXN5KSByZXR1cm47CiAgICBidXN5ID0gdHJ1ZTsKICAgIGNvbnN0IGJhdGNoID0gcXVldWU7IHF1ZXVlID0gW107CiAgICB0cnkgewogICAgICBjb25zdCByID0gYXdhaXQgZmV0Y2goIi9hcGkiLCB7IG1ldGhvZDogIlBPU1QiLCBoZWFkZXJzOiB7ICJYLUtleSI6IEtFWSwgIkNvbnRlbnQtVHlwZSI6ICJhcHBsaWNhdGlvbi9qc29uIiB9LCBib2R5OiBKU09OLnN0cmluZ2lmeShiYXRjaCkgfSk7CiAgICAgIGlmIChyLnN0YXR1cyA9PT0gNDAzKSBzZXRTdGF0dXMoZmFsc2UsICJXcm9uZyBrZXkiKTsKICAgICAgZWxzZSBzZXRTdGF0dXMoci5vaywgci5vayA/ICJDb25uZWN0ZWQgKHNsb3cgbW9kZSkiIDogIkVycm9yICIgKyByLnN0YXR1cyk7CiAgICB9IGNhdGNoIHsgc2V0U3RhdHVzKGZhbHNlLCAiUEMgbm90IHJlYWNoYWJsZSIpOyB9CiAgICBidXN5ID0gZmFsc2U7CiAgICBpZiAocXVldWUubGVuZ3RoKSBmbHVzaCgpOwogIH0KICAvLyBrZWVwIHRoZSBzdGF0dXMgKGFuZCBQQyBuYW1lKSBmcmVzaAogIC8vIC0tLS0gV2ktRmkgLyBWUE4gc3dpdGNoOiB0aGUgc2FtZSBQQyBoYXMgYSBob21lIChXaS1GaSkgbGluayBhbmQgYW4gYXdheSAoVGFpbHNjYWxlIFZQTikgbGluayAtLS0tCiAgY29uc3QgaXNWcG5Ib3N0ID0gaCA9PiAvXjEwMFwuKDZbNC05XXxbNy05XVxkfDFbMDFdXGR8MTJbMC03XSlcLi8udGVzdChoKTsKICBjb25zdCBvblZwbiA9IGlzVnBuSG9zdChsb2NhdGlvbi5ob3N0bmFtZSk7CiAgbGV0IGxpbmtzOyB0cnkgeyBsaW5rcyA9IEpTT04ucGFyc2Uoc3RvcmUuZ2V0KCJsaW5rcyIsICJ7fSIpKSB8fCB7fTsgfSBjYXRjaCB7IGxpbmtzID0ge307IH0KICBjb25zdCBzYW1lS2V5ID0gdSA9PiB7IHRyeSB7IHJldHVybiBuZXcgVVJMKHUpLnNlYXJjaFBhcmFtcy5nZXQoImsiKSA9PT0gS0VZOyB9IGNhdGNoIHsgcmV0dXJuIGZhbHNlOyB9IH07CiAgZnVuY3Rpb24gb3RoZXJMaW5rKCkgewogICAgY29uc3QgdSA9IG9uVnBuID8gbGlua3MuaG9tZSA6IGxpbmtzLmF3YXk7CiAgICByZXR1cm4gdSAmJiBzYW1lS2V5KHUpICYmIG5ldyBVUkwodSkuaG9zdCAhPT0gbG9jYXRpb24uaG9zdCA/IHUgOiBudWxsOwogIH0KICBmdW5jdGlvbiBnb1RvKHVybCkgeyBsb2NhdGlvbi5ocmVmID0gdXJsICsgIiNwY3M9IiArIGVuY29kZVVSSUNvbXBvbmVudChKU09OLnN0cmluZ2lmeShsb2FkUENzKCkpKTsgfQogIGZ1bmN0aW9uIHJlbmRlck5ldChyZWFjaGFibGUpIHsKICAgIGNvbnN0IHBpbGwgPSAkKCIjbmV0UGlsbCIpLCBvdGhlciA9IG90aGVyTGluaygpOwogICAgcGlsbC5oaWRkZW4gPSAhb3RoZXIgJiYgIW9uVnBuOwogICAgcGlsbC50ZXh0Q29udGVudCA9IG9uVnBuID8gIvCflJIgVlBOIiA6ICLwn5O2IFdpLUZpIjsKICAgIHBpbGwuY2xhc3NMaXN0LnRvZ2dsZSgidnBuIiwgb25WcG4pOwogICAgY29uc3QgYmFyID0gJCgiI25ldEJhciIpLCB3YWtlID0gd2FrZUxpbmsoKTsKICAgIGJhci5oaWRkZW4gPSByZWFjaGFibGUgIT09IGZhbHNlIHx8ICghb3RoZXIgJiYgIXdha2UpOwogICAgaWYgKCFiYXIuaGlkZGVuKSB7CiAgICAgICQoIiNuZXRCYXJUZXh0IikudGV4dENvbnRlbnQgPSB3YWtlID8gIkNhbid0IHJlYWNoIHRoZSBQQy4gSXMgaXQgb2ZmIG9yIGFzbGVlcD8iCiAgICAgICAgOiBvblZwbiA/ICJDYW4ndCByZWFjaCB0aGUgUEMgb3ZlciB0aGUgVlBOLiIgOiAiQ2FuJ3QgcmVhY2ggdGhlIFBDIG9uIFdpLUZpLiI7CiAgICAgICQoIiNuZXRCYXJCdG4iKS5oaWRkZW4gPSAhb3RoZXI7CiAgICAgICQoIiNuZXRCYXJCdG4iKS50ZXh0Q29udGVudCA9IG9uVnBuID8gIlVzZSBXaS1GaSIgOiAiVXNlIFZQTiI7CiAgICAgICQoIiN3YWtlQmFyQnRuIikuaGlkZGVuID0gIXdha2U7CiAgICB9CiAgfQogICQoIiNuZXRQaWxsIikuYWRkRXZlbnRMaXN0ZW5lcigiY2xpY2siLCAoKSA9PiB7CiAgICBjb25zdCBvdGhlciA9IG90aGVyTGluaygpOwogICAgaWYgKCFvdGhlcikgeyB0b2FzdChvblZwbiA/ICJIb21lIFdpLUZpIGxpbmsgbm90IGtub3duIHlldCIgOiAiU2V0IHVwIHRoZSBWUE4gZmlyc3Q6IE1vcmUg4oaSIFNldHRpbmdzIOKGkiBBd2F5IGZyb20gaG9tZSIpOyByZXR1cm47IH0KICAgIGlmIChjb25maXJtKG9uVnBuID8gIlN3aXRjaCB0byB5b3VyIGhvbWUgV2ktRmkgY29ubmVjdGlvbj8gKFVzZSB0aGlzIHdoZW4geW91J3JlIGF0IGhvbWUuKSIgOiAiU3dpdGNoIHRvIHRoZSBWUE4gY29ubmVjdGlvbj8gKFVzZSB0aGlzIHdoZW4geW91J3JlIGF3YXkuIFRhaWxzY2FsZSBtdXN0IGJlIG9uLikiKSkgZ29UbyhvdGhlcik7CiAgfSk7CiAgJCgiI25ldEJhckJ0biIpLmFkZEV2ZW50TGlzdGVuZXIoImNsaWNrIiwgKCkgPT4geyBjb25zdCBvID0gb3RoZXJMaW5rKCk7IGlmIChvKSBnb1RvKG8pOyB9KTsKICAvLyAtLS0tIFdha2UgUEM6IGEgaGVscGVyIGF0IGhvbWUgKHdha2VfaGVscGVyLnB5KSBjYW4gdHVybiB0aGlzIFBDIG9uIHdoZW4gaXQncyBvZmYgLS0tLQogIGZ1bmN0aW9uIHdha2VMaW5rKCkgewogICAgY29uc3QgdyA9IGxpbmtzLndha2U7CiAgICBpZiAoIXcpIHJldHVybiBudWxsOwogICAgcmV0dXJuIG9uVnBuID8gdy5hd2F5IHx8IG51bGwgOiB3LnVybCB8fCBudWxsOwogIH0KICAkKCIjd2FrZUJhckJ0biIpLmFkZEV2ZW50TGlzdGVuZXIoImNsaWNrIiwgKCkgPT4geyBjb25zdCB3ID0gd2FrZUxpbmsoKTsgaWYgKHcpIGxvY2F0aW9uLmhyZWYgPSB3OyB9KTsKICByZW5kZXJOZXQobnVsbCk7CgogIGxldCBwY0luZm8gPSB7fTsKICBhc3luYyBmdW5jdGlvbiBjaGVja0luKCkgewogICAgaWYgKCFLRVkpIHJldHVybjsKICAgIHRyeSB7CiAgICAgIGNvbnN0IGluZm8gPSBhd2FpdCBhcGkoIi9hcGkvaW5mbyIpOwogICAgICBwY0luZm8gPSBpbmZvOwogICAgICBpZiAoaW5mby5ob21lIHx8IGluZm8uYXdheSB8fCBpbmZvLndha2UpIHsKICAgICAgICBsaW5rcyA9IHsgaG9tZTogaW5mby5ob21lIHx8IGxpbmtzLmhvbWUsIGF3YXk6IGluZm8uYXdheSB8fCBsaW5rcy5hd2F5LCB3YWtlOiBpbmZvLndha2UgfHwgbGlua3Mud2FrZSB9OwogICAgICAgIGlmIChvblZwbikgbGlua3MuYXdheSA9IGxvY2F0aW9uLm9yaWdpbiArICIvP2s9IiArIGVuY29kZVVSSUNvbXBvbmVudChLRVkpOwogICAgICAgIHN0b3JlLnNldCgibGlua3MiLCBKU09OLnN0cmluZ2lmeShsaW5rcykpOwogICAgICB9CiAgICAgIHJlbmRlck5ldCh0cnVlKTsKICAgICAgaWYgKCF3c1JlYWR5KSBzZXRTdGF0dXModHJ1ZSwgIkNvbm5lY3RlZCAoc2xvdyBtb2RlKSIpOwogICAgICBlbHNlIGlmICghZGVsYXlzLmxlbmd0aCkgc2V0U3RhdHVzKHRydWUsICJDb25uZWN0ZWQiKTsKICAgICAgJCgiI3BjTmFtZSIpLnRleHRDb250ZW50ID0gaW5mby5uYW1lID8gIiDCtyAiICsgaW5mby5uYW1lIDogIiI7CiAgICAgIHJlbWVtYmVyVGhpc1BDKGluZm8ubmFtZSk7CiAgICB9IGNhdGNoIChlKSB7IGlmIChlLm1lc3NhZ2UgIT09ICJ3cm9uZyBrZXkiKSB7IHNldFN0YXR1cyhmYWxzZSwgIlBDIG5vdCByZWFjaGFibGUiKTsgcmVuZGVyTmV0KGZhbHNlKTsgfSB9CiAgfQogIGNoZWNrSW4oKTsgY29ubmVjdFdTKCk7CiAgc2V0SW50ZXJ2YWwoKCkgPT4geyBpZiAoIWRvY3VtZW50LmhpZGRlbikgY2hlY2tJbigpOyB9LCA2MDAwKTsKICBkb2N1bWVudC5hZGRFdmVudExpc3RlbmVyKCJ2aXNpYmlsaXR5Y2hhbmdlIiwgKCkgPT4gewogICAgaWYgKGRvY3VtZW50LmhpZGRlbikgeyBncFJlc2V0KCk7IH0KICAgIGVsc2UgeyBjaGVja0luKCk7IGNvbm5lY3RXUygpOyBvblNob3coY3VycmVudCk7IH0KICB9KTsKCiAgLy8gPT09PT09PT09PT09PT09PT0gdmlld3MgJiBuYXZpZ2F0aW9uID09PT09PT09PT09PT09PT09CiAgY29uc3QgTUFJTiA9IG5ldyBTZXQoJCQoIm5hdiBidXR0b24iKS5tYXAoYiA9PiBiLmRhdGFzZXQudmlldykpOwogIGxldCBjdXJyZW50ID0gInYtcGFkIjsKICBjb25zdCBzaG93SG9va3MgPSB7fTsKICBmdW5jdGlvbiBzaG93VmlldyhpZCkgewogICAgaWYgKCEkKCIjIiArIGlkKSkgaWQgPSAidi1wYWQiOwogICAgaWYgKGN1cnJlbnQgPT09ICJ2LWdhbWVwYWQiICYmIGlkICE9PSAidi1nYW1lcGFkIikgZ3BSZXNldCgpOwogICAgY3VycmVudCA9IGlkOwogICAgJCQoIi52aWV3IikuZm9yRWFjaCh2ID0+IHYuY2xhc3NMaXN0LnRvZ2dsZSgiYWN0aXZlIiwgdi5pZCA9PT0gaWQpKTsKICAgIGNvbnN0IG5hdklkID0gTUFJTi5oYXMoaWQpID8gaWQgOiAidi1tb3JlIjsKICAgICQkKCJuYXYgYnV0dG9uIikuZm9yRWFjaChiID0+IGIuY2xhc3NMaXN0LnRvZ2dsZSgiYWN0aXZlIiwgYi5kYXRhc2V0LnZpZXcgPT09IG5hdklkKSk7CiAgICBzdG9yZS5zZXQoInRhYiIsIGlkKTsKICAgIHBsYWNlUHJldmlldygpOwogICAgb25TaG93KGlkKTsKICB9CiAgZnVuY3Rpb24gb25TaG93KGlkKSB7IGlmIChpZCA9PT0gY3VycmVudCAmJiBzaG93SG9va3NbaWRdKSBzaG93SG9va3NbaWRdKCk7IH0KICBjb25zdCBpc1Nob3dpbmcgPSBpZCA9PiBjdXJyZW50ID09PSBpZCAmJiAhZG9jdW1lbnQuaGlkZGVuOwogIC8vIHJ1biBmbiBldmVyeSBtcyB3aGlsZSBhIHZpZXcgaXMgb3BlbgogIGNvbnN0IGxvb3BzID0ge307CiAgZnVuY3Rpb24gd2hpbGVTaG93aW5nKGlkLCBmbiwgbXMpIHsKICAgIGlmIChsb29wc1tpZF0pIHJldHVybjsKICAgIGxvb3BzW2lkXSA9IHRydWU7CiAgICAoYXN5bmMgKCkgPT4geyB3aGlsZSAoaXNTaG93aW5nKGlkKSkgeyB0cnkgeyBhd2FpdCBmbigpOyB9IGNhdGNoIHt9IGF3YWl0IHNsZWVwKG1zKTsgfSBsb29wc1tpZF0gPSBmYWxzZTsgfSkoKTsKICB9CiAgJCQoIm5hdiBidXR0b24iKS5mb3JFYWNoKGIgPT4gYi5hZGRFdmVudExpc3RlbmVyKCJjbGljayIsICgpID0+IHNob3dWaWV3KGIuZGF0YXNldC52aWV3KSkpOwogICQkKCJbZGF0YS1nb10iKS5mb3JFYWNoKGIgPT4gYi5hZGRFdmVudExpc3RlbmVyKCJjbGljayIsICgpID0+IHNob3dWaWV3KGIuZGF0YXNldC5nbykpKTsKICAkJCgiLnN1YiAuYmFjayIpLmZvckVhY2goYiA9PiBiLmFkZEV2ZW50TGlzdGVuZXIoImNsaWNrIiwgKCkgPT4gc2hvd1ZpZXcoInYtbW9yZSIpKSk7CiAgJCgiI3BjTmFtZSIpLmFkZEV2ZW50TGlzdGVuZXIoImNsaWNrIiwgKCkgPT4gc2hvd1ZpZXcoInYtcGNzIikpOwoKICAvLyBhIGxpdHRsZSBidXp6IG9uIGJ1dHRvbiB0YXBzIChBbmRyb2lkOyBpUGhvbmVzIGlnbm9yZSB0aGlzKQogIGRvY3VtZW50LmFkZEV2ZW50TGlzdGVuZXIoImNsaWNrIiwgZSA9PiB7IGlmIChlLnRhcmdldC5jbG9zZXN0KCJidXR0b24sIC50aWxlIikpIGJ1enooOCk7IH0pOwoKICAvLyA9PT09PT09PT09PT09PT09PSB0cmFja3BhZCA9PT09PT09PT09PT09PT09PQogIGNvbnN0IHBhZCA9ICQoIiNwYWQiKSwgc3BlZWQgPSAkKCIjc3BlZWQiKTsKICBzcGVlZC52YWx1ZSA9IHN0b3JlLmdldCgic3BlZWQyIiwgc3BlZWQudmFsdWUpOwogIHNwZWVkLmFkZEV2ZW50TGlzdGVuZXIoImlucHV0IiwgKCkgPT4gc3RvcmUuc2V0KCJzcGVlZDIiLCBzcGVlZC52YWx1ZSkpOwogIGNvbnN0IGNlbnRlciA9IHQgPT4geyBsZXQgeCA9IDAsIHkgPSAwOyBmb3IgKGNvbnN0IHAgb2YgdCkgeyB4ICs9IHAuY2xpZW50WDsgeSArPSBwLmNsaWVudFk7IH0gcmV0dXJuIHsgeDogeCAvIHQubGVuZ3RoLCB5OiB5IC8gdC5sZW5ndGgsIG46IHQubGVuZ3RoIH07IH07CiAgbGV0IGxhc3QgPSBudWxsLCBzdGFydCA9IDAsIG1vdmVkID0gMCwgbWF4VG91Y2hlcyA9IDAsIGxhc3RUID0gMCwgcnggPSAwLCByeSA9IDAsIHN4ID0gMCwgc3kgPSAwOwogIGxldCBwYWREb3duID0gZmFsc2UsIHBhZFVwQXQgPSAwLCBsYXN0TG9jYWxNb3ZlID0gMDsKICBsZXQgbGFzdFRhcEF0ID0gMCwgZHJhZ0NhbmRpZGF0ZSA9IGZhbHNlLCBkcmFnZ2luZyA9IGZhbHNlOyAgIC8vIHRhcCB0d2ljZSBhbmQgaG9sZCA9IGRyYWcsIGxpa2UgYSBsYXB0b3AKICAvLyBtb3ZlIHRoZSBwb2ludGVyIGRyYXduIG9uIHRoZSBwaG9uZSBzdHJhaWdodCBhd2F5LCB3aXRob3V0IHdhaXRpbmcgZm9yIHRoZSBQQwogIGZ1bmN0aW9uIG51ZGdlQ3Vyc29yKGR4LCBkeSkgewogICAgbGFzdExvY2FsTW92ZSA9IHBlcmZvcm1hbmNlLm5vdygpOwogICAgaWYgKGN1cnNvclBvcykgeyBjdXJzb3JQb3MgPSBbY3Vyc29yUG9zWzBdICsgZHgsIGN1cnNvclBvc1sxXSArIGR5XTsgcGxhY2VDdXJzb3IoKTsgfQogIH0KICAvLyBTcGVlZCBjdXJ2ZTogc2xvdyBmaW5nZXIgPSBwcmVjaXNlIChzbWFsbCBzdGVwcyksIGZhc3QgZmxpY2sgPSBjb3ZlcnMgdGhlIHNjcmVlbi4KICBmdW5jdGlvbiBnYWluKGRpc3QsIGR0KSB7CiAgICBjb25zdCB2ID0gZGlzdCAvIE1hdGgubWF4KGR0LCA0KTsgICAgICAgICAgICAgICAgICAgICAgICAvLyBmaW5nZXIgc3BlZWQgaW4gcHggcGVyIG1zCiAgICBjb25zdCB0ID0gTWF0aC5taW4oMSwgTWF0aC5tYXgoMCwgKHYgLSAwLjE1KSAvIDEuNDUpKTsKICAgIHJldHVybiArc3BlZWQudmFsdWUgKiAoMC44ICsgMi4yICogdCAqIHQgKiAoMyAtIDIgKiB0KSk7ICAvLyBzbW9vdGggc3RlcCBmcm9tIDAuOHggdG8gM3gKICB9CiAgcGFkLmFkZEV2ZW50TGlzdGVuZXIoInRvdWNoc3RhcnQiLCBlID0+IHsKICAgIGUucHJldmVudERlZmF1bHQoKTsKICAgIGlmICghbWF4VG91Y2hlcykgewogICAgICBzdGFydCA9IHBlcmZvcm1hbmNlLm5vdygpOyBtb3ZlZCA9IDA7IHJ4ID0gcnkgPSBzeCA9IHN5ID0gMDsKICAgICAgZHJhZ0NhbmRpZGF0ZSA9IHNldHRpbmdzLnRhcENsaWNrICYmIGUudG91Y2hlcy5sZW5ndGggPT09IDEgJiYgc3RhcnQgLSBsYXN0VGFwQXQgPCAzMDA7CiAgICB9CiAgICBwYWREb3duID0gdHJ1ZTsKICAgIG1heFRvdWNoZXMgPSBNYXRoLm1heChtYXhUb3VjaGVzLCBlLnRvdWNoZXMubGVuZ3RoKTsKICAgIGlmIChtYXhUb3VjaGVzID4gMSkgZHJhZ0NhbmRpZGF0ZSA9IGZhbHNlOwogICAgbGFzdCA9IGNlbnRlcihlLnRvdWNoZXMpOyBsYXN0VCA9IGUudGltZVN0YW1wOwogIH0sIHsgcGFzc2l2ZTogZmFsc2UgfSk7CiAgcGFkLmFkZEV2ZW50TGlzdGVuZXIoInRvdWNobW92ZSIsIGUgPT4gewogICAgZS5wcmV2ZW50RGVmYXVsdCgpOwogICAgY29uc3QgYyA9IGNlbnRlcihlLnRvdWNoZXMpOwogICAgaWYgKCFsYXN0IHx8IGMubiAhPT0gbGFzdC5uKSB7IGxhc3QgPSBjOyBsYXN0VCA9IGUudGltZVN0YW1wOyByZXR1cm47IH0KICAgIGNvbnN0IGR4ID0gYy54IC0gbGFzdC54LCBkeSA9IGMueSAtIGxhc3QueSwgZHQgPSBlLnRpbWVTdGFtcCAtIGxhc3RUOwogICAgbW92ZWQgKz0gTWF0aC5hYnMoZHgpICsgTWF0aC5hYnMoZHkpOwogICAgaWYgKGMubiA9PT0gMSkgewogICAgICBpZiAoZHJhZ0NhbmRpZGF0ZSAmJiAhZHJhZ2dpbmcgJiYgbW92ZWQgPiAxMikgeyBkcmFnZ2luZyA9IHRydWU7IHNlbmQoeyB0OiAiYnV0dG9uIiwgYjogImxlZnQiLCBhOiAiZG93biIgfSk7IGJ1enooMTUpOyB9CiAgICAgIGNvbnN0IGcgPSBnYWluKE1hdGguaHlwb3QoZHgsIGR5KSwgZHQpOwogICAgICByeCArPSBkeCAqIGc7IHJ5ICs9IGR5ICogZzsgICAgICAgICAgICAgICAgICAgICAgICAgICAgLy8ga2VlcCB0aGUgZnJhY3Rpb25zIHNvIHNsb3cgbW92ZXMgc3RpbGwgbW92ZQogICAgICBjb25zdCBpeCA9IE1hdGgudHJ1bmMocngpLCBpeSA9IE1hdGgudHJ1bmMocnkpOwogICAgICByeCAtPSBpeDsgcnkgLT0gaXk7CiAgICAgIGlmIChpeCB8fCBpeSkgeyBzZW5kKHsgdDogIm1vdmUiLCBkeDogaXgsIGR5OiBpeSB9KTsgbnVkZ2VDdXJzb3IoaXgsIGl5KTsgfQogICAgfSBlbHNlIHsKICAgICAgY29uc3QgW2F4LCBheV0gPSBzY3JvbGxTdGVwKGR4LCBkeSk7CiAgICAgIHN4ICs9IGF4OyBzeSArPSBheTsKICAgICAgY29uc3QgaXggPSBNYXRoLnRydW5jKHN4KSwgaXkgPSBNYXRoLnRydW5jKHN5KTsKICAgICAgc3ggLT0gaXg7IHN5IC09IGl5OwogICAgICBpZiAoaXggfHwgaXkpIHNlbmQoeyB0OiAic2Nyb2xsIiwgZHg6IGl4LCBkeTogaXkgfSk7CiAgICB9CiAgICBsYXN0ID0gYzsgbGFzdFQgPSBlLnRpbWVTdGFtcDsKICB9LCB7IHBhc3NpdmU6IGZhbHNlIH0pOwogIHBhZC5hZGRFdmVudExpc3RlbmVyKCJ0b3VjaGVuZCIsIGUgPT4gewogICAgZS5wcmV2ZW50RGVmYXVsdCgpOwogICAgaWYgKGUudG91Y2hlcy5sZW5ndGgpIHsgbGFzdCA9IGNlbnRlcihlLnRvdWNoZXMpOyBsYXN0VCA9IGUudGltZVN0YW1wOyByZXR1cm47IH0KICAgIGlmIChkcmFnZ2luZykgeyBzZW5kKHsgdDogImJ1dHRvbiIsIGI6ICJsZWZ0IiwgYTogInVwIiB9KTsgZHJhZ2dpbmcgPSBmYWxzZTsgfQogICAgZWxzZSBpZiAoc2V0dGluZ3MudGFwQ2xpY2sgJiYgcGVyZm9ybWFuY2Uubm93KCkgLSBzdGFydCA8IDI1MCAmJiBtb3ZlZCA8IDEyKSB7CiAgICAgIC8vIDEgZmluZ2VyID0gbGVmdCBjbGljaywgMiA9IHJpZ2h0IGNsaWNrLCAzID0gbWlkZGxlIGNsaWNrIChvcGVucyBsaW5rcyBpbiBhIG5ldyB0YWIpCiAgICAgIGNvbnN0IGIgPSBtYXhUb3VjaGVzID49IDMgPyAibWlkZGxlIiA6IG1heFRvdWNoZXMgPT09IDIgPyAicmlnaHQiIDogImxlZnQiOwogICAgICBzZW5kKHsgdDogImJ1dHRvbiIsIGIsIGE6ICJjbGljayIgfSk7CiAgICAgIGlmIChiID09PSAibGVmdCIpIGxhc3RUYXBBdCA9IHBlcmZvcm1hbmNlLm5vdygpOwogICAgfQogICAgbWF4VG91Y2hlcyA9IDA7IGxhc3QgPSBudWxsOyBwYWREb3duID0gZmFsc2U7IHBhZFVwQXQgPSBwZXJmb3JtYW5jZS5ub3coKTsgZHJhZ0NhbmRpZGF0ZSA9IGZhbHNlOwogIH0sIHsgcGFzc2l2ZTogZmFsc2UgfSk7CiAgcGFkLmFkZEV2ZW50TGlzdGVuZXIoInRvdWNoY2FuY2VsIiwgKCkgPT4gewogICAgaWYgKGRyYWdnaW5nKSB7IHNlbmQoeyB0OiAiYnV0dG9uIiwgYjogImxlZnQiLCBhOiAidXAiIH0pOyBkcmFnZ2luZyA9IGZhbHNlOyB9CiAgICBtYXhUb3VjaGVzID0gMDsgbGFzdCA9IG51bGw7IHBhZERvd24gPSBmYWxzZTsgcGFkVXBBdCA9IHBlcmZvcm1hbmNlLm5vdygpOyBkcmFnQ2FuZGlkYXRlID0gZmFsc2U7CiAgfSk7CiAgJCQoIltkYXRhLWJ0bl0iKS5mb3JFYWNoKGIgPT4gYi5hZGRFdmVudExpc3RlbmVyKCJjbGljayIsICgpID0+IHNlbmQoeyB0OiAiYnV0dG9uIiwgYjogYi5kYXRhc2V0LmJ0biwgYTogImNsaWNrIiB9KSkpOwogIGNvbnN0IGRyYWcgPSAkKCIjZHJhZyIpOwogIGRyYWcuYWRkRXZlbnRMaXN0ZW5lcigiY2xpY2siLCAoKSA9PiB7CiAgICBjb25zdCBvbiA9ICFkcmFnLmNsYXNzTGlzdC5jb250YWlucygib24iKTsKICAgIGRyYWcuY2xhc3NMaXN0LnRvZ2dsZSgib24iLCBvbik7CiAgICBkcmFnLnRleHRDb250ZW50ID0gb24gPyAiUmVsZWFzZSIgOiAiSG9sZCI7CiAgICBzZW5kKHsgdDogImJ1dHRvbiIsIGI6ICJsZWZ0IiwgYTogb24gPyAiZG93biIgOiAidXAiIH0pOwogIH0pOwoKICAvLyA9PT09PT09PT09PT09PT09PSBrZXlib2FyZCA9PT09PT09PT09PT09PT09PQogIGNvbnN0IG1vZHMgPSBuZXcgU2V0KCk7CiAgY29uc3QgdGFrZU1vZHMgPSAoKSA9PiB7IGNvbnN0IG0gPSBbLi4ubW9kc107IG1vZHMuY2xlYXIoKTsgJCQoIltkYXRhLW1vZF0iKS5mb3JFYWNoKGIgPT4gYi5jbGFzc0xpc3QucmVtb3ZlKCJvbiIpKTsgcmV0dXJuIG07IH07CiAgJCQoIltkYXRhLW1vZF0iKS5mb3JFYWNoKGIgPT4gYi5hZGRFdmVudExpc3RlbmVyKCJjbGljayIsICgpID0+IHsKICAgIGNvbnN0IG0gPSBiLmRhdGFzZXQubW9kOwogICAgbW9kcy5oYXMobSkgPyBtb2RzLmRlbGV0ZShtKSA6IG1vZHMuYWRkKG0pOwogICAgYi5jbGFzc0xpc3QudG9nZ2xlKCJvbiIsIG1vZHMuaGFzKG0pKTsKICB9KSk7CiAgJCQoIltkYXRhLWtleV0iKS5mb3JFYWNoKGIgPT4gYi5hZGRFdmVudExpc3RlbmVyKCJjbGljayIsICgpID0+IHNlbmQoeyB0OiAia2V5IiwgazogYi5kYXRhc2V0LmtleSwgbW9kczogdGFrZU1vZHMoKSB9KSkpOwogICQkKCJbZGF0YS1jb21ib10iKS5mb3JFYWNoKGIgPT4gYi5hZGRFdmVudExpc3RlbmVyKCJjbGljayIsICgpID0+IHsKICAgIGNvbnN0IHBhcnRzID0gYi5kYXRhc2V0LmNvbWJvLnNwbGl0KCIrIik7CiAgICBzZW5kKHsgdDogImtleSIsIGs6IHBhcnRzLnBvcCgpLCBtb2RzOiBwYXJ0cyB9KTsKICB9KSk7CiAgLy8gTGl2ZSB0eXBpbmcuIEFuZHJvaWQga2V5Ym9hcmRzIHR5cGUgaW4gImNvbXBvc2l0aW9ucyIgdGhhdCBjYW4ndCBiZSBpbnRlcmNlcHRlZCBrZXkgYnkKICAvLyBrZXksIHNvIHdlIGNvbXBhcmUgdGhlIGJveCBiZWZvcmUvYWZ0ZXIgZWFjaCBjaGFuZ2UgYW5kIHNlbmQgdGhlIGRpZmZlcmVuY2UuIFRoZSBib3gKICAvLyBhbHdheXMgc3RhcnRzIHdpdGggb25lIHNwYWNlLCBzbyBCYWNrc3BhY2Ugd29ya3MgZXZlbiB3aGVuIGl0IGxvb2tzIGVtcHR5LgogIGNvbnN0IHR5cGVyID0gJCgiI3R5cGVyIiksIHR5cGVXcmFwID0gdHlwZXIucGFyZW50RWxlbWVudCwgQkFTRSA9ICIgIjsKICBsZXQgdHlwZWQgPSBCQVNFLCBjb21wb3NpbmcgPSBmYWxzZTsKICBjb25zdCBzaG93SGludCA9ICgpID0+IHR5cGVXcmFwLmNsYXNzTGlzdC50b2dnbGUoImVtcHR5IiwgdHlwZXIudmFsdWUgPT09IEJBU0UgfHwgdHlwZXIudmFsdWUgPT09ICIiKTsKICBjb25zdCByZXNldFR5cGVyID0gKCkgPT4geyB0eXBlci52YWx1ZSA9IEJBU0U7IHR5cGVkID0gQkFTRTsgc2hvd0hpbnQoKTsgfTsKICByZXNldFR5cGVyKCk7CiAgdHlwZXIuYWRkRXZlbnRMaXN0ZW5lcigiY29tcG9zaXRpb25zdGFydCIsICgpID0+IHsgY29tcG9zaW5nID0gdHJ1ZTsgfSk7CiAgdHlwZXIuYWRkRXZlbnRMaXN0ZW5lcigiY29tcG9zaXRpb25lbmQiLCAoKSA9PiB7IGNvbXBvc2luZyA9IGZhbHNlOyBzeW5jVHlwZXIoKTsgfSk7CiAgdHlwZXIuYWRkRXZlbnRMaXN0ZW5lcigiaW5wdXQiLCBzeW5jVHlwZXIpOwogIGZ1bmN0aW9uIHN5bmNUeXBlcigpIHsKICAgIGNvbnN0IG5vdyA9IHR5cGVyLnZhbHVlOwogICAgbGV0IHNhbWUgPSAwOwogICAgd2hpbGUgKHNhbWUgPCB0eXBlZC5sZW5ndGggJiYgc2FtZSA8IG5vdy5sZW5ndGggJiYgdHlwZWRbc2FtZV0gPT09IG5vd1tzYW1lXSkgc2FtZSsrOwogICAgY29uc3QgcmVtb3ZlZCA9IHR5cGVkLmxlbmd0aCAtIHNhbWUsIGFkZGVkID0gbm93LnNsaWNlKHNhbWUpOwogICAgZm9yIChsZXQgaSA9IDA7IGkgPCByZW1vdmVkOyBpKyspIHNlbmQoeyB0OiAia2V5IiwgazogImJhY2tzcGFjZSIsIG1vZHM6IGkgPT09IDAgPyB0YWtlTW9kcygpIDogW10gfSk7CiAgICBpZiAoYWRkZWQpIHsKICAgICAgaWYgKG1vZHMuc2l6ZSAmJiBhZGRlZC5sZW5ndGggPT09IDEgJiYgL1thLXowLTldL2kudGVzdChhZGRlZCkpIHNlbmQoeyB0OiAia2V5IiwgazogYWRkZWQudG9Mb3dlckNhc2UoKSwgbW9kczogdGFrZU1vZHMoKSB9KTsKICAgICAgZWxzZSBzZW5kKHsgdDogInRleHQiLCBzOiBhZGRlZCB9KTsKICAgIH0KICAgIHR5cGVkID0gbm93OwogICAgc2hvd0hpbnQoKTsKICAgIGlmICghY29tcG9zaW5nICYmIChub3cgPT09ICIiIHx8IG5vdy5sZW5ndGggPiA0MCkpIHJlc2V0VHlwZXIoKTsKICB9CiAgdHlwZXIuYWRkRXZlbnRMaXN0ZW5lcigia2V5ZG93biIsIGUgPT4geyBpZiAoZS5rZXkgPT09ICJFbnRlciIpIHsgZS5wcmV2ZW50RGVmYXVsdCgpOyBzZW5kKHsgdDogImtleSIsIGs6ICJlbnRlciIgfSk7IHJlc2V0VHlwZXIoKTsgfSB9KTsKICB0eXBlci5hZGRFdmVudExpc3RlbmVyKCJmb2N1cyIsICgpID0+IHNldFRpbWVvdXQoKCkgPT4geyB0cnkgeyB0eXBlci5zZXRTZWxlY3Rpb25SYW5nZSh0eXBlci52YWx1ZS5sZW5ndGgsIHR5cGVyLnZhbHVlLmxlbmd0aCk7IH0gY2F0Y2gge30gfSwgMCkpOwogICQoIiNzZW5kQnVsayIpLmFkZEV2ZW50TGlzdGVuZXIoImNsaWNrIiwgKCkgPT4geyBjb25zdCBiID0gJCgiI2J1bGsiKTsgaWYgKGIudmFsdWUpIHsgc2VuZCh7IHQ6ICJ0ZXh0IiwgczogYi52YWx1ZSB9KTsgYi52YWx1ZSA9ICIiOyB9IH0pOwoKICAvLyA9PT09PT09PT09PT09PT09PSBtZWRpYTogbm93IHBsYXlpbmcgKyByZWFsIHZvbHVtZSA9PT09PT09PT09PT09PT09PQogIGNvbnN0IHZvbCA9ICQoIiN2b2x1bWUiKSwgdm9sTnVtID0gJCgiI3ZvbE51bSIpLCBtdXRlQnRuID0gJCgiI211dGVCdG4iKTsKICBsZXQgdm9sVG91Y2hlZCA9IDAsIG11dGVkID0gZmFsc2UsIGFydElkID0gIiI7CiAgdm9sLmFkZEV2ZW50TGlzdGVuZXIoImlucHV0IiwgKCkgPT4geyB2b2xUb3VjaGVkID0gRGF0ZS5ub3coKTsgdm9sTnVtLnRleHRDb250ZW50ID0gdm9sLnZhbHVlOyBzZW5kKHsgdDogInZvbHVtZSIsIHY6ICt2b2wudmFsdWUgfSk7IH0pOwogIG11dGVCdG4uYWRkRXZlbnRMaXN0ZW5lcigiY2xpY2siLCAoKSA9PiB7IG11dGVkID0gIW11dGVkOyBtdXRlQnRuLnRleHRDb250ZW50ID0gbXV0ZWQgPyAi8J+UhyIgOiAi8J+UiiI7IHNlbmQoeyB0OiAic2V0bXV0ZSIsIG06IG11dGVkIH0pOyB2b2xUb3VjaGVkID0gRGF0ZS5ub3coKTsgfSk7CiAgYXN5bmMgZnVuY3Rpb24gcG9sbE1lZGlhKCkgewogICAgY29uc3QgbSA9IGF3YWl0IGFwaSgiL2FwaS9tZWRpYSIpOwogICAgaWYgKERhdGUubm93KCkgLSB2b2xUb3VjaGVkID4gMTUwMCAmJiBtLnZvbHVtZSAhPSBudWxsKSB7CiAgICAgIHZvbC52YWx1ZSA9IG0udm9sdW1lOyB2b2xOdW0udGV4dENvbnRlbnQgPSBtLnZvbHVtZTsgbXV0ZWQgPSAhIW0ubXV0ZWQ7IG11dGVCdG4udGV4dENvbnRlbnQgPSBtdXRlZCA/ICLwn5SHIiA6ICLwn5SKIjsKICAgIH0KICAgIGNvbnN0IG5wID0gJCgiI25wIiksIG4gPSBtLm5vdzsKICAgIG5wLmNsYXNzTGlzdC50b2dnbGUoInNob3ciLCAhIW4pOwogICAgaWYgKG4pIHsKICAgICAgJCgiI25wVGl0bGUiKS50ZXh0Q29udGVudCA9IG4udGl0bGU7CiAgICAgICQoIiNucFN1YiIpLnRleHRDb250ZW50ID0gW24uYXJ0aXN0LCBuLmFwcF0uZmlsdGVyKEJvb2xlYW4pLmpvaW4oIiDCtyAiKSArIChuLnN0YXR1cyA9PT0gIlBhdXNlZCIgPyAiIMK3IFBhdXNlZCIgOiAiIik7CiAgICAgIGlmIChuLmFydF9pZCAhPT0gYXJ0SWQpIHsKICAgICAgICBhcnRJZCA9IG4uYXJ0X2lkOwogICAgICAgICQoIiNucEFydCIpLnN0eWxlLnZpc2liaWxpdHkgPSBhcnRJZCA/ICJ2aXNpYmxlIiA6ICJoaWRkZW4iOwogICAgICAgIGlmIChhcnRJZCkgJCgiI25wQXJ0Iikuc3JjID0gYC9hcGkvYXJ0P2s9JHtlbmNvZGVVUklDb21wb25lbnQoS0VZKX0mdj0ke2FydElkfWA7CiAgICAgIH0KICAgIH0KICB9CiAgc2hvd0hvb2tzWyJ2LW1lZGlhIl0gPSAoKSA9PiB3aGlsZVNob3dpbmcoInYtbWVkaWEiLCBwb2xsTWVkaWEsIDIwMDApOwoKICAvLyA9PT09PT09PT09PT09PT09PSBhcHBzID09PT09PT09PT09PT09PT09CiAgY29uc3QgYXBwTGlzdCA9ICQoIiNhcHBMaXN0IiksIGFwcFNlYXJjaCA9ICQoIiNhcHBTZWFyY2giKTsKICBsZXQgYXBwcyA9IFtdLCBhcHBzTG9hZGVkID0gZmFsc2U7CiAgbGV0IGZhdnM7IHRyeSB7IGZhdnMgPSBuZXcgU2V0KEpTT04ucGFyc2Uoc3RvcmUuZ2V0KCJmYXZzIiwgIltdIikpKTsgfSBjYXRjaCB7IGZhdnMgPSBuZXcgU2V0KCk7IH0KICBhc3luYyBmdW5jdGlvbiBsb2FkQXBwcyhyZWZyZXNoKSB7CiAgICBhcHBMaXN0LnJlcGxhY2VDaGlsZHJlbihlbCgicCIsICJoaW50IiwgcmVmcmVzaCA/ICJSZWZyZXNoaW5n4oCmIiA6ICJMb2FkaW5nIGFwcHPigKYiKSk7CiAgICB0cnkgeyBhcHBzID0gYXdhaXQgYXBpKCIvYXBpL2FwcHMiICsgKHJlZnJlc2ggPyAiP3JlZnJlc2g9MSIgOiAiIikpOyBhcHBzTG9hZGVkID0gdHJ1ZTsgfQogICAgY2F0Y2ggeyBhcHBMaXN0LnJlcGxhY2VDaGlsZHJlbihlbCgicCIsICJoaW50IiwgIkNvdWxkIG5vdCBsb2FkIGFwcHMuIElzIFBDIFJlbW90ZSBydW5uaW5nIG9uIHRoZSBQQz8iKSk7IHJldHVybjsgfQogICAgcmVuZGVyQXBwcygpOyBmaWxsQXBwTmFtZXMoKTsKICB9CiAgZnVuY3Rpb24gYXBwUm93KGEpIHsKICAgIGNvbnN0IHJvdyA9IGVsKCJkaXYiLCAiaXRlbSBhcHAiKSwgb3BlbiA9IGVsKCJidXR0b24iLCAibWFpbiIpLCB0eHQgPSBlbCgic3BhbiIsICJvbmUiLCBhLm5hbWUpOwogICAgb3Blbi5hcHBlbmQoYXZhdGFyKGEubmFtZSksIHR4dCk7CiAgICBvcGVuLmFkZEV2ZW50TGlzdGVuZXIoImNsaWNrIiwgKCkgPT4gewogICAgICBzZW5kKHsgdDogImFwcCIsIGlkOiBhLmlkIH0pOwogICAgICByb3cuY2xhc3NMaXN0LmFkZCgiZmxhc2giKTsgc2V0VGltZW91dCgoKSA9PiByb3cuY2xhc3NMaXN0LnJlbW92ZSgiZmxhc2giKSwgNDAwKTsKICAgICAgc2V0VGltZW91dCgoKSA9PiBzaG93T25QaG9uZShzZXR0aW5ncy5hdXRvUGhvbmUpLCAxNTAwKTsgIC8vIHNob3cgdGhlIGFwcCBvbmNlIGl0IG9wZW5zCiAgICB9KTsKICAgIGNvbnN0IHN0YXIgPSBlbCgiYnV0dG9uIiwgInN0YXIiICsgKGZhdnMuaGFzKGEubmFtZSkgPyAiIG9uIiA6ICIiKSwgIuKYhSIpOwogICAgc3Rhci5zZXRBdHRyaWJ1dGUoImFyaWEtbGFiZWwiLCAiRmF2b3JpdGUiKTsKICAgIHN0YXIuYWRkRXZlbnRMaXN0ZW5lcigiY2xpY2siLCAoKSA9PiB7IGZhdnMuaGFzKGEubmFtZSkgPyBmYXZzLmRlbGV0ZShhLm5hbWUpIDogZmF2cy5hZGQoYS5uYW1lKTsgc3RvcmUuc2V0KCJmYXZzIiwgSlNPTi5zdHJpbmdpZnkoWy4uLmZhdnNdKSk7IHJlbmRlckFwcHMoKTsgfSk7CiAgICByb3cuYXBwZW5kKG9wZW4sIHN0YXIpOwogICAgcmV0dXJuIHJvdzsKICB9CiAgZnVuY3Rpb24gcmVuZGVyQXBwcygpIHsKICAgIGNvbnN0IHEgPSBhcHBTZWFyY2gudmFsdWUudHJpbSgpLnRvTG93ZXJDYXNlKCk7CiAgICBjb25zdCBzaG93biA9IGFwcHMuZmlsdGVyKGEgPT4gYS5uYW1lLnRvTG93ZXJDYXNlKCkuaW5jbHVkZXMocSkpOwogICAgY29uc3QgZmF2ID0gc2hvd24uZmlsdGVyKGEgPT4gZmF2cy5oYXMoYS5uYW1lKSksIHJlc3QgPSBzaG93bi5maWx0ZXIoYSA9PiAhZmF2cy5oYXMoYS5uYW1lKSk7CiAgICBhcHBMaXN0LnJlcGxhY2VDaGlsZHJlbigpOwogICAgaWYgKGZhdi5sZW5ndGgpIGFwcExpc3QuYXBwZW5kKGVsKCJoMiIsICIiLCAiRmF2b3JpdGVzIiksIC4uLmZhdi5tYXAoYXBwUm93KSk7CiAgICBpZiAocmVzdC5sZW5ndGgpIHsgaWYgKGZhdi5sZW5ndGgpIGFwcExpc3QuYXBwZW5kKGVsKCJoMiIsICIiLCAiQWxsIGFwcHMiKSk7IGFwcExpc3QuYXBwZW5kKC4uLnJlc3QubWFwKGFwcFJvdykpOyB9CiAgICBpZiAoIXNob3duLmxlbmd0aCkgYXBwTGlzdC5hcHBlbmQoZWwoInAiLCAiaGludCIsICJObyBhcHBzIG1hdGNoLiBUYXAg4oa7IGlmIHlvdSBqdXN0IGluc3RhbGxlZCBzb21ldGhpbmcuIikpOwogIH0KICBhcHBTZWFyY2guYWRkRXZlbnRMaXN0ZW5lcigiaW5wdXQiLCByZW5kZXJBcHBzKTsKICAkKCIjYXBwUmVmcmVzaCIpLmFkZEV2ZW50TGlzdGVuZXIoImNsaWNrIiwgKCkgPT4gbG9hZEFwcHModHJ1ZSkpOwogIHNob3dIb29rc1sidi1hcHBzIl0gPSAoKSA9PiB7IGlmICghYXBwc0xvYWRlZCkgbG9hZEFwcHMoKTsgfTsKCiAgLy8gPT09PT09PT09PT09PT09PT0gbGl2ZSBzY3JlZW4gcGljdHVyZSA9PT09PT09PT09PT09PT09PQogIGNvbnN0IHNjcmVlbkltZyA9ICQoIiNzY3JlZW5JbWciKSwgc2NyZWVuV3JhcCA9ICQoIiNzY3JlZW5XcmFwIiksIHNjcmVlbk1zZyA9ICQoIiNzY3JlZW5Nc2ciKSwgY3Vyc29yRG90ID0gJCgiI2N1cnNvckRvdCIpOwogIGxldCBzY3JlZW5Nb2RlID0gc3RvcmUuZ2V0KCJzbW9kZSIsICJ3aW5kb3ciKSwgc2NyZWVuUmVjdCA9IG51bGwsIGN1cnNvclBvcyA9IG51bGwsIHN0cmVhbWluZyA9IGZhbHNlLCBsYXN0VXJsID0gbnVsbDsKICBmdW5jdGlvbiBzZXRTY3JlZW5Nb2RlKG0pIHsgc2NyZWVuTW9kZSA9IG07IHN0b3JlLnNldCgic21vZGUiLCBtKTsgJCQoIltkYXRhLXNtb2RlXSIpLmZvckVhY2goYiA9PiBiLmNsYXNzTGlzdC50b2dnbGUoIm9uIiwgYi5kYXRhc2V0LnNtb2RlID09PSBtKSk7IH0KICBzZXRTY3JlZW5Nb2RlKHNjcmVlbk1vZGUpOwogICQkKCJbZGF0YS1zbW9kZV0iKS5mb3JFYWNoKGIgPT4gYi5hZGRFdmVudExpc3RlbmVyKCJjbGljayIsICgpID0+IHsgc2V0U2NyZWVuTW9kZShiLmRhdGFzZXQuc21vZGUpOyByZXNldFpvb20oKTsgfSkpOwogICQoIiNzaG90QnRuIikuYWRkRXZlbnRMaXN0ZW5lcigiY2xpY2siLCBlID0+IHsKICAgIGUuY3VycmVudFRhcmdldC5ocmVmID0gYC9hcGkvc2hvdD9rPSR7ZW5jb2RlVVJJQ29tcG9uZW50KEtFWSl9Jm1vZGU9JHtzY3JlZW5Nb2RlfSZ0PSR7RGF0ZS5ub3coKX1gOwogICAgZS5jdXJyZW50VGFyZ2V0LnNldEF0dHJpYnV0ZSgiZG93bmxvYWQiLCAiIik7CiAgICB0b2FzdCgiU2F2aW5nIGEgc2NyZWVuc2hvdCB0byB0aGlzIHBob25l4oCmIik7CiAgfSk7CiAgY29uc3Qgc2NyZWVuU2hvd2luZyA9ICgpID0+IEtFWSAmJiAhZG9jdW1lbnQuaGlkZGVuICYmICEhc2NyZWVuV3JhcC5jbG9zZXN0KCIudmlldy5hY3RpdmUiKTsKICBjb25zdCBwdlNob3cgPSBlbCgiYnV0dG9uIiwgImsgcHYtc2hvdyIsICLwn5al77iPIFNob3cgUEMgc2NyZWVuIGhlcmUiKTsgcHZTaG93LnR5cGUgPSAiYnV0dG9uIjsKICBsZXQgcHZIaWRkZW4gPSBzdG9yZS5nZXQoInB2SGlkZGVuIiwgIjAiKSA9PT0gIjEiOwogIGZ1bmN0aW9uIHBsYWNlUHJldmlldygpIHsKICAgIGNvbnN0IHNsb3QgPSAkKCIudmlldy5hY3RpdmUgLnByZXZpZXctc2xvdCIpOwogICAgaWYgKCFzbG90KSByZXR1cm47CiAgICBjb25zdCBiaWcgPSBzbG90LmNsYXNzTGlzdC5jb250YWlucygiYmlnIik7CiAgICBpZiAoIWJpZyAmJiBwdkhpZGRlbikgeyBzbG90LmNsYXNzTGlzdC5hZGQoImNvbGxhcHNlZCIpOyBzbG90LnJlcGxhY2VDaGlsZHJlbihwdlNob3cpOyB9CiAgICBlbHNlIHsgc2xvdC5jbGFzc0xpc3QucmVtb3ZlKCJjb2xsYXBzZWQiKTsgaWYgKHNjcmVlbldyYXAucGFyZW50Tm9kZSAhPT0gc2xvdCkgc2xvdC5yZXBsYWNlQ2hpbGRyZW4oc2NyZWVuV3JhcCk7IH0KICAgIHNjcmVlbldyYXAuY2xhc3NMaXN0LnRvZ2dsZSgibWluaSIsICFiaWcpOwogICAgaWYgKCFiaWcpIHJlc2V0Wm9vbSgpOwogICAgc3RyZWFtTG9vcCgpOwogIH0KICAkKCIjcHZIaWRlIikuYWRkRXZlbnRMaXN0ZW5lcigiY2xpY2siLCAoKSA9PiB7IHB2SGlkZGVuID0gdHJ1ZTsgc3RvcmUuc2V0KCJwdkhpZGRlbiIsICIxIik7IHBsYWNlUHJldmlldygpOyB9KTsKICBwdlNob3cuYWRkRXZlbnRMaXN0ZW5lcigiY2xpY2siLCAoKSA9PiB7IHB2SGlkZGVuID0gZmFsc2U7IHN0b3JlLnNldCgicHZIaWRkZW4iLCAiMCIpOyBwbGFjZVByZXZpZXcoKTsgfSk7CiAgZnVuY3Rpb24gcGxhY2VDdXJzb3IoKSB7CiAgICBpZiAoIXNjcmVlblJlY3QgfHwgIWN1cnNvclBvcykgeyBjdXJzb3JEb3Quc3R5bGUuZGlzcGxheSA9ICJub25lIjsgcmV0dXJuOyB9CiAgICBjb25zdCBmeCA9IChjdXJzb3JQb3NbMF0gLSBzY3JlZW5SZWN0WzBdKSAvIHNjcmVlblJlY3RbMl0sIGZ5ID0gKGN1cnNvclBvc1sxXSAtIHNjcmVlblJlY3RbMV0pIC8gc2NyZWVuUmVjdFszXTsKICAgIGlmICghKGZ4ID49IDAgJiYgZnggPD0gMSAmJiBmeSA+PSAwICYmIGZ5IDw9IDEpKSB7IGN1cnNvckRvdC5zdHlsZS5kaXNwbGF5ID0gIm5vbmUiOyByZXR1cm47IH0KICAgIGNvbnN0IGliID0gc2NyZWVuSW1nLmdldEJvdW5kaW5nQ2xpZW50UmVjdCgpLCB3YiA9IHNjcmVlbldyYXAuZ2V0Qm91bmRpbmdDbGllbnRSZWN0KCk7CiAgICBjdXJzb3JEb3Quc3R5bGUubGVmdCA9IChpYi5sZWZ0IC0gd2IubGVmdCArIGZ4ICogaWIud2lkdGgpICsgInB4IjsKICAgIGN1cnNvckRvdC5zdHlsZS50b3AgPSAoaWIudG9wIC0gd2IudG9wICsgZnkgKiBpYi5oZWlnaHQpICsgInB4IjsKICAgIGN1cnNvckRvdC5zdHlsZS5kaXNwbGF5ID0gImJsb2NrIjsKICB9CiAgYXN5bmMgZnVuY3Rpb24gc3RyZWFtTG9vcCgpIHsKICAgIGlmIChzdHJlYW1pbmcpIHJldHVybjsKICAgIHN0cmVhbWluZyA9IHRydWU7CiAgICB3aGlsZSAoc2NyZWVuU2hvd2luZygpKSB7CiAgICAgIC8vIFdoaWxlIGEgZmluZ2VyIGlzIG9uIHRoZSB0cmFja3BhZCwgZG9uJ3QgZG93bmxvYWQgcGljdHVyZXM6IHRoZXkgd291bGQgY29tcGV0ZSB3aXRoCiAgICAgIC8vIHRoZSBtb3VzZSBmb3IgdGhlIFdpLUZpIGFuZCB0aGUgUEMuIFRoZSBwb2ludGVyIG9uIHRoZSBwaWN0dXJlIHN0aWxsIG1vdmVzIGxpdmUuCiAgICAgIGlmIChjdXJyZW50ID09PSAidi1wYWQiICYmIChwYWREb3duIHx8IHBlcmZvcm1hbmNlLm5vdygpIC0gcGFkVXBBdCA8IDQwMCkpIHsgYXdhaXQgc2xlZXAoNTApOyBjb250aW51ZTsgfQogICAgICBjb25zdCBzdGFydGVkID0gcGVyZm9ybWFuY2Uubm93KCksIG1pbmkgPSBzY3JlZW5XcmFwLmNsYXNzTGlzdC5jb250YWlucygibWluaSIpOwogICAgICBjb25zdCB3ID0gTWF0aC5taW4obWluaSA/IDcyMCA6IDE2MDAsIE1hdGgucm91bmQoc2NyZWVuV3JhcC5jbGllbnRXaWR0aCAqIE1hdGgubWluKGRldmljZVBpeGVsUmF0aW8gfHwgMiwgMi41KSkpOwogICAgICB0cnkgewogICAgICAgIGNvbnN0IHIgPSBhd2FpdCBmZXRjaChgL2FwaS9zY3JlZW4/bW9kZT0ke3NjcmVlbk1vZGV9Jnc9JHt3fWAsIHsgbWV0aG9kOiAiUE9TVCIsIGhlYWRlcnM6IHsgIlgtS2V5IjogS0VZIH0gfSk7CiAgICAgICAgaWYgKCFyLm9rKSB0aHJvdyBuZXcgRXJyb3Ioci5zdGF0dXMgPT09IDQwMyA/ICJ3cm9uZyBrZXkiIDogImVycm9yICIgKyByLnN0YXR1cyk7CiAgICAgICAgY29uc3QgcmVjdCA9IChyLmhlYWRlcnMuZ2V0KCJYLVJlY3QiKSB8fCAiIikuc3BsaXQoIiwiKS5tYXAoTnVtYmVyKTsKICAgICAgICBjb25zdCBjdXIgPSAoci5oZWFkZXJzLmdldCgiWC1DdXJzb3IiKSB8fCAiIikuc3BsaXQoIiwiKS5tYXAoTnVtYmVyKTsKICAgICAgICBjb25zdCB1cmwgPSBVUkwuY3JlYXRlT2JqZWN0VVJMKGF3YWl0IHIuYmxvYigpKTsKICAgICAgICBhd2FpdCBuZXcgUHJvbWlzZShyZXMgPT4geyBzY3JlZW5JbWcub25sb2FkID0gc2NyZWVuSW1nLm9uZXJyb3IgPSByZXM7IHNjcmVlbkltZy5zcmMgPSB1cmw7IH0pOwogICAgICAgIGlmIChsYXN0VXJsKSBVUkwucmV2b2tlT2JqZWN0VVJMKGxhc3RVcmwpOwogICAgICAgIGxhc3RVcmwgPSB1cmw7IHNjcmVlblJlY3QgPSByZWN0Lmxlbmd0aCA9PT0gNCA/IHJlY3QgOiBudWxsOwogICAgICAgIGlmIChwZXJmb3JtYW5jZS5ub3coKSAtIGxhc3RMb2NhbE1vdmUgPiAyNTApIGN1cnNvclBvcyA9IGN1ci5sZW5ndGggPT09IDIgJiYgIWN1ci5zb21lKGlzTmFOKSA/IGN1ciA6IG51bGw7CiAgICAgICAgc2NyZWVuSW1nLnN0eWxlLmRpc3BsYXkgPSAiYmxvY2siOyBzY3JlZW5Nc2cuc3R5bGUuZGlzcGxheSA9ICJub25lIjsKICAgICAgICBwbGFjZUN1cnNvcigpOwogICAgICB9IGNhdGNoIChlKSB7CiAgICAgICAgc2NyZWVuTXNnLnRleHRDb250ZW50ID0gIkNhbid0IHNob3cgdGhlIHNjcmVlbiAoIiArIGUubWVzc2FnZSArICIpIjsgc2NyZWVuTXNnLnN0eWxlLmRpc3BsYXkgPSAiYmxvY2siOwogICAgICAgIGF3YWl0IHNsZWVwKDE1MDApOwogICAgICB9CiAgICAgIGNvbnN0IGdhcCA9IChtaW5pID8gMTI1IDogODApIC0gKHBlcmZvcm1hbmNlLm5vdygpIC0gc3RhcnRlZCk7ICAvLyB+OCBwaWN0dXJlcy9zIHNtYWxsLCB+MTIgYmlnCiAgICAgIGlmIChnYXAgPiAwKSBhd2FpdCBzbGVlcChnYXApOwogICAgfQogICAgc3RyZWFtaW5nID0gZmFsc2U7CiAgfQogIHdpbmRvdy5hZGRFdmVudExpc3RlbmVyKCJyZXNpemUiLCBwbGFjZUN1cnNvcik7CiAgLy8gdG91Y2ggb24gdGhlIHBpY3R1cmU6IHRhcCA9IGNsaWNrIHRoZXJlLCBob2xkID0gcmlnaHQtY2xpY2ssIDIgZmluZ2VycyA9IHNjcm9sbAogIGZ1bmN0aW9uIHBjUG9pbnQoY2xpZW50WCwgY2xpZW50WSkgewogICAgaWYgKCFzY3JlZW5SZWN0KSByZXR1cm4gbnVsbDsKICAgIGNvbnN0IGIgPSBzY3JlZW5JbWcuZ2V0Qm91bmRpbmdDbGllbnRSZWN0KCk7CiAgICBjb25zdCBmeCA9IChjbGllbnRYIC0gYi5sZWZ0KSAvIGIud2lkdGgsIGZ5ID0gKGNsaWVudFkgLSBiLnRvcCkgLyBiLmhlaWdodDsKICAgIGlmIChmeCA8IDAgfHwgZnggPiAxIHx8IGZ5IDwgMCB8fCBmeSA+IDEpIHJldHVybiBudWxsOwogICAgcmV0dXJuIHsgeDogTWF0aC5yb3VuZChzY3JlZW5SZWN0WzBdICsgZnggKiBzY3JlZW5SZWN0WzJdKSwgeTogTWF0aC5yb3VuZChzY3JlZW5SZWN0WzFdICsgZnkgKiBzY3JlZW5SZWN0WzNdKSB9OwogIH0KICAvLyAtLS0tIHpvb206IHBpbmNoIHRvIHpvb20gdGhlIHBpY3R1cmUsIGRyYWcgd2l0aCBvbmUgZmluZ2VyIHRvIGxvb2sgYXJvdW5kIC0tLS0KICBsZXQgem9vbSA9IDEsIHBhblggPSAwLCBwYW5ZID0gMDsKICBjb25zdCB6b29tQnRuID0gJCgiI3pvb21SZXNldCIpOwogIGZ1bmN0aW9uIGFwcGx5Wm9vbSgpIHsKICAgIGNvbnN0IHcgPSBzY3JlZW5JbWcub2Zmc2V0V2lkdGgsIGggPSBzY3JlZW5JbWcub2Zmc2V0SGVpZ2h0OwogICAgem9vbSA9IE1hdGgubWluKDUsIE1hdGgubWF4KDEsIHpvb20pKTsKICAgIHBhblggPSBNYXRoLm1pbigwLCBNYXRoLm1heCh3IC0gdyAqIHpvb20sIHBhblgpKTsKICAgIHBhblkgPSBNYXRoLm1pbigwLCBNYXRoLm1heChoIC0gaCAqIHpvb20sIHBhblkpKTsKICAgIHNjcmVlbkltZy5zdHlsZS50cmFuc2Zvcm0gPSB6b29tID4gMS4wMDEgPyBgdHJhbnNsYXRlKCR7cGFuWH1weCwgJHtwYW5ZfXB4KSBzY2FsZSgke3pvb219KWAgOiAiIjsKICAgIHpvb21CdG4uY2xhc3NMaXN0LnRvZ2dsZSgic2hvdyIsIHpvb20gPiAxLjAxKTsKICAgIHBsYWNlQ3Vyc29yKCk7CiAgfQogIGZ1bmN0aW9uIHJlc2V0Wm9vbSgpIHsgem9vbSA9IDE7IHBhblggPSBwYW5ZID0gMDsgYXBwbHlab29tKCk7IH0KICB6b29tQnRuLmFkZEV2ZW50TGlzdGVuZXIoImNsaWNrIiwgcmVzZXRab29tKTsKICAvLyB3aGVyZSB0aGUgcGljdHVyZSB3b3VsZCBzaXQgd2l0aCBubyB6b29tIChpdHMgbGF5b3V0IGJveCksIGluIHNjcmVlbiBjb29yZGluYXRlcwogIGNvbnN0IGltZ09yaWdpbiA9ICgpID0+IHsgY29uc3Qgd2IgPSBzY3JlZW5XcmFwLmdldEJvdW5kaW5nQ2xpZW50UmVjdCgpOyByZXR1cm4geyB4OiB3Yi5sZWZ0ICsgc2NyZWVuSW1nLm9mZnNldExlZnQsIHk6IHdiLnRvcCArIHNjcmVlbkltZy5vZmZzZXRUb3AgfTsgfTsKICBjb25zdCBzcHJlYWQgPSB0ID0+IE1hdGguaHlwb3QodFswXS5jbGllbnRYIC0gdFsxXS5jbGllbnRYLCB0WzBdLmNsaWVudFkgLSB0WzFdLmNsaWVudFkpOwoKICAvLyAtLS0tIHRvdWNoIG9uIHRoZSBwaWN0dXJlIC0tLS0KICAvLyAxIGZpbmdlcjogdGFwID0gY2xpY2sgdGhlcmUsIGhvbGQgPSByaWdodC1jbGljaywgZHJhZyA9IGxvb2sgYXJvdW5kICh3aGVuIHpvb21lZCkKICAvLyAyIGZpbmdlcnM6IHBpbmNoID0gem9vbSwgbW92ZSB0b2dldGhlciA9IHNjcm9sbCB0aGUgUEMKICBsZXQgZ2VzdCA9IG51bGwsIHNIb2xkID0gbnVsbDsKICBzY3JlZW5JbWcuYWRkRXZlbnRMaXN0ZW5lcigidG91Y2hzdGFydCIsIGUgPT4gewogICAgZS5wcmV2ZW50RGVmYXVsdCgpOwogICAgY29uc3QgdCA9IGUudG91Y2hlcywgYyA9IGNlbnRlcih0KTsKICAgIGlmICghZ2VzdCkgewogICAgICBnZXN0ID0geyB4MDogdFswXS5jbGllbnRYLCB5MDogdFswXS5jbGllbnRZLCB0aW1lOiBwZXJmb3JtYW5jZS5ub3coKSwgbW92ZWQ6IDAsIG1heDogMCwgZG9uZTogZmFsc2UsIG1vZGU6IG51bGwsIHN4OiAwLCBzeTogMCB9OwogICAgICBjbGVhclRpbWVvdXQoc0hvbGQpOwogICAgICBzSG9sZCA9IHNldFRpbWVvdXQoKCkgPT4gewogICAgICAgIGlmICghZ2VzdCB8fCBnZXN0Lm1heCAhPT0gMSB8fCBnZXN0Lm1vdmVkID49IDEyKSByZXR1cm47CiAgICAgICAgY29uc3QgcCA9IHBjUG9pbnQoZ2VzdC54MCwgZ2VzdC55MCk7CiAgICAgICAgaWYgKHApIHsgc2VuZCh7IHQ6ICJ0YXAiLCBiOiAicmlnaHQiLCAuLi5wIH0pOyBnZXN0LmRvbmUgPSB0cnVlOyBidXp6KDIwKTsgfQogICAgICB9LCA1NTApOwogICAgfQogICAgZ2VzdC5tYXggPSBNYXRoLm1heChnZXN0Lm1heCwgdC5sZW5ndGgpOwogICAgZ2VzdC5sYXN0ID0gYzsKICAgIGlmICh0Lmxlbmd0aCA9PT0gMikgewogICAgICBjb25zdCBvID0gaW1nT3JpZ2luKCk7CiAgICAgIGdlc3QuZDAgPSBzcHJlYWQodCk7IGdlc3QuejAgPSB6b29tOyBnZXN0LmMwID0gYzsKICAgICAgZ2VzdC5hbmNob3IgPSB7IHg6IChjLnggLSBvLnggLSBwYW5YKSAvIHpvb20sIHk6IChjLnkgLSBvLnkgLSBwYW5ZKSAvIHpvb20gfTsgIC8vIHBpY3R1cmUgcG9pbnQgdW5kZXIgdGhlIGZpbmdlcnMKICAgIH0KICB9LCB7IHBhc3NpdmU6IGZhbHNlIH0pOwogIHNjcmVlbkltZy5hZGRFdmVudExpc3RlbmVyKCJ0b3VjaG1vdmUiLCBlID0+IHsKICAgIGUucHJldmVudERlZmF1bHQoKTsKICAgIGlmICghZ2VzdCkgcmV0dXJuOwogICAgY29uc3QgdCA9IGUudG91Y2hlcywgYyA9IGNlbnRlcih0KTsKICAgIGlmIChjLm4gIT09IGdlc3QubGFzdC5uKSB7IGdlc3QubGFzdCA9IGM7IHJldHVybjsgfQogICAgY29uc3QgZHggPSBjLnggLSBnZXN0Lmxhc3QueCwgZHkgPSBjLnkgLSBnZXN0Lmxhc3QueTsKICAgIGdlc3QubW92ZWQgKz0gTWF0aC5hYnMoZHgpICsgTWF0aC5hYnMoZHkpOwogICAgaWYgKGMubiA9PT0gMSkgewogICAgICBpZiAoem9vbSA+IDEgJiYgZ2VzdC5tb3ZlZCA+PSAxMikgeyBwYW5YICs9IGR4OyBwYW5ZICs9IGR5OyBhcHBseVpvb20oKTsgfQogICAgfSBlbHNlIGlmIChnZXN0LmQwKSB7CiAgICAgIGNvbnN0IHJhdGlvID0gc3ByZWFkKHQpIC8gZ2VzdC5kMDsKICAgICAgaWYgKCFnZXN0Lm1vZGUgJiYgTWF0aC5hYnMocmF0aW8gLSAxKSA+IDAuMDgpIGdlc3QubW9kZSA9ICJwaW5jaCI7CiAgICAgIGVsc2UgaWYgKCFnZXN0Lm1vZGUgJiYgTWF0aC5oeXBvdChjLnggLSBnZXN0LmMwLngsIGMueSAtIGdlc3QuYzAueSkgPiAxNikgZ2VzdC5tb2RlID0gInNjcm9sbCI7CiAgICAgIGlmIChnZXN0Lm1vZGUgPT09ICJwaW5jaCIpIHsKICAgICAgICB6b29tID0gTWF0aC5taW4oNSwgTWF0aC5tYXgoMSwgZ2VzdC56MCAqIHJhdGlvKSk7CiAgICAgICAgY29uc3QgbyA9IGltZ09yaWdpbigpOwogICAgICAgIHBhblggPSBjLnggLSBvLnggLSBnZXN0LmFuY2hvci54ICogem9vbTsgcGFuWSA9IGMueSAtIG8ueSAtIGdlc3QuYW5jaG9yLnkgKiB6b29tOwogICAgICAgIGFwcGx5Wm9vbSgpOwogICAgICB9IGVsc2UgaWYgKGdlc3QubW9kZSA9PT0gInNjcm9sbCIpIHsKICAgICAgICBjb25zdCBbYXgsIGF5XSA9IHNjcm9sbFN0ZXAoZHgsIGR5KTsKICAgICAgICBnZXN0LnN4ICs9IGF4OyBnZXN0LnN5ICs9IGF5OwogICAgICAgIGNvbnN0IGl4ID0gTWF0aC50cnVuYyhnZXN0LnN4KSwgaXkgPSBNYXRoLnRydW5jKGdlc3Quc3kpOyBnZXN0LnN4IC09IGl4OyBnZXN0LnN5IC09IGl5OwogICAgICAgIGlmIChpeCB8fCBpeSkgc2VuZCh7IHQ6ICJzY3JvbGwiLCBkeDogaXgsIGR5OiBpeSB9KTsKICAgICAgfQogICAgfQogICAgZ2VzdC5sYXN0ID0gYzsKICB9LCB7IHBhc3NpdmU6IGZhbHNlIH0pOwogIHNjcmVlbkltZy5hZGRFdmVudExpc3RlbmVyKCJ0b3VjaGVuZCIsIGUgPT4gewogICAgZS5wcmV2ZW50RGVmYXVsdCgpOwogICAgaWYgKCFnZXN0KSByZXR1cm47CiAgICBpZiAoZS50b3VjaGVzLmxlbmd0aCkgeyBnZXN0Lmxhc3QgPSBjZW50ZXIoZS50b3VjaGVzKTsgaWYgKGUudG91Y2hlcy5sZW5ndGggPCAyKSBnZXN0LmQwID0gbnVsbDsgcmV0dXJuOyB9CiAgICBjbGVhclRpbWVvdXQoc0hvbGQpOwogICAgaWYgKCFnZXN0LmRvbmUgJiYgZ2VzdC5tYXggPT09IDEgJiYgZ2VzdC5tb3ZlZCA8IDEyICYmIHBlcmZvcm1hbmNlLm5vdygpIC0gZ2VzdC50aW1lIDwgNTUwKSB7CiAgICAgIGNvbnN0IHAgPSBwY1BvaW50KGdlc3QueDAsIGdlc3QueTApOwogICAgICBpZiAocCkgc2VuZCh7IHQ6ICJ0YXAiLCBiOiAibGVmdCIsIC4uLnAgfSk7CiAgICB9CiAgICBnZXN0ID0gbnVsbDsKICB9LCB7IHBhc3NpdmU6IGZhbHNlIH0pOwogIHNjcmVlbkltZy5hZGRFdmVudExpc3RlbmVyKCJ0b3VjaGNhbmNlbCIsICgpID0+IHsgY2xlYXJUaW1lb3V0KHNIb2xkKTsgZ2VzdCA9IG51bGw7IH0pOwoKICAvLyAtLS0tIHBob25lIHNpemU6IG1ha2UgdGhlIFBDIHdpbmRvdyBwaG9uZS1zaGFwZWQgc28gaXQgZmlsbHMgdGhpcyBzY3JlZW4gLS0tLQogIGNvbnN0IHBob25lQnRuID0gJCgiI3Bob25lQnRuIik7CiAgbGV0IHBob25lU2l6ZWQgPSBmYWxzZTsKICBmdW5jdGlvbiBwaG9uZUFzcGVjdCgpIHsKICAgIC8vIHRoZSBzaGFwZSBvZiB0aGUgcGljdHVyZSBhcmVhIG9uIHRoZSBTY3JlZW4gdGFiIChoZWlnaHQgLyB3aWR0aCkKICAgIGNvbnN0IGJpZyA9ICQoIiN2LXNjcmVlbiAucHJldmlldy1zbG90IiksIHIgPSBiaWcuZ2V0Qm91bmRpbmdDbGllbnRSZWN0KCk7CiAgICBpZiAoY3VycmVudCA9PT0gInYtc2NyZWVuIiAmJiByLndpZHRoID4gNTAgJiYgci5oZWlnaHQgPiA1MCkgcmV0dXJuIHIuaGVpZ2h0IC8gci53aWR0aDsKICAgIHJldHVybiBNYXRoLm1heCgwLjQsIChpbm5lckhlaWdodCAtIDI2MCkgLyAoaW5uZXJXaWR0aCAtIDMyKSk7CiAgfQogIGZ1bmN0aW9uIHNldFBob25lU2l6ZWQob24pIHsKICAgIHBob25lU2l6ZWQgPSBvbjsKICAgIHBob25lQnRuLnRleHRDb250ZW50ID0gb24gPyAi4oapIiA6ICLwn5OxIjsKICAgIHBob25lQnRuLnNldEF0dHJpYnV0ZSgiYXJpYS1sYWJlbCIsIG9uID8gIk5vcm1hbCBzaXplOiBwdXQgdGhlIHdpbmRvdyBiYWNrIiA6ICJQaG9uZSBzaXplOiBmaXQgdGhpcyBhcHAgdG8gbXkgcGhvbmUiKTsKICAgIHBob25lQnRuLmNsYXNzTGlzdC50b2dnbGUoIm9uIiwgb24pOwogIH0KICBmdW5jdGlvbiBzaG93T25QaG9uZShtYWtlUGhvbmVTaXplKSB7CiAgICBzZXRTY3JlZW5Nb2RlKCJ3aW5kb3ciKTsgcmVzZXRab29tKCk7IHNob3dWaWV3KCJ2LXNjcmVlbiIpOwogICAgaWYgKG1ha2VQaG9uZVNpemUpIHsgc2VuZCh7IHQ6ICJ3aW5fcGhvbmUiLCBhc3BlY3Q6IHBob25lQXNwZWN0KCkgfSk7IHNldFBob25lU2l6ZWQodHJ1ZSk7IH0KICB9CiAgcGhvbmVCdG4uYWRkRXZlbnRMaXN0ZW5lcigiY2xpY2siLCAoKSA9PiB7CiAgICBpZiAocGhvbmVTaXplZCkgeyBzZW5kKHsgdDogIndpbl9ub3JtYWwiIH0pOyBzZXRQaG9uZVNpemVkKGZhbHNlKTsgdG9hc3QoIldpbmRvdyBwdXQgYmFjayB0byBub3JtYWwgc2l6ZSIpOyB9CiAgICBlbHNlIHsgc2V0U2NyZWVuTW9kZSgid2luZG93Iik7IHJlc2V0Wm9vbSgpOyBzZW5kKHsgdDogIndpbl9waG9uZSIsIGFzcGVjdDogcGhvbmVBc3BlY3QoKSB9KTsgc2V0UGhvbmVTaXplZCh0cnVlKTsgdG9hc3QoIkZpdHRpbmcgdGhlIGFwcCB0byB5b3VyIHBob25lIMK3IHRhcCDihqkgdG8gdW5kbyIpOyB9CiAgfSk7CgogIC8vIC0tLS0gZXh0cmEga2V5cyAtLS0tCiAgJCgiI21vcmVLZXlzQnRuIikuYWRkRXZlbnRMaXN0ZW5lcigiY2xpY2siLCAoKSA9PiB7CiAgICBjb25zdCBtID0gJCgiI21vcmVLZXlzIiksIG9uID0gIW0uY2xhc3NMaXN0LmNvbnRhaW5zKCJzaG93Iik7CiAgICBtLmNsYXNzTGlzdC50b2dnbGUoInNob3ciLCBvbik7CiAgICAkKCIjbW9yZUtleXNCdG4iKS50ZXh0Q29udGVudCA9IG9uID8gIkZld2VyIGtleXMg4pa0IiA6ICJNb3JlIGtleXMg4pa+IjsKICB9KTsKCiAgLy8gLS0tLSBzZXR0aW5ncyBwYWdlIC0tLS0KICBmdW5jdGlvbiByZW5kZXJTZXR0aW5ncygpIHsKICAgICQkKCJbZGF0YS1zZXRdIikuZm9yRWFjaChpID0+IHsKICAgICAgY29uc3QgayA9IGkuZGF0YXNldC5zZXQ7CiAgICAgIGlmIChrID09PSAicHJldmlldyIpIGkuY2hlY2tlZCA9ICFwdkhpZGRlbjsKICAgICAgZWxzZSBpZiAoaS50eXBlID09PSAiY2hlY2tib3giKSBpLmNoZWNrZWQgPSAhIXNldHRpbmdzW2tdOwogICAgICBlbHNlIGkudmFsdWUgPSBzZXR0aW5nc1trXTsKICAgIH0pOwogICAgJCgiI2F1dG9TdGFydCIpLmNoZWNrZWQgPSAhIXBjSW5mby5hdXRvc3RhcnQ7CiAgICAkKCIja2VlcEF3YWtlIikuY2hlY2tlZCA9ICEhcGNJbmZvLmF3YWtlOwogICAgcmVuZGVyQXdheSgpOwogICAgcmVuZGVyV2FrZSgpOwogICAgJCgiI2Fib3V0TGluZSIpLnRleHRDb250ZW50ID0gYFBDIFJlbW90ZSAke3BjSW5mby52ZXJzaW9uIHx8ICIifWAgKyAocGNJbmZvLm5hbWUgPyBgIMK3IGNvbm5lY3RlZCB0byAke3BjSW5mby5uYW1lfWAgOiAiIik7CiAgfQogICQkKCJbZGF0YS1zZXRdIikuZm9yRWFjaChpID0+IGkuYWRkRXZlbnRMaXN0ZW5lcihpLnR5cGUgPT09ICJjaGVja2JveCIgPyAiY2hhbmdlIiA6ICJpbnB1dCIsICgpID0+IHsKICAgIGNvbnN0IGsgPSBpLmRhdGFzZXQuc2V0OwogICAgaWYgKGsgPT09ICJwcmV2aWV3IikgeyBwdkhpZGRlbiA9ICFpLmNoZWNrZWQ7IHN0b3JlLnNldCgicHZIaWRkZW4iLCBwdkhpZGRlbiA/ICIxIiA6ICIwIik7IHJldHVybjsgfQogICAgc2V0dGluZ3Nba10gPSBpLnR5cGUgPT09ICJjaGVja2JveCIgPyBpLmNoZWNrZWQgOiAraS52YWx1ZTsKICAgIHNhdmVTZXR0aW5ncygpOwogIH0pKTsKICBzaG93SG9va3NbInYtc2V0dGluZ3MiXSA9ICgpID0+IHsKICAgIHJlbmRlclNldHRpbmdzKCk7CiAgICBhcGkoIi9hcGkvaW5mbyIpLnRoZW4oaSA9PiB7IHBjSW5mbyA9IGk7ICQoIiNhdXRvU3RhcnQiKS5jaGVja2VkID0gISFpLmF1dG9zdGFydDsgcmVuZGVyU2V0dGluZ3MoKTsgfSkuY2F0Y2goKCkgPT4ge30pOwogICAgc2hvd0hvb2tzWyJ2LXNldHRpbmdzLXdha2UiXSgpOwogIH07CiAgLy8gLS0tLSBhd2F5IGZyb20gaG9tZTogdGhlIFRhaWxzY2FsZSBsaW5rIC0tLS0KICBmdW5jdGlvbiByZW5kZXJBd2F5KCkgewogICAgY29uc3QgYm94ID0gJCgiI2F3YXlCb3giKSwgdXJsID0gcGNJbmZvLmF3YXk7CiAgICBib3gucmVwbGFjZUNoaWxkcmVuKCk7CiAgICBjb25zdCB1c2luZ0l0ID0gL14xMDBcLig2WzQtOV18WzctOV1cZHwxWzAxXVxkfDEyWzAtN10pXC4vLnRlc3QobG9jYXRpb24uaG9zdG5hbWUpOwogICAgaWYgKHVzaW5nSXQpIHsKICAgICAgYm94LmFwcGVuZChlbCgiYiIsICIiLCAi4pyTIFlvdSdyZSB1c2luZyB0aGUgYXdheS1mcm9tLWhvbWUgbGluayIpLAogICAgICAgIGVsKCJwIiwgImhpbnQiLCAiVGhpcyB3b3JrcyBvbiBtb2JpbGUgZGF0YSBhbmQgYW55IFdpLUZpLCBhcyBsb25nIGFzIFRhaWxzY2FsZSBpcyBvbiBvbiB5b3VyIHBob25lLiBUaXA6IHRoZSBsaXZlIHNjcmVlbiB1c2VzIGEgbG90IG9mIGRhdGE7IHlvdSBjYW4gdHVybiBpdCBvZmYgYmVsb3cuIikpOwogICAgfSBlbHNlIGlmICh1cmwpIHsKICAgICAgY29uc3QgbGluayA9IGVsKCJhIiwgIiIsIHVybCk7IGxpbmsuaHJlZiA9IHVybDsgbGluay5zdHlsZS5jc3NUZXh0ID0gImNvbG9yOnZhcigtLWJ0bi1vbik7d29yZC1icmVhazpicmVhay1hbGw7Zm9udC1zaXplOjE0cHgiOwogICAgICBjb25zdCBjb3B5ID0gZWwoImJ1dHRvbiIsICJrIHNtYWxsIiwgIkNvcHkgbGluayIpOwogICAgICBjb3B5LmFkZEV2ZW50TGlzdGVuZXIoImNsaWNrIiwgYXN5bmMgKCkgPT4gewogICAgICAgIHRyeSB7IGF3YWl0IG5hdmlnYXRvci5jbGlwYm9hcmQud3JpdGVUZXh0KHVybCk7IHRvYXN0KCJMaW5rIGNvcGllZCIpOyB9IGNhdGNoIHsgdG9hc3QoIlByZXNzIGFuZCBob2xkIHRoZSBsaW5rIHRvIGNvcHkgaXQiKTsgfQogICAgICB9KTsKICAgICAgYm94LmFwcGVuZChlbCgicCIsICJoaW50IiwgIlRhaWxzY2FsZSBpcyBvbi4gT3BlbiB0aGlzIGxpbmsgb24geW91ciBwaG9uZSwgdGhlbiBhZGQgaXQgdG8geW91ciBIb21lIFNjcmVlbiBhcyBhIHNlY29uZCBpY29uLiBJdCB3b3JrcyBvbiBtb2JpbGUgZGF0YSBhbmQgYW55IFdpLUZpIHdoaWxlIFRhaWxzY2FsZSBpcyBvbiBvbiB0aGUgcGhvbmUuIiksIGxpbmssIGNvcHkpOwogICAgfSBlbHNlIHsKICAgICAgYm94LmFwcGVuZChlbCgicCIsICJoaW50IiwgIlVzZSBQQyBSZW1vdGUgb24gbW9iaWxlIGRhdGEgd2l0aCB0aGUgZnJlZSBUYWlsc2NhbGUgYXBwIChwcml2YXRlIGFuZCBlbmNyeXB0ZWQpOiIpLAogICAgICAgIGVsKCJwIiwgImhpbnQiLCAiMS4gSW5zdGFsbCBUYWlsc2NhbGUgb24gdGhpcyBQQyAodGFpbHNjYWxlLmNvbS9kb3dubG9hZCkgYW5kIHNpZ24gaW4uXG4yLiBJbnN0YWxsIFRhaWxzY2FsZSBvbiB5b3VyIHBob25lIChBcHAgU3RvcmUgLyBQbGF5IFN0b3JlKSwgc2lnbiBpbiB3aXRoIHRoZSBzYW1lIGFjY291bnQsIGFuZCB0dXJuIGl0IG9uLlxuMy4gUmVzdGFydCBQQyBSZW1vdGUgb24gdGhlIFBDLiBZb3VyIGF3YXkgbGluayB0aGVuIGFwcGVhcnMgaGVyZSBhbmQgaW4gdGhlIFBDIHdpbmRvdy4iKSk7CiAgICAgIGJveC5sYXN0Q2hpbGQuc3R5bGUud2hpdGVTcGFjZSA9ICJwcmUtbGluZSI7CiAgICB9CiAgfQogIC8vIC0tLS0gV2FrZSBQQyBzZXR1cDogcmVhZGluZXNzIGNoZWNrICsgdGhlIGhlbHBlcidzIHBhZ2UgbGluayAtLS0tCiAgbGV0IHdha2VJbmZvID0gbnVsbDsKICBmdW5jdGlvbiByZW5kZXJXYWtlKCkgewogICAgY29uc3QgYm94ID0gJCgiI3dha2VCb3giKSwgdyA9IHdha2VMaW5rKCk7CiAgICBib3gucmVwbGFjZUNoaWxkcmVuKCk7CiAgICBjb25zdCBsaW5rUm93ID0gKHVybCwgbGFiZWwpID0+IHsKICAgICAgY29uc3QgYSA9IGVsKCJhIiwgImsgc21hbGwiLCBsYWJlbCk7IGEuaHJlZiA9IHVybDsgYS5zdHlsZS5jc3NUZXh0ID0gInRleHQtZGVjb3JhdGlvbjpub25lO3RleHQtYWxpZ246Y2VudGVyIjsKICAgICAgY29uc3QgY29weSA9IGVsKCJidXR0b24iLCAiayBzbWFsbCIsICJDb3B5IGxpbmsiKTsKICAgICAgY29weS5hZGRFdmVudExpc3RlbmVyKCJjbGljayIsIGFzeW5jICgpID0+IHsKICAgICAgICB0cnkgeyBhd2FpdCBuYXZpZ2F0b3IuY2xpcGJvYXJkLndyaXRlVGV4dCh1cmwpOyB0b2FzdCgiTGluayBjb3BpZWQiKTsgfSBjYXRjaCB7IHRvYXN0KCJQcmVzcyBhbmQgaG9sZCB0aGUgYnV0dG9uIHRvIGNvcHkgdGhlIGxpbmsiKTsgfQogICAgICB9KTsKICAgICAgcmV0dXJuIFthLCBjb3B5XTsKICAgIH07CiAgICBpZiAodykgewogICAgICBib3guYXBwZW5kKGVsKCJiIiwgIiIsICLinJMgV2FrZSBQQyBpcyBzZXQgdXAiICsgKHBjSW5mby53YWtlICYmIHBjSW5mby53YWtlLmhvc3QgPyBgIChoZWxwZXI6ICR7cGNJbmZvLndha2UuaG9zdH0pYCA6ICIiKSksCiAgICAgICAgZWwoInAiLCAiaGludCIsICJPcGVuIHRoZSBXYWtlIFBDIHBhZ2UgYW5kIGFkZCBpdCB0byB5b3VyIEhvbWUgU2NyZWVuIGFzIGl0cyBvd24gaWNvbi4gV2hlbiB0aGUgUEMgaXMgb2ZmLCBvcGVuIHRoYXQgaWNvbiBhbmQgdGFwIFdha2UgUEMuIFBDIFJlbW90ZSBvcGVucyBieSBpdHNlbGYgb25jZSB0aGUgUEMgaXMgb24uIiksCiAgICAgICAgLi4ubGlua1Jvdyh3LCAi4pqhIE9wZW4gV2FrZSBQQyBwYWdlIikpOwogICAgfSBlbHNlIGlmIChvblZwbiAmJiBwY0luZm8ud2FrZSAmJiBwY0luZm8ud2FrZS51cmwpIHsKICAgICAgYm94LmFwcGVuZChlbCgicCIsICJoaW50IiwgIldha2UgUEMgaXMgc2V0IHVwIGZvciBob21lIFdpLUZpLiBUbyB1c2UgaXQgYXdheSBmcm9tIGhvbWUgdG9vLCBpbnN0YWxsIFRhaWxzY2FsZSBvbiB0aGUgaGVscGVyIGRldmljZSBhbmQgcmVzdGFydCB0aGUgaGVscGVyLiIpKTsKICAgIH0gZWxzZSB7CiAgICAgIGJveC5hcHBlbmQoZWwoInAiLCAiaGludCIsICJQQyBSZW1vdGUgY2FuJ3QgdHVybiBvbiBhIFBDIHRoYXQncyBvZmYsIGJlY2F1c2Ugbm90aGluZyBpcyBydW5uaW5nIG9uIGl0IHlldC4gQSBzbWFsbCBoZWxwZXIgb24gc29tZXRoaW5nIGF0IGhvbWUgdGhhdCdzIGFsd2F5cyBvbiAoYSBSYXNwYmVycnkgUGksIGFuIG9sZCBsYXB0b3AsIGFub3RoZXIgUEMpIGNhbiBkbyBpdCBmb3IgeW91LCB3aXRoIFdha2Utb24tTEFOLiIpKTsKICAgIH0KICAgIC8vIHJlYWRpbmVzcyBjaGVjayBmcm9tIHRoZSBQQyBpdHNlbGYKICAgIGNvbnN0IGNoZWNrcyA9IGVsKCJkaXYiKTsgY2hlY2tzLnN0eWxlLmNzc1RleHQgPSAiZGlzcGxheTpmbGV4O2ZsZXgtZGlyZWN0aW9uOmNvbHVtbjtnYXA6NnB4O2ZvbnQtc2l6ZToxNHB4IjsKICAgIGJveC5hcHBlbmQoY2hlY2tzKTsKICAgIGNvbnN0IGxpbmUgPSAob2ssIHRleHQpID0+IHsgY29uc3QgcCA9IGVsKCJkaXYiLCAiIiwgKG9rID09PSB0cnVlID8gIuKchSAiIDogb2sgPT09IGZhbHNlID8gIuKaoO+4jyAiIDogIuKAoiAiKSArIHRleHQpOyBjaGVja3MuYXBwZW5kKHApOyB9OwogICAgaWYgKCF3YWtlSW5mbykgeyBsaW5lKG51bGwsICJDaGVja2luZyB0aGlzIFBD4oCmIik7IHJldHVybjsgfQogICAgY29uc3Qgd2lyZWQgPSB3YWtlSW5mby5hZGFwdGVycy5maWx0ZXIoYSA9PiBhLndpcmVkKSwgbmV0ID0gd2lyZWQuZmluZChhID0+IGEuY29ubmVjdGVkKSB8fCB3aXJlZFswXTsKICAgIGlmICh3YWtlSW5mby53aXJlZENvbm5lY3RlZCkgbGluZSh0cnVlLCBgRXRoZXJuZXQgY2FibGUgY29ubmVjdGVkICgke25ldC5uYW1lfSlgKTsKICAgIGVsc2UgbGluZShmYWxzZSwgIk5vdCBvbiBhbiBFdGhlcm5ldCBjYWJsZS4gV2FraW5nIGZyb20gb2ZmIGFsbW9zdCBhbHdheXMgbmVlZHMgb25lIChXaS1GaSBvbmx5IHdvcmtzIGZyb20gc2xlZXAgb24gc29tZSBQQ3MpLiIpOwogICAgaWYgKG5ldCkgewogICAgICBpZiAobmV0LmFybWVkID09PSB0cnVlKSBsaW5lKHRydWUsICJOZXR3b3JrIGNhcmQgaXMgYWxsb3dlZCB0byB3YWtlIHRoZSBQQyIpOwogICAgICBlbHNlIGlmIChuZXQuYXJtZWQgPT09IGZhbHNlKSBsaW5lKGZhbHNlLCBgRGV2aWNlIE1hbmFnZXIg4oaSIE5ldHdvcmsgYWRhcHRlcnMg4oaSICR7bmV0LmRlc2N9IOKGkiBQb3dlciBNYW5hZ2VtZW50OiB0aWNrICJBbGxvdyB0aGlzIGRldmljZSB0byB3YWtlIHRoZSBjb21wdXRlciIgYW5kICJPbmx5IGFsbG93IGEgbWFnaWMgcGFja2V0Ii4gT24gdGhlIEFkdmFuY2VkIHRhYiwgc2V0ICJXYWtlIG9uIE1hZ2ljIFBhY2tldCIgdG8gRW5hYmxlZC5gKTsKICAgIH0KICAgIGlmICh3YWtlSW5mby5mYXN0U3RhcnR1cCA9PT0gdHJ1ZSkgbGluZShmYWxzZSwgIkZhc3QgU3RhcnR1cCBpcyBvbi4gVHVybiBpdCBvZmY6IENvbnRyb2wgUGFuZWwg4oaSIFBvd2VyIE9wdGlvbnMg4oaSIENob29zZSB3aGF0IHRoZSBwb3dlciBidXR0b25zIGRvIOKGkiBDaGFuZ2Ugc2V0dGluZ3MgdGhhdCBhcmUgY3VycmVudGx5IHVuYXZhaWxhYmxlIOKGkiB1bnRpY2sgXCJUdXJuIG9uIGZhc3Qgc3RhcnR1cFwiLiIpOwogICAgZWxzZSBpZiAod2FrZUluZm8uZmFzdFN0YXJ0dXAgPT09IGZhbHNlKSBsaW5lKHRydWUsICJGYXN0IFN0YXJ0dXAgaXMgb2ZmIik7CiAgICBsaW5lKG51bGwsICJBbHNvIHR1cm4gb24gV2FrZS1vbi1MQU4gaW4gdGhlIEJJT1MgKG9mdGVuIGNhbGxlZCBcIlBvd2VyIE9uIEJ5IFBDSS1FXCIgb3IgXCJXYWtlIG9uIExBTlwiKS4gVGhlIFBDIGNhbid0IGNoZWNrIHRoaXMgb25lLiIpOwogICAgaWYgKCF3KSB7CiAgICAgIGNvbnN0IHN0ZXBzID0gZWwoInAiLCAiaGludCIsICJTZXQgdXAgdGhlIGhlbHBlcjpcbjEuIE9uIHRoZSBhbHdheXMtb24gZGV2aWNlLCBpbnN0YWxsIFB5dGhvbiAzIGFuZCBkb3dubG9hZCB3YWtlX2hlbHBlci5weSAoaXQncyBpbiB0aGUgUEMgUmVtb3RlIHppcCkuXG4yLiBSdW4gaXQ6IHB5dGhvbjMgd2FrZV9oZWxwZXIucHlcbjMuIFdoZW4gaXQgYXNrcywgcGFzdGUgdGhpcyBQQydzIGxpbmsgKGJlbG93KS5cbjQuIENvbWUgYmFjayBoZXJlLiBBIFwi4pqhIE9wZW4gV2FrZSBQQyBwYWdlXCIgYnV0dG9uIGFwcGVhcnMuIik7CiAgICAgIHN0ZXBzLnN0eWxlLndoaXRlU3BhY2UgPSAicHJlLWxpbmUiOwogICAgICBib3guYXBwZW5kKHN0ZXBzLCAuLi5saW5rUm93KHBjSW5mby5ob21lIHx8IEhFUkVfVVJMLCAiVGhpcyBQQydzIGxpbmsiKS5zbGljZSgxKSk7CiAgICAgIGJveC5sYXN0Q2hpbGQudGV4dENvbnRlbnQgPSAiQ29weSB0aGlzIFBDJ3MgbGluayI7CiAgICB9CiAgfQogIHNob3dIb29rc1sidi1zZXR0aW5ncy13YWtlIl0gPSAoKSA9PiBhcGkoIi9hcGkvd2FrZWluZm8iKS50aGVuKGkgPT4geyB3YWtlSW5mbyA9IGk7IHJlbmRlcldha2UoKTsgfSkuY2F0Y2goKCkgPT4ge30pOwogICQoIiNhdXRvU3RhcnQiKS5hZGRFdmVudExpc3RlbmVyKCJjaGFuZ2UiLCBlID0+IHsKICAgIGNvbnN0IG9uID0gZS50YXJnZXQuY2hlY2tlZDsKICAgIHNlbmQoeyB0OiAiYXV0b3N0YXJ0Iiwgb24gfSk7IHBjSW5mby5hdXRvc3RhcnQgPSBvbjsKICAgIHRvYXN0KG9uID8gIlBDIFJlbW90ZSB3aWxsIHN0YXJ0IGJ5IGl0c2VsZiB3aGVuIHRoZSBQQyB0dXJucyBvbiIgOiAiUEMgUmVtb3RlIHdvbid0IHN0YXJ0IGJ5IGl0c2VsZiBhbnkgbW9yZSIpOwogIH0pOwogICQoIiNrZWVwQXdha2UiKS5hZGRFdmVudExpc3RlbmVyKCJjaGFuZ2UiLCBlID0+IHsKICAgIGNvbnN0IG9uID0gZS50YXJnZXQuY2hlY2tlZDsKICAgIHNlbmQoeyB0OiAiYXdha2UiLCBvbiB9KTsgcGNJbmZvLmF3YWtlID0gb247CiAgICB0b2FzdChvbiA/ICJUaGUgUEMgd2lsbCBzdGF5IGF3YWtlIHdoaWxlIFBDIFJlbW90ZSBydW5zIiA6ICJUaGUgUEMgY2FuIGdvIHRvIHNsZWVwIG9uIGl0cyBvd24gYWdhaW4iKTsKICB9KTsKICAkKCIjcXVpdEJ0biIpLmFkZEV2ZW50TGlzdGVuZXIoImNsaWNrIiwgKCkgPT4gewogICAgaWYgKCFjb25maXJtKCJTdG9wIFBDIFJlbW90ZSBvbiB0aGUgUEM/IFRvIHVzZSB0aGUgcmVtb3RlIGFnYWluLCBzdGFydCBzZXJ2ZXIucHkgb24gdGhlIFBDIChvciByZXN0YXJ0IHRoZSBQQyBpZiBpdCBzdGFydHMgYnkgaXRzZWxmKS4iKSkgcmV0dXJuOwogICAgc2VuZCh7IHQ6ICJxdWl0IiB9KTsgc2V0VGltZW91dCgoKSA9PiBzZXRTdGF0dXMoZmFsc2UsICJTdG9wcGVkIiksIDYwMCk7CiAgfSk7CgogIC8vID09PT09PT09PT09PT09PT09IHBvd2VyID09PT09PT09PT09PT09PT09CiAgJCQoIltkYXRhLXN5c10iKS5mb3JFYWNoKGIgPT4gYi5hZGRFdmVudExpc3RlbmVyKCJjbGljayIsICgpID0+IHsKICAgIGlmIChiLmRhdGFzZXQuY29uZmlybSAmJiAhY29uZmlybShiLmRhdGFzZXQuY29uZmlybSkpIHJldHVybjsKICAgIHNlbmQoeyB0OiAic3lzdGVtIiwgYTogYi5kYXRhc2V0LnN5cyB9KTsKICAgIGlmIChiLmRhdGFzZXQuc3lzID09PSAiY2FuY2VsIikgdG9hc3QoIkNhbmNlbGxlZCIpOwogICAgaWYgKGIuZGF0YXNldC5zeXMgPT09ICJzY3JlZW5fb2ZmIikgdG9hc3QoIlBDIHNjcmVlbiBvZmYuIFRoZSBQQyBzdGF5cyBvbjsgdXNlIHRoZSB0cmFja3BhZCB0byB3YWtlIHRoZSBzY3JlZW4iKTsKICB9KSk7CiAgJCQoIltkYXRhLW1lZGlhXSIpLmZvckVhY2goYiA9PiBiLmFkZEV2ZW50TGlzdGVuZXIoImNsaWNrIiwgKCkgPT4gc2VuZCh7IHQ6ICJtZWRpYSIsIGs6IGIuZGF0YXNldC5tZWRpYSB9KSkpOwoKICAvLyA9PT09PT09PT09PT09PT09PSBmaWxlcyA9PT09PT09PT09PT09PT09PQogIGNvbnN0IGZpbGVMaXN0ID0gJCgiI2ZpbGVMaXN0IiksIHVwbG9hZHMgPSAkKCIjdXBsb2FkcyIpOwogIGFzeW5jIGZ1bmN0aW9uIGxvYWRGaWxlcygpIHsKICAgIGNvbnN0IHIgPSBhd2FpdCBhcGkoIi9hcGkvZmlsZXMiKTsKICAgICQoIiNmaWxlc0ZvbGRlciIpLnRleHRDb250ZW50ID0gYEZpbGVzIHlvdSBzZW5kIGdvIGludG8gJHtyLmZvbGRlcn0uIFRvIGdldCBhIGZpbGUgZnJvbSB0aGUgUEMgb250byB5b3VyIHBob25lLCBwdXQgaXQgaW4gdGhhdCBmb2xkZXIsIHRoZW4gdGFwIGl0IGhlcmUuYDsKICAgIGZpbGVMaXN0LnJlcGxhY2VDaGlsZHJlbigpOwogICAgaWYgKCFyLmZpbGVzLmxlbmd0aCkgZmlsZUxpc3QuYXBwZW5kKGVsKCJwIiwgImhpbnQiLCAiTm8gZmlsZXMgeWV0LiIpKTsKICAgIGZvciAoY29uc3QgZiBvZiByLmZpbGVzKSB7CiAgICAgIGNvbnN0IHJvdyA9IGVsKCJkaXYiLCAiaXRlbSIpLCBhID0gZWwoImEiLCAibWFpbiIpOwogICAgICBhLmhyZWYgPSBgL2FwaS9maWxlP2s9JHtlbmNvZGVVUklDb21wb25lbnQoS0VZKX0mbmFtZT0ke2VuY29kZVVSSUNvbXBvbmVudChmLm5hbWUpfWA7CiAgICAgIGEuc2V0QXR0cmlidXRlKCJkb3dubG9hZCIsIGYubmFtZSk7CiAgICAgIGNvbnN0IHR4dCA9IGVsKCJzcGFuIiwgInR4dCIpOyB0eHQuYXBwZW5kKGVsKCJiIiwgIiIsIGYubmFtZSksIGVsKCJzbWFsbCIsICIiLCBmbXRCeXRlcyhmLnNpemUpICsgIiDCtyAiICsgbmV3IERhdGUoZi50aW1lICogMTAwMCkudG9Mb2NhbGVTdHJpbmcoKSkpOwogICAgICBhLmFwcGVuZChhdmF0YXIoZi5uYW1lLnNwbGl0KCIuIikucG9wKCkgfHwgZi5uYW1lKSwgdHh0KTsKICAgICAgcm93LmFwcGVuZChhLCBlbCgic3BhbiIsICJpY29uLWJ0biIsICLirIciKSk7CiAgICAgIGZpbGVMaXN0LmFwcGVuZChyb3cpOwogICAgfQogIH0KICBmdW5jdGlvbiB1cGxvYWRGaWxlKGZpbGUpIHsKICAgIGNvbnN0IHJvdyA9IGVsKCJkaXYiLCAiaXRlbSIpLCB0eHQgPSBlbCgic3BhbiIsICJ0eHQiKSwgcHJvZyA9IGVsKCJkaXYiLCAicHJvZyIpLCBiYXIgPSBlbCgiaSIpOwogICAgcHJvZy5hcHBlbmQoYmFyKTsgdHh0LnN0eWxlLmZsZXggPSAiMSI7CiAgICBjb25zdCBzdGF0dXMgPSBlbCgic21hbGwiLCAiIiwgIlNlbmRpbmfigKYiKTsKICAgIHR4dC5hcHBlbmQoZWwoImIiLCAiIiwgZmlsZS5uYW1lKSwgc3RhdHVzLCBwcm9nKTsKICAgIHJvdy5hcHBlbmQoYXZhdGFyKGZpbGUubmFtZSksIHR4dCk7CiAgICB1cGxvYWRzLnByZXBlbmQocm93KTsKICAgIHJldHVybiBuZXcgUHJvbWlzZShkb25lID0+IHsKICAgICAgY29uc3QgeCA9IG5ldyBYTUxIdHRwUmVxdWVzdCgpOwogICAgICB4Lm9wZW4oIlBPU1QiLCAiL2FwaS91cGxvYWQ/bmFtZT0iICsgZW5jb2RlVVJJQ29tcG9uZW50KGZpbGUubmFtZSkpOwogICAgICB4LnNldFJlcXVlc3RIZWFkZXIoIlgtS2V5IiwgS0VZKTsKICAgICAgeC51cGxvYWQub25wcm9ncmVzcyA9IGUgPT4geyBpZiAoZS5sZW5ndGhDb21wdXRhYmxlKSBiYXIuc3R5bGUud2lkdGggPSAoMTAwICogZS5sb2FkZWQgLyBlLnRvdGFsKSArICIlIjsgfTsKICAgICAgeC5vbmxvYWQgPSAoKSA9PiB7CiAgICAgICAgaWYgKHguc3RhdHVzID09PSAyMDApIHsgYmFyLnN0eWxlLndpZHRoID0gIjEwMCUiOyBzdGF0dXMudGV4dENvbnRlbnQgPSAiU2VudCDinJMgIiArIGZtdEJ5dGVzKGZpbGUuc2l6ZSk7IH0KICAgICAgICBlbHNlIHN0YXR1cy50ZXh0Q29udGVudCA9ICJGYWlsZWQ6ICIgKyAoeC5yZXNwb25zZVRleHQgfHwgeC5zdGF0dXMpOwogICAgICAgIGRvbmUoKTsKICAgICAgfTsKICAgICAgeC5vbmVycm9yID0gKCkgPT4geyBzdGF0dXMudGV4dENvbnRlbnQgPSAiRmFpbGVkOiBQQyBub3QgcmVhY2hhYmxlIjsgZG9uZSgpOyB9OwogICAgICB4LnNlbmQoZmlsZSk7CiAgICB9KTsKICB9CiAgJCgiI2ZpbGVQaWNrIikuYWRkRXZlbnRMaXN0ZW5lcigiY2hhbmdlIiwgYXN5bmMgZSA9PiB7CiAgICBjb25zdCBmaWxlcyA9IFsuLi5lLnRhcmdldC5maWxlc107IGUudGFyZ2V0LnZhbHVlID0gIiI7CiAgICBmb3IgKGNvbnN0IGYgb2YgZmlsZXMpIGF3YWl0IHVwbG9hZEZpbGUoZik7CiAgICBsb2FkRmlsZXMoKS5jYXRjaCgoKSA9PiB7fSk7CiAgICBpZiAoZmlsZXMubGVuZ3RoKSB0b2FzdChmaWxlcy5sZW5ndGggPT09IDEgPyAiRmlsZSBzZW50IHRvIHRoZSBQQyIgOiBmaWxlcy5sZW5ndGggKyAiIGZpbGVzIHNlbnQgdG8gdGhlIFBDIik7CiAgfSk7CiAgJCgiI2ZpbGVzUmVmcmVzaCIpLmFkZEV2ZW50TGlzdGVuZXIoImNsaWNrIiwgKCkgPT4gbG9hZEZpbGVzKCkuY2F0Y2goKCkgPT4gdG9hc3QoIkNvdWxkIG5vdCBsb2FkIGZpbGVzIikpKTsKICAkKCIjb3BlbkZvbGRlciIpLmFkZEV2ZW50TGlzdGVuZXIoImNsaWNrIiwgKCkgPT4geyBzZW5kKHsgdDogIm9wZW5fZm9sZGVyIiB9KTsgdG9hc3QoIk9wZW5lZCBvbiB0aGUgUEMiKTsgfSk7CiAgc2hvd0hvb2tzWyJ2LWZpbGVzIl0gPSAoKSA9PiBsb2FkRmlsZXMoKS5jYXRjaCgoKSA9PiB7fSk7CgogIC8vID09PT09PT09PT09PT09PT09IGNsaXBib2FyZCAmIGxpbmtzID09PT09PT09PT09PT09PT09CiAgJCgiI2NsaXBDb3B5IikuYWRkRXZlbnRMaXN0ZW5lcigiY2xpY2siLCAoKSA9PiB7IGNvbnN0IHMgPSAkKCIjY2xpcE91dCIpLnZhbHVlOyBpZiAoIXMpIHJldHVybjsgc2VuZCh7IHQ6ICJjbGlwX3NldCIsIHMgfSk7IHRvYXN0KCJDb3BpZWQgdG8gdGhlIFBDIGNsaXBib2FyZCIpOyB9KTsKICAkKCIjY2xpcFBhc3RlIikuYWRkRXZlbnRMaXN0ZW5lcigiY2xpY2siLCAoKSA9PiB7IGNvbnN0IHMgPSAkKCIjY2xpcE91dCIpLnZhbHVlOyBpZiAoIXMpIHJldHVybjsgc2VuZCh7IHQ6ICJjbGlwX3NldCIsIHMsIHBhc3RlOiB0cnVlIH0pOyB0b2FzdCgiUGFzdGVkIG9uIHRoZSBQQyIpOyB9KTsKICAkKCIjY2xpcEdldCIpLmFkZEV2ZW50TGlzdGVuZXIoImNsaWNrIiwgYXN5bmMgKCkgPT4gewogICAgdHJ5IHsgY29uc3QgciA9IGF3YWl0IGFwaSgiL2FwaS9jbGlwYm9hcmQiKTsgJCgiI2NsaXBJbiIpLnZhbHVlID0gci50ZXh0OyAkKCIjY2xpcFRvUGhvbmUiKS5kaXNhYmxlZCA9ICFyLnRleHQ7IGlmICghci50ZXh0KSB0b2FzdCgiVGhlIFBDIGNsaXBib2FyZCBoYXMgbm8gdGV4dCIpOyB9CiAgICBjYXRjaCB7IHRvYXN0KCJDb3VsZCBub3QgcmVhY2ggdGhlIFBDIik7IH0KICB9KTsKICAkKCIjY2xpcFRvUGhvbmUiKS5hZGRFdmVudExpc3RlbmVyKCJjbGljayIsIGFzeW5jICgpID0+IHsKICAgIGNvbnN0IGJveCA9ICQoIiNjbGlwSW4iKSwgcyA9IGJveC52YWx1ZTsKICAgIHRyeSB7IGF3YWl0IG5hdmlnYXRvci5jbGlwYm9hcmQud3JpdGVUZXh0KHMpOyB0b2FzdCgiQ29waWVkIHRvIHRoaXMgcGhvbmUiKTsgcmV0dXJuOyB9IGNhdGNoIHt9CiAgICBib3gucmVtb3ZlQXR0cmlidXRlKCJyZWFkb25seSIpOyBib3guZm9jdXMoKTsgYm94LnNlbGVjdCgpOyBib3guc2V0U2VsZWN0aW9uUmFuZ2UoMCwgcy5sZW5ndGgpOwogICAgY29uc3Qgb2sgPSBkb2N1bWVudC5leGVjQ29tbWFuZCAmJiBkb2N1bWVudC5leGVjQ29tbWFuZCgiY29weSIpOwogICAgYm94LnNldEF0dHJpYnV0ZSgicmVhZG9ubHkiLCAiIik7IGJveC5ibHVyKCk7CiAgICB0b2FzdChvayA/ICJDb3BpZWQgdG8gdGhpcyBwaG9uZSIgOiAiU2VsZWN0IHRoZSB0ZXh0IGFuZCBjb3B5IGl0Iik7CiAgfSk7CiAgJCgiI2xpbmtPcGVuIikuYWRkRXZlbnRMaXN0ZW5lcigiY2xpY2siLCAoKSA9PiB7CiAgICBsZXQgdSA9ICQoIiNsaW5rVXJsIikudmFsdWUudHJpbSgpOwogICAgaWYgKCF1KSByZXR1cm47CiAgICBpZiAoIS9eaHR0cHM/OlwvXC8vaS50ZXN0KHUpKSB1ID0gImh0dHBzOi8vIiArIHU7CiAgICBzZW5kKHsgdDogIm9wZW5fdXJsIiwgdSB9KTsgdG9hc3QoIk9wZW5pbmcgb24gdGhlIFBDIik7CiAgICBzZXRUaW1lb3V0KCgpID0+IHNob3dPblBob25lKHNldHRpbmdzLmF1dG9QaG9uZSksIDE4MDApOwogIH0pOwoKICAvLyA9PT09PT09PT09PT09PT09PSBvcGVuIHdpbmRvd3MgPT09PT09PT09PT09PT09PT0KICBjb25zdCB3aW5MaXN0ID0gJCgiI3dpbkxpc3QiKTsKICBhc3luYyBmdW5jdGlvbiBsb2FkV2luZG93cygpIHsKICAgIGNvbnN0IHdpbnMgPSBhd2FpdCBhcGkoIi9hcGkvd2luZG93cyIpOwogICAgd2luTGlzdC5yZXBsYWNlQ2hpbGRyZW4oKTsKICAgIGlmICghd2lucy5sZW5ndGgpIHdpbkxpc3QuYXBwZW5kKGVsKCJwIiwgImhpbnQiLCAiTm8gb3BlbiB3aW5kb3dzLiIpKTsKICAgIGZvciAoY29uc3QgdyBvZiB3aW5zKSB7CiAgICAgIGNvbnN0IHJvdyA9IGVsKCJkaXYiLCAiaXRlbSIpLCBtYWluID0gZWwoImJ1dHRvbiIsICJtYWluIiksIHR4dCA9IGVsKCJzcGFuIiwgInR4dCIpOwogICAgICB0eHQuYXBwZW5kKGVsKCJiIiwgIiIsIHcuYXBwIHx8IHcudGl0bGUpLCBlbCgic21hbGwiLCAiIiwgKHcubWluID8gIk1pbmltaXplZCDCtyAiIDogIiIpICsgdy50aXRsZSkpOwogICAgICBtYWluLmFwcGVuZChhdmF0YXIody5hcHAgfHwgdy50aXRsZSksIHR4dCk7CiAgICAgIG1haW4uYWRkRXZlbnRMaXN0ZW5lcigiY2xpY2siLCAoKSA9PiB7IHNlbmQoeyB0OiAid2luIiwgYTogImZvY3VzIiwgaWQ6IHcuaWQgfSk7IHNldFRpbWVvdXQoKCkgPT4gc2hvd09uUGhvbmUoc2V0dGluZ3MuYXV0b1Bob25lKSwgNTAwKTsgfSk7CiAgICAgIGNvbnN0IGNsb3NlID0gZWwoImJ1dHRvbiIsICJpY29uLWJ0biIsICLinJUiKTsgY2xvc2Uuc2V0QXR0cmlidXRlKCJhcmlhLWxhYmVsIiwgIkNsb3NlICIgKyB3LmFwcCk7CiAgICAgIGNsb3NlLmFkZEV2ZW50TGlzdGVuZXIoImNsaWNrIiwgKCkgPT4geyBzZW5kKHsgdDogIndpbiIsIGE6ICJjbG9zZSIsIGlkOiB3LmlkIH0pOyByb3cucmVtb3ZlKCk7IHNldFRpbWVvdXQoKCkgPT4gbG9hZFdpbmRvd3MoKS5jYXRjaCgoKSA9PiB7fSksIDEyMDApOyB9KTsKICAgICAgcm93LmFwcGVuZChtYWluLCBjbG9zZSk7CiAgICAgIHdpbkxpc3QuYXBwZW5kKHJvdyk7CiAgICB9CiAgfQogICQoIiN3aW5SZWZyZXNoIikuYWRkRXZlbnRMaXN0ZW5lcigiY2xpY2siLCAoKSA9PiBsb2FkV2luZG93cygpLmNhdGNoKCgpID0+IHt9KSk7CiAgc2hvd0hvb2tzWyJ2LXdpbmRvd3MiXSA9ICgpID0+IHsgd2luTGlzdC5yZXBsYWNlQ2hpbGRyZW4oZWwoInAiLCAiaGludCIsICJMb2FkaW5n4oCmIikpOyBsb2FkV2luZG93cygpLmNhdGNoKCgpID0+IHdpbkxpc3QucmVwbGFjZUNoaWxkcmVuKGVsKCJwIiwgImhpbnQiLCAiQ291bGQgbm90IGxvYWQgd2luZG93cy4iKSkpOyB9OwoKICAvLyA9PT09PT09PT09PT09PT09PSBteSBidXR0b25zID09PT09PT09PT09PT09PT09CiAgbGV0IGJ1dHRvbnMgPSBbXSwgZWRpdGluZyA9IGZhbHNlOwogIGNvbnN0IEhJTlRTID0gewogICAga2V5czogWyJlLmcuIGN0cmwrc2hpZnQrbSIsICJLZXlzIGpvaW5lZCB3aXRoICssIGxpa2UgY3RybCtzaGlmdCttLCBhbHQrZjQsIHdpbitkIG9yIGYxMy4gRm9yIERpc2NvcmQsIHNldCB0aGUgc2FtZSBzaG9ydGN1dCBhcyBhIEtleWJpbmQgaW4gRGlzY29yZCdzIHNldHRpbmdzIHNvIGl0IHdvcmtzIGZyb20gYW55d2hlcmUuIl0sCiAgICB1cmw6IFsiaHR0cHM6Ly/igKYiLCAiT3BlbnMgaW4gdGhlIFBDJ3Mgd2ViIGJyb3dzZXIuIl0sCiAgICBhcHA6IFsiU3RhcnQgdHlwaW5nIGFuIGFwcCBuYW1lIiwgIk9wZW5zIHRoYXQgYXBwLCB1c2luZyB0aGUgc2FtZSBsaXN0IGFzIHRoZSBBcHBzIHRhYi4iXSwKICAgIHRleHQ6IFsiVGV4dCB0byB0eXBlIiwgIlR5cGVzIHRoaXMgdGV4dCB3aGVyZXZlciB0aGUgY3Vyc29yIGlzIG9uIHRoZSBQQy4iXSwKICB9OwogIGZ1bmN0aW9uIHVwZGF0ZUhpbnQoKSB7IGNvbnN0IGggPSBISU5UU1skKCIjbmJLaW5kIikudmFsdWVdOyAkKCIjbmJWYWx1ZSIpLnBsYWNlaG9sZGVyID0gaFswXTsgJCgiI25iSGludCIpLnRleHRDb250ZW50ID0gaFsxXTsgfQogICQoIiNuYktpbmQiKS5hZGRFdmVudExpc3RlbmVyKCJjaGFuZ2UiLCB1cGRhdGVIaW50KTsgdXBkYXRlSGludCgpOwogIGFzeW5jIGZ1bmN0aW9uIGZpbGxBcHBOYW1lcygpIHsgY29uc3QgZGwgPSAkKCIjYXBwTmFtZXMiKTsgZGwucmVwbGFjZUNoaWxkcmVuKC4uLmFwcHMubWFwKGEgPT4geyBjb25zdCBvID0gZWwoIm9wdGlvbiIpOyBvLnZhbHVlID0gYS5uYW1lOyByZXR1cm4gbzsgfSkpOyB9CiAgYXN5bmMgZnVuY3Rpb24gbG9hZEJ1dHRvbnMoKSB7IGJ1dHRvbnMgPSBhd2FpdCBhcGkoIi9hcGkvYnV0dG9ucyIpOyByZW5kZXJCdXR0b25zKCk7IH0KICBmdW5jdGlvbiByZW5kZXJCdXR0b25zKCkgewogICAgY29uc3QgZ3JpZCA9ICQoIiNidG5HcmlkIiksIGxpc3QgPSAkKCIjYnRuRWRpdExpc3QiKTsKICAgIGdyaWQucmVwbGFjZUNoaWxkcmVuKCk7IGxpc3QucmVwbGFjZUNoaWxkcmVuKCk7CiAgICBncmlkLnN0eWxlLmRpc3BsYXkgPSBlZGl0aW5nID8gIm5vbmUiIDogImdyaWQiOwogICAgJCgiI2J0bkVkaXRvciIpLnN0eWxlLmRpc3BsYXkgPSBlZGl0aW5nID8gImZsZXgiIDogIm5vbmUiOwogICAgJCgiI2J0bkVkaXQiKS50ZXh0Q29udGVudCA9IGVkaXRpbmcgPyAiRG9uZSIgOiAiRWRpdCI7CiAgICBpZiAoIWJ1dHRvbnMubGVuZ3RoKSBncmlkLmFwcGVuZChlbCgicCIsICJoaW50IiwgIk5vIGJ1dHRvbnMgeWV0LiBUYXAgRWRpdCB0byBhZGQgc29tZS4iKSk7CiAgICBidXR0b25zLmZvckVhY2goKGIsIGkpID0+IHsKICAgICAgY29uc3QgayA9IGVsKCJidXR0b24iLCAiayIsIGIubGFiZWwpOwogICAgICBrLmFkZEV2ZW50TGlzdGVuZXIoImNsaWNrIiwgKCkgPT4geyBzZW5kKHsgdDogImJ1dHRvbl9ydW4iLCBpIH0pOyB9KTsKICAgICAgZ3JpZC5hcHBlbmQoayk7CiAgICAgIGNvbnN0IHJvdyA9IGVsKCJkaXYiLCAiaXRlbSIpLCB0eHQgPSBlbCgic3BhbiIsICJ0eHQiKTsKICAgICAgdHh0LnN0eWxlLmZsZXggPSAiMSI7CiAgICAgIHR4dC5hcHBlbmQoZWwoImIiLCAiIiwgYi5sYWJlbCksIGVsKCJzbWFsbCIsICIiLCB7IGtleXM6ICJTaG9ydGN1dDogIiwgdXJsOiAiV2Vic2l0ZTogIiwgYXBwOiAiQXBwOiAiLCB0ZXh0OiAiVHlwZXM6ICIgfVtiLmtpbmRdICsgYi52YWx1ZSkpOwogICAgICBjb25zdCB1cCA9IGVsKCJidXR0b24iLCAiaWNvbi1idG4iLCAi4oaRIiksIGRlbCA9IGVsKCJidXR0b24iLCAiaWNvbi1idG4iLCAi4pyVIik7CiAgICAgIHVwLmRpc2FibGVkID0gaSA9PT0gMDsKICAgICAgdXAuYWRkRXZlbnRMaXN0ZW5lcigiY2xpY2siLCAoKSA9PiB7IFtidXR0b25zW2kgLSAxXSwgYnV0dG9uc1tpXV0gPSBbYnV0dG9uc1tpXSwgYnV0dG9uc1tpIC0gMV1dOyBzYXZlQnV0dG9ucygpOyB9KTsKICAgICAgZGVsLmFkZEV2ZW50TGlzdGVuZXIoImNsaWNrIiwgKCkgPT4geyBidXR0b25zLnNwbGljZShpLCAxKTsgc2F2ZUJ1dHRvbnMoKTsgfSk7CiAgICAgIHJvdy5hcHBlbmQodHh0LCB1cCwgZGVsKTsKICAgICAgbGlzdC5hcHBlbmQocm93KTsKICAgIH0pOwogIH0KICBmdW5jdGlvbiBzYXZlQnV0dG9ucygpIHsgc2VuZCh7IHQ6ICJidXR0b25zX3NhdmUiLCBpdGVtczogYnV0dG9ucyB9KTsgcmVuZGVyQnV0dG9ucygpOyB9CiAgJCgiI2J0bkVkaXQiKS5hZGRFdmVudExpc3RlbmVyKCJjbGljayIsICgpID0+IHsgZWRpdGluZyA9ICFlZGl0aW5nOyByZW5kZXJCdXR0b25zKCk7IGlmIChlZGl0aW5nICYmICFhcHBzTG9hZGVkKSBsb2FkQXBwcygpOyB9KTsKICAkKCIjbmJBZGQiKS5hZGRFdmVudExpc3RlbmVyKCJjbGljayIsICgpID0+IHsKICAgIGNvbnN0IGxhYmVsID0gJCgiI25iTGFiZWwiKS52YWx1ZS50cmltKCksIGtpbmQgPSAkKCIjbmJLaW5kIikudmFsdWUsIHZhbHVlID0gJCgiI25iVmFsdWUiKS52YWx1ZS50cmltKCk7CiAgICBpZiAoIWxhYmVsIHx8ICF2YWx1ZSkgeyB0b2FzdCgiR2l2ZSB0aGUgYnV0dG9uIGEgbmFtZSBhbmQgYSB2YWx1ZSIpOyByZXR1cm47IH0KICAgIGJ1dHRvbnMucHVzaCh7IGxhYmVsLCBraW5kLCB2YWx1ZSB9KTsKICAgICQoIiNuYkxhYmVsIikudmFsdWUgPSAkKCIjbmJWYWx1ZSIpLnZhbHVlID0gIiI7CiAgICBzYXZlQnV0dG9ucygpOyB0b2FzdCgiQnV0dG9uIGFkZGVkIik7CiAgfSk7CiAgc2hvd0hvb2tzWyJ2LWJ1dHRvbnMiXSA9ICgpID0+IGxvYWRCdXR0b25zKCkuY2F0Y2goKCkgPT4ge30pOwoKICAvLyA9PT09PT09PT09PT09PT09PSBzbGVlcCB0aW1lciA9PT09PT09PT09PT09PT09PQogIGxldCB0QWN0aW9uID0gInNsZWVwIiwgdGltZXJFbmRzID0gMCwgdGltZXJXaGF0ID0gIiI7CiAgJCQoIltkYXRhLXRhY3Rpb25dIikuZm9yRWFjaChiID0+IGIuYWRkRXZlbnRMaXN0ZW5lcigiY2xpY2siLCAoKSA9PiB7IHRBY3Rpb24gPSBiLmRhdGFzZXQudGFjdGlvbjsgJCQoIltkYXRhLXRhY3Rpb25dIikuZm9yRWFjaCh4ID0+IHguY2xhc3NMaXN0LnRvZ2dsZSgib24iLCB4ID09PSBiKSk7IH0pKTsKICAkJCgiW2RhdGEtdG1pbl0iKS5mb3JFYWNoKGIgPT4gYi5hZGRFdmVudExpc3RlbmVyKCJjbGljayIsICgpID0+IHsKICAgIHNlbmQoeyB0OiAidGltZXIiLCBhOiB0QWN0aW9uLCBtaW46ICtiLmRhdGFzZXQudG1pbiB9KTsKICAgIHRpbWVyRW5kcyA9IERhdGUubm93KCkgKyBiLmRhdGFzZXQudG1pbiAqIDYwMDAwOyB0aW1lcldoYXQgPSB0QWN0aW9uOyByZW5kZXJUaW1lcigpOwogICAgdG9hc3QoYFRoZSBQQyB3aWxsICR7dEFjdGlvbiA9PT0gInNsZWVwIiA/ICJzbGVlcCIgOiAic2h1dCBkb3duIn0gaW4gJHtiLnRleHRDb250ZW50fWApOwogIH0pKTsKICAkKCIjdGltZXJDYW5jZWwiKS5hZGRFdmVudExpc3RlbmVyKCJjbGljayIsICgpID0+IHsgc2VuZCh7IHQ6ICJ0aW1lcl9jYW5jZWwiIH0pOyB0aW1lckVuZHMgPSAwOyByZW5kZXJUaW1lcigpOyB0b2FzdCgiVGltZXIgY2FuY2VsbGVkIik7IH0pOwogIGZ1bmN0aW9uIHJlbmRlclRpbWVyKCkgewogICAgY29uc3QgbGVmdCA9IE1hdGgubWF4KDAsIE1hdGgucm91bmQoKHRpbWVyRW5kcyAtIERhdGUubm93KCkpIC8gMTAwMCkpOwogICAgJCgiI3RpbWVyQWN0aXZlIikuc3R5bGUuZGlzcGxheSA9IGxlZnQgPiAwID8gImJsb2NrIiA6ICJub25lIjsKICAgIGlmIChsZWZ0ID4gMCkgewogICAgICAkKCIjdGltZXJXaGF0IikudGV4dENvbnRlbnQgPSB0aW1lcldoYXQgPT09ICJzbGVlcCIgPyAiVGhlIFBDIHdpbGwgZ28gdG8gc2xlZXAgaW4iIDogIlRoZSBQQyB3aWxsIHNodXQgZG93biBpbiI7CiAgICAgIGNvbnN0IGggPSBNYXRoLmZsb29yKGxlZnQgLyAzNjAwKSwgbSA9IE1hdGguZmxvb3IobGVmdCAlIDM2MDAgLyA2MCksIHMgPSBsZWZ0ICUgNjA7CiAgICAgICQoIiN0aW1lckxlZnQiKS50ZXh0Q29udGVudCA9IChoID8gaCArICI6IiArIFN0cmluZyhtKS5wYWRTdGFydCgyLCAiMCIpIDogbSkgKyAiOiIgKyBTdHJpbmcocykucGFkU3RhcnQoMiwgIjAiKTsKICAgIH0KICB9CiAgYXN5bmMgZnVuY3Rpb24gc3luY1RpbWVyKCkgeyBjb25zdCBzID0gYXdhaXQgYXBpKCIvYXBpL3N0YXRzIik7IHRpbWVyRW5kcyA9IHMudGltZXIgPyBEYXRlLm5vdygpICsgcy50aW1lci5sZWZ0ICogMTAwMCA6IDA7IHRpbWVyV2hhdCA9IHMudGltZXI/LmFjdGlvbiB8fCAiIjsgfQogIHNob3dIb29rc1sidi10aW1lciJdID0gKCkgPT4gewogICAgc3luY1RpbWVyKCkudGhlbihyZW5kZXJUaW1lcikuY2F0Y2goKCkgPT4ge30pOwogICAgd2hpbGVTaG93aW5nKCJ2LXRpbWVyIiwgYXN5bmMgKCkgPT4geyByZW5kZXJUaW1lcigpOyB9LCAxMDAwKTsKICB9OwoKICAvLyA9PT09PT09PT09PT09PT09PSBQQyBzdGF0cyA9PT09PT09PT09PT09PT09PQogIGNvbnN0IHBjdCA9IChhLCBiKSA9PiBiID8gTWF0aC5yb3VuZCgxMDAgKiBhIC8gYikgOiAwOwogIGZ1bmN0aW9uIHVwVGltZShzKSB7IGNvbnN0IGQgPSBNYXRoLmZsb29yKHMgLyA4NjQwMCksIGggPSBNYXRoLmZsb29yKHMgJSA4NjQwMCAvIDM2MDApLCBtID0gTWF0aC5mbG9vcihzICUgMzYwMCAvIDYwKTsgcmV0dXJuIChkID8gZCArICJkICIgOiAiIikgKyBoICsgImggIiArIG0gKyAibSI7IH0KICBhc3luYyBmdW5jdGlvbiBwb2xsU3RhdHMoKSB7CiAgICBjb25zdCBzID0gYXdhaXQgYXBpKCIvYXBpL3N0YXRzIik7CiAgICAkKCIjc3RDcHUiKS50ZXh0Q29udGVudCA9IHMuY3B1ICsgIiUiOyAkKCIjbUNwdSIpLnN0eWxlLndpZHRoID0gcy5jcHUgKyAiJSI7CiAgICBjb25zdCBtcCA9IHBjdChzLm1lbV91c2VkLCBzLm1lbV90b3RhbCk7CiAgICAkKCIjc3RNZW0iKS50ZXh0Q29udGVudCA9IG1wICsgIiUiOyAkKCIjbU1lbSIpLnN0eWxlLndpZHRoID0gbXAgKyAiJSI7ICQoIiNzdE1lbTIiKS50ZXh0Q29udGVudCA9IGAke2ZtdEJ5dGVzKHMubWVtX3VzZWQpfSBvZiAke2ZtdEJ5dGVzKHMubWVtX3RvdGFsKX0gdXNlZGA7CiAgICBpZiAocy5kaXNrX3RvdGFsKSB7IGNvbnN0IGRwID0gcGN0KHMuZGlza191c2VkLCBzLmRpc2tfdG90YWwpOyAkKCIjc3REaXNrIikudGV4dENvbnRlbnQgPSBkcCArICIlIjsgJCgiI21EaXNrIikuc3R5bGUud2lkdGggPSBkcCArICIlIjsgJCgiI3N0RGlzazIiKS50ZXh0Q29udGVudCA9IGAke2ZtdEJ5dGVzKHMuZGlza190b3RhbCAtIHMuZGlza191c2VkKX0gZnJlZSBvZiAke2ZtdEJ5dGVzKHMuZGlza190b3RhbCl9YDsgfQogICAgJCgiI3N0QmF0Q2FyZCIpLnN0eWxlLmRpc3BsYXkgPSBzLmJhdHRlcnkgPyAiYmxvY2siIDogIm5vbmUiOwogICAgaWYgKHMuYmF0dGVyeSkgeyAkKCIjc3RCYXQiKS50ZXh0Q29udGVudCA9IHMuYmF0dGVyeS5wZXJjZW50ICsgIiUiICsgKHMuYmF0dGVyeS5jaGFyZ2luZyA/ICIg4pqhIiA6ICIiKTsgJCgiI21CYXQiKS5zdHlsZS53aWR0aCA9IHMuYmF0dGVyeS5wZXJjZW50ICsgIiUiOyB9CiAgICAkKCIjc3RVcCIpLnRleHRDb250ZW50ID0gdXBUaW1lKHMudXB0aW1lKTsKICB9CiAgc2hvd0hvb2tzWyJ2LXN0YXRzIl0gPSAoKSA9PiB3aGlsZVNob3dpbmcoInYtc3RhdHMiLCBwb2xsU3RhdHMsIDIwMDApOwoKICAvLyA9PT09PT09PT09PT09PT09PSBnYW1lIHBhZCA9PT09PT09PT09PT09PT09PQogIGxldCBncEFycm93cyA9IHN0b3JlLmdldCgiZ3BNYXAiLCAid2FzZCIpID09PSAiYXJyb3dzIjsKICBjb25zdCBESVJTID0gKCkgPT4gZ3BBcnJvd3MgPyB7IHVwOiAidXAiLCBsZWZ0OiAibGVmdCIsIHJpZ2h0OiAicmlnaHQiLCBkb3duOiAiZG93biIgfSA6IHsgdXA6ICJ3IiwgbGVmdDogImEiLCByaWdodDogImQiLCBkb3duOiAicyIgfTsKICBmdW5jdGlvbiByZW5kZXJNYXAoKSB7ICQoIiNncE1hcCIpLnRleHRDb250ZW50ID0gZ3BBcnJvd3MgPyAiQXJyb3dzIiA6ICJXQVNEIjsgfQogIHJlbmRlck1hcCgpOwogICQoIiNncE1hcCIpLmFkZEV2ZW50TGlzdGVuZXIoImNsaWNrIiwgKCkgPT4geyBncFJlc2V0KCk7IGdwQXJyb3dzID0gIWdwQXJyb3dzOyBzdG9yZS5zZXQoImdwTWFwIiwgZ3BBcnJvd3MgPyAiYXJyb3dzIiA6ICJ3YXNkIik7IHJlbmRlck1hcCgpOyB9KTsKICAvLyBMZXQgZ28gb2YgZXZlcnl0aGluZyAod2hlbiBsZWF2aW5nIHRoZSBwYWQgb3IgdGhlIGFwcCBnb2VzIHRvIHRoZSBiYWNrZ3JvdW5kKSwgb24gdGhlCiAgLy8gcGhvbmUgYW5kIG9uIHRoZSBQQywgc28gbm8ga2V5IG9yIGJ1dHRvbiBpcyBldmVyIGxlZnQgc3R1Y2sgZG93bi4KICBjb25zdCBncFJlc2V0cyA9IFtdOwogIGZ1bmN0aW9uIGdwUmVzZXQoKSB7IGdwUmVzZXRzLmZvckVhY2goZiA9PiBmKCkpOyBzZW5kKHsgdDogInJlbGVhc2VfYWxsIiB9KTsgfQogICQkKCIuZ2siKS5mb3JFYWNoKGIgPT4gewogICAgY29uc3Qga2V5ID0gKCkgPT4gYi5kYXRhc2V0LmhvbGQgfHwgRElSUygpW2IuZGF0YXNldC5kaXJdOwogICAgbGV0IGhlbGQgPSBudWxsOwogICAgZ3BSZXNldHMucHVzaCgoKSA9PiB7IGhlbGQgPSBudWxsOyBiLmNsYXNzTGlzdC5yZW1vdmUoImRvd24iKTsgfSk7CiAgICBjb25zdCBkb3duID0gZSA9PiB7IGUucHJldmVudERlZmF1bHQoKTsgaWYgKGhlbGQpIHJldHVybjsgaGVsZCA9IGtleSgpOyBiLmNsYXNzTGlzdC5hZGQoImRvd24iKTsgdHJ5IHsgYi5zZXRQb2ludGVyQ2FwdHVyZShlLnBvaW50ZXJJZCk7IH0gY2F0Y2gge30gc2VuZCh7IHQ6ICJrZXlkb3duIiwgazogaGVsZCB9KTsgYnV6eigxMCk7IH07CiAgICBjb25zdCB1cCA9IGUgPT4geyBlLnByZXZlbnREZWZhdWx0KCk7IGlmICghaGVsZCkgcmV0dXJuOyBzZW5kKHsgdDogImtleXVwIiwgazogaGVsZCB9KTsgaGVsZCA9IG51bGw7IGIuY2xhc3NMaXN0LnJlbW92ZSgiZG93biIpOyB9OwogICAgYi5hZGRFdmVudExpc3RlbmVyKCJwb2ludGVyZG93biIsIGRvd24pOwogICAgYi5hZGRFdmVudExpc3RlbmVyKCJwb2ludGVydXAiLCB1cCk7CiAgICBiLmFkZEV2ZW50TGlzdGVuZXIoInBvaW50ZXJjYW5jZWwiLCB1cCk7CiAgICBiLmFkZEV2ZW50TGlzdGVuZXIoImxvc3Rwb2ludGVyY2FwdHVyZSIsIHVwKTsKICAgIGIuYWRkRXZlbnRMaXN0ZW5lcigiY29udGV4dG1lbnUiLCBlID0+IGUucHJldmVudERlZmF1bHQoKSk7CiAgfSk7CgogIC8vID09PT09PT09PT09PT09PT09IG15IFBDcyA9PT09PT09PT09PT09PT09PQogIGZ1bmN0aW9uIHJlbWVtYmVyVGhpc1BDKG5hbWUpIHsKICAgIGNvbnN0IGxpc3QgPSBsb2FkUENzKCksIGkgPSBsaXN0LmZpbmRJbmRleChwID0+IHAudXJsID09PSBIRVJFX1VSTCk7CiAgICBjb25zdCBlbnRyeSA9IHsgbmFtZTogU3RyaW5nKG5hbWUgfHwgbG9jYXRpb24uaG9zdG5hbWUpLnNsaWNlKDAsIDMwKSwgdXJsOiBIRVJFX1VSTCB9OwogICAgaWYgKGkgPCAwKSBsaXN0LnVuc2hpZnQoZW50cnkpOyBlbHNlIGlmICghbGlzdFtpXS5jdXN0b20pIGxpc3RbaV0gPSB7IC4uLmxpc3RbaV0sIG5hbWU6IGVudHJ5Lm5hbWUgfTsKICAgIHNhdmVQQ3MobGlzdCk7CiAgICBpZiAoY3VycmVudCA9PT0gInYtcGNzIikgcmVuZGVyUENzKCk7CiAgfQogIGZ1bmN0aW9uIHJlbmRlclBDcygpIHsKICAgIGNvbnN0IGJveCA9ICQoIiNwY0xpc3QiKSwgbGlzdCA9IGxvYWRQQ3MoKTsKICAgIGJveC5yZXBsYWNlQ2hpbGRyZW4oKTsKICAgIGxpc3QuZm9yRWFjaCgocCwgaSkgPT4gewogICAgICBjb25zdCBoZXJlID0gcC51cmwgPT09IEhFUkVfVVJMLCByb3cgPSBlbCgiZGl2IiwgIml0ZW0iKSwgbWFpbiA9IGVsKCJidXR0b24iLCAibWFpbiIpLCB0eHQgPSBlbCgic3BhbiIsICJ0eHQiKTsKICAgICAgbGV0IGhvc3QgPSBwLnVybDsgdHJ5IHsgaG9zdCA9IG5ldyBVUkwocC51cmwpLmhvc3Q7IH0gY2F0Y2gge30KICAgICAgdHh0LmFwcGVuZChlbCgiYiIsICIiLCBwLm5hbWUgKyAoaGVyZSA/ICIgKHRoaXMgb25lKSIgOiAiIikpLCBlbCgic21hbGwiLCAiIiwgaG9zdCkpOwogICAgICBtYWluLmFwcGVuZChhdmF0YXIocC5uYW1lKSwgdHh0KTsKICAgICAgaWYgKCFoZXJlKSBtYWluLmFkZEV2ZW50TGlzdGVuZXIoImNsaWNrIiwgKCkgPT4geyBsb2NhdGlvbi5ocmVmID0gcC51cmwgKyAiI3Bjcz0iICsgZW5jb2RlVVJJQ29tcG9uZW50KEpTT04uc3RyaW5naWZ5KGxvYWRQQ3MoKSkpOyB9KTsKICAgICAgcm93LmFwcGVuZChtYWluKTsKICAgICAgaWYgKCFoZXJlKSB7CiAgICAgICAgY29uc3QgZGVsID0gZWwoImJ1dHRvbiIsICJpY29uLWJ0biIsICLinJUiKTsgZGVsLnNldEF0dHJpYnV0ZSgiYXJpYS1sYWJlbCIsICJSZW1vdmUiKTsKICAgICAgICBkZWwuYWRkRXZlbnRMaXN0ZW5lcigiY2xpY2siLCAoKSA9PiB7IGNvbnN0IGwgPSBsb2FkUENzKCk7IGwuc3BsaWNlKGksIDEpOyBzYXZlUENzKGwpOyByZW5kZXJQQ3MoKTsgfSk7CiAgICAgICAgcm93LmFwcGVuZChkZWwpOwogICAgICB9CiAgICAgIGJveC5hcHBlbmQocm93KTsKICAgIH0pOwogIH0KICAkKCIjcGNBZGQiKS5hZGRFdmVudExpc3RlbmVyKCJjbGljayIsICgpID0+IHsKICAgIGNvbnN0IG5hbWUgPSAkKCIjcGNBZGROYW1lIikudmFsdWUudHJpbSgpIHx8ICJQQyIsIHVybCA9ICQoIiNwY0FkZFVybCIpLnZhbHVlLnRyaW0oKTsKICAgIGxldCBvayA9IGZhbHNlOyB0cnkgeyBjb25zdCB1ID0gbmV3IFVSTCh1cmwpOyBvayA9IC9eaHR0cHM/OiQvLnRlc3QodS5wcm90b2NvbCkgJiYgdS5zZWFyY2hQYXJhbXMuZ2V0KCJrIik7IH0gY2F0Y2gge30KICAgIGlmICghb2spIHsgdG9hc3QoIlBhc3RlIHRoZSBmdWxsIGxpbmsgZnJvbSB0aGUgb3RoZXIgUEMgKGl0IGVuZHMgaW4gP2s94oCmKSIpOyByZXR1cm47IH0KICAgIGNvbnN0IGxpc3QgPSBsb2FkUENzKCk7CiAgICBpZiAoIWxpc3Quc29tZShwID0+IHAudXJsID09PSB1cmwpKSBsaXN0LnB1c2goeyBuYW1lLCB1cmwsIGN1c3RvbTogdHJ1ZSB9KTsKICAgIHNhdmVQQ3MobGlzdCk7ICQoIiNwY0FkZE5hbWUiKS52YWx1ZSA9ICQoIiNwY0FkZFVybCIpLnZhbHVlID0gIiI7IHJlbmRlclBDcygpOyB0b2FzdCgiUEMgYWRkZWQiKTsKICB9KTsKICBzaG93SG9va3NbInYtcGNzIl0gPSByZW5kZXJQQ3M7CgogIC8vIC0tLS0gc3RhcnQgb24gdGhlIGxhc3QgdXNlZCBzY3JlZW4gLS0tLQogIHNob3dWaWV3KHN0b3JlLmdldCgidGFiIiwgInYtcGFkIikpOwp9KSgpOwo8L3NjcmlwdD4KPC9ib2R5Pgo8L2h0bWw+Cg==",
 "manifest.json": "ewogICJuYW1lIjogIlBDIFJlbW90ZSIsCiAgInNob3J0X25hbWUiOiAiUEMgUmVtb3RlIiwKICAiZGlzcGxheSI6ICJzdGFuZGFsb25lIiwKICAib3JpZW50YXRpb24iOiAiYW55IiwKICAiYmFja2dyb3VuZF9jb2xvciI6ICIjMTExMzE3IiwKICAidGhlbWVfY29sb3IiOiAiIzExMTMxNyIsCiAgImljb25zIjogWwogICAgeyAic3JjIjogImljb24tMTkyLnBuZyIsICJzaXplcyI6ICIxOTJ4MTkyIiwgInR5cGUiOiAiaW1hZ2UvcG5nIiB9LAogICAgeyAic3JjIjogImljb24tNTEyLnBuZyIsICJzaXplcyI6ICI1MTJ4NTEyIiwgInR5cGUiOiAiaW1hZ2UvcG5nIiB9LAogICAgeyAic3JjIjogImljb24uc3ZnIiwgInNpemVzIjogImFueSIsICJ0eXBlIjogImltYWdlL3N2Zyt4bWwiIH0KICBdCn0K",
 "icon.svg": "PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCA1MTIgNTEyIj48cmVjdCB3aWR0aD0iNTEyIiBoZWlnaHQ9IjUxMiIgcng9IjExMiIgZmlsbD0iIzNhN2FmZSIvPjxyZWN0IHg9Ijk2IiB5PSIxMjgiIHdpZHRoPSIzMjAiIGhlaWdodD0iMjAwIiByeD0iMjAiIGZpbGw9Im5vbmUiIHN0cm9rZT0iI2ZmZiIgc3Ryb2tlLXdpZHRoPSIyOCIvPjxwYXRoIGQ9Ik0yMDAgMzkyaDExMk0yNTYgMzI4djY0IiBzdHJva2U9IiNmZmYiIHN0cm9rZS13aWR0aD0iMjgiIHN0cm9rZS1saW5lY2FwPSJyb3VuZCIvPjwvc3ZnPgo=",
 "apple-touch-icon.png": "iVBORw0KGgoAAAANSUhEUgAAALQAAAC0CAYAAAA9zQYyAAAE9UlEQVR4nOzaz2scZRzH8e/MbrpoW2u0RSuSGKzgKZiLv5A2gUp7VRFERJM19ug/oNQa9OC5e95tjagHoeKPo7qomCBexKgRUZISjKYKaWqy2d3MPD7Pprvu2ii9dfzwfpFZZrKze3rz8J3ZyVerVWeAiHx4GR0djQz4nwuLc759MD09fdUrdb1ef3VycnLK7zYMyJBO0M7n/NCRo3bzgVv+43RnM59/YkvnF14ol8uDxWJx0v+zbkBGdAXtbL3uzK0llqT/cnLOWb3pbHh42Pr7b3qqUjkzMDExfsy/tWlABsTtHedSa2w522g4+3MztV0+9bsO5m1gf651HLaa35JkezI5dOhOO3782OFKpTLvD683IAM6K3SaOvN/rZX61htjO9i//VahL7KRoV02d75uIeUkSWxmZqa1BVEUDZbLlfVicYILS1xzPSNHMHigz2647so2Uz+GbG1t2ch9Y3Z47Kj15SIfsx+gaxv24XvvGJAFXSt02roy/PnXhh89kh1Pjn3Bl8Lo4efo2Mec8y+xH7hbnwUyoGeFTi9vSbrzHbyQeTP5+718LrZC5DqrO3Ct9azQ7vIM7dKrC9TFzgq79y6cOPHckAEZ8I+gXWtWbk8QPm1LXNPWmsv+dkje9uT3Wz4udD7caKTVu2/LjxmQET0jR1iXQ9jhTsal5or9sPaRfXnhrMV92xeJ+3K320j/4za050ErxHvPjN6zb8KADOnch26t0NvXhbZcm7fZPyr21errnZiDi8mSffZ7yaYXnz7VjrlUKg2ePl1iiEYmdP2wEpp0dqH+o31z8Zz9tF7d8QP+55fxNx75+OWw//2yO/LAw08ucFGIrOhaof0vhI1Vm1t93xY3Znc82a/Vo289Ons27D//wbPPvDv/WrV1ZyQlaGRD1wyd2uxvb9tS/K2/ELzyIbrYRXe8+dgXi2H/iXP3v7TS+O5Uza3Yp7+Er4gNyIJO0LVazeKvd9uA3dtzgl+AF06efLFzW25q6pVKNGfj7eONaNMKhYIBWRCFh6J5wB8KQsvMCpBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JBC0JCSDy/VatUZIOAvAAAA//+uDN+PAAAABklEQVQDAHmSVZkQ3WoXAAAAAElFTkSuQmCC",
 "icon-192.png": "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",
 "icon-512.png": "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"
}


if __name__ == "__main__":
    main()
