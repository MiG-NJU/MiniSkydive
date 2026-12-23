"""MiniSkydive Native Windows 10/11 Floating Companion & Click-Through Ink Overlay.

Zero Electron / zero heavy Qt dependency — runs directly on standard Python (`tkinter` + Win32 `ctypes` + `websockets` + `sounddevice`):
  - Full-screen click-through topmost overlay (`WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST`)
    for on-screen ink (`pen`, `marker`, `label`, `caption`, `clear`) with automatic smooth expiry
  - Draggable bottom-center dark floating bar (`Listening` / `Working` / `Paused`, Live Mic, Text bar, `Stop`)
  - Full `/v1/session` protocol client: 24 kHz live microphone streaming, change-gated screen streaming,
    on-demand `media.frame.request` (`fresh_frame`), and Win32 `SendInput` command execution
"""
from __future__ import annotations

import argparse
import asyncio
import ctypes
import io
import json
import math
import os
import queue
import re
import struct
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageFilter

try:  # imported both as `windows.miniskydive_win` (tests) and as a script.
    from .mac_ui_render import ACCENTS, MacRenderer, compute_layout
except ImportError:  # pragma: no cover - direct script execution
    from mac_ui_render import ACCENTS, MacRenderer, compute_layout

from skydive_agent.actions.parser import parse_action_line
from skydive_agent.actions.windows_executor import (
    WindowsExecutor,
    capture_windows_screen,
    enable_windows_dpi_awareness,
    get_windows_primary_bounds,
    is_windows_admin_or_high_integrity,
    relaunch_windows_as_admin,
)
from skydive_agent.api.skydive_session import resample_pcm16
from skydive_agent.types import ScreenFrame

MEDIA_HEADER = struct.Struct(">BdI")
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_UNICODE_DASH_RE = re.compile(r"[\u2010-\u2015\u2212\ufe58\ufe63\uff0d]")
_NON_VISIBLE_ASCII_RE = re.compile(r"[^\x21-\x7e]+")


def _clean_ascii_field(raw: str) -> str:
    s = _UNICODE_DASH_RE.sub("-", raw or "").replace("：", ":").replace("／", "/").strip()
    return _NON_VISIBLE_ASCII_RE.sub("", s)


def _detect_dpi_scale(root: Any) -> float:
    """Detect active Windows monitor DPI scale factor (e.g. 1.0, 1.25, 1.5, 1.75, 2.0)."""
    try:
        fpix = getattr(root, "winfo_fpixels", None)
        if callable(fpix):
            dpi = float(fpix("1i"))
            if dpi > 40.0:
                return max(1.0, min(3.0, dpi / 96.0))
    except Exception:
        pass
    if sys.platform == "win32":
        try:
            get_dpi = getattr(ctypes.windll.user32, "GetDpiForSystem", None)  # type: ignore[attr-defined]
            if callable(get_dpi):
                dpi = float(get_dpi())
                if dpi > 40.0:
                    return max(1.0, min(3.0, dpi / 96.0))
        except Exception:
            pass
    return 1.0


def _ensure_loopback_no_proxy() -> None:
    for key in ("NO_PROXY", "no_proxy"):
        cur = os.environ.get(key, "")
        items = [x.strip() for x in cur.split(",") if x.strip()]
        changed = False
        for host in ("127.0.0.1", "localhost", "::1"):
            if host not in items:
                items.append(host)
                changed = True
        if changed:
            os.environ[key] = ",".join(items)


def _win_settings_path() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "MiniSkydive"
    else:
        base = Path.home() / ".config" / "miniskydive"
    return base / "settings.json"


def _load_saved_win_settings() -> dict[str, Any]:
    p = _win_settings_path()
    try:
        if p.is_file():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _save_win_settings(data: dict[str, Any]) -> None:
    p = _win_settings_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        existing = _load_saved_win_settings()
        existing.update({k: v for k, v in data.items() if v is not None})
        p.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        print(f"[WIN-SETTINGS] Persist warning: {exc}", flush=True)


def _compute_masked_screen_diff(prev_gray: np.ndarray | None, gray: np.ndarray) -> float:
    """Compute screen-change ratio while masking out the bottom taskbar & floating bar zone."""
    if prev_gray is None or prev_gray.shape != gray.shape:
        return 1.0
    h, w = gray.shape
    mask = np.ones((h, w), dtype=bool)
    # Mask bottom taskbar strip (bottom ~8%) and bottom-center MiniSkydive floating bar zone
    taskbar_y = max(1, int(h * 0.92))
    bar_y = max(1, int(h * 0.76))
    bar_x0 = int(w * 0.20)
    bar_x1 = int(w * 0.80)
    mask[taskbar_y:, :] = False
    mask[bar_y:, bar_x0:bar_x1] = False
    changed = (np.abs(gray - prev_gray) >= 14) & mask
    valid = int(np.sum(mask))
    return float(np.sum(changed)) / float(max(1, valid))

INK_PALETTE: dict[str, str] = {
    "coral": "#FF685C",
    "amber": "#FFB547",
    "gold": "#F5C451",
    "sky": "#38BDF8",
    "cyan": "#22D3EE",
    "mint": "#34D399",
    "emerald": "#10B981",
    "green": "#22C55E",
    "rose": "#F472B6",
    "pink": "#EC4899",
    "red": "#EF4444",
    "violet": "#A78BFA",
    "purple": "#9333EA",
    "blue": "#3B82F6",
    "orange": "#FB923C",
    "yellow": "#FACC15",
    "white": "#F8FAFC",
    "ink": "#162235",
    "black": "#111827",
    "gray": "#94A3B8",
    "grey": "#94A3B8",
    "brown": "#92400E",
}

TRANSPARENT_KEY = "#010203"
GLASS_OPACITY = 0.86
FROST_ALPHA = 228
FROST_INTERVAL_S = 0.20


class _TextStub:
    """Compatibility shim exposing the text/state of drawn macOS-style controls."""

    def __init__(self, text: str = "", *, packed: bool = False) -> None:
        self._text = str(text)
        self.packed = bool(packed)
        self.kw: dict[str, Any] = {"text": self._text}

    def get(self) -> str:
        return self._text

    def configure(self, **kw: Any) -> None:
        self.kw.update(kw)
        if "text" in kw:
            self._text = str(kw["text"])


def _windows_theme() -> str:
    try:
        import winreg

        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")
        try:
            val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
        finally:
            winreg.CloseKey(key)
        return "light" if int(val) == 1 else "dark"
    except Exception:
        return "dark"


def _resolve_hex_color(name: str | None, default: str = "#FF685C") -> str:
    if not name:
        return default
    s = name.strip()
    if s.startswith("#") and len(s) == 7:
        return s
    return INK_PALETTE.get(s.lower(), default)


def _make_win32_click_through(hwnd: int) -> None:
    """Apply `WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE` + colorkey + capture exclusion."""
    if sys.platform != "win32" or not hwnd:
        return
    GWL_EXSTYLE = -20
    WS_EX_LAYERED = 0x00080000
    WS_EX_TRANSPARENT = 0x00000020
    WS_EX_TOOLWINDOW = 0x00000080
    WS_EX_NOACTIVATE = 0x08000000
    LWA_COLORKEY = 0x00000001
    WDA_EXCLUDEFROMCAPTURE = 0x00000011
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    user32.SetWindowLongW(
        hwnd,
        GWL_EXSTYLE,
        style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
    )
    # Reinforce BGR colorkey for TRANSPARENT_KEY="#010203" -> 0x00030201
    if hasattr(user32, "SetLayeredWindowAttributes"):
        try:
            user32.SetLayeredWindowAttributes(hwnd, 0x00030201, 255, LWA_COLORKEY)
        except Exception:
            pass
    # Exclude HUD ink & Virtual AI Cursor from screen capture on Win10 2004+ / Win11 so VLM never sees its own cursor badge
    if hasattr(user32, "SetWindowDisplayAffinity"):
        try:
            user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
        except Exception:
            pass


class _XRectangle(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_short),
        ("y", ctypes.c_short),
        ("width", ctypes.c_ushort),
        ("height", ctypes.c_ushort),
    ]


def _collect_x11_window_chain(x11: Any, dpy: int, win_id: int) -> list[int]:
    x11.XQueryTree.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.POINTER(ctypes.c_ulong)),
        ctypes.POINTER(ctypes.c_uint),
    ]
    x11.XQueryTree.restype = ctypes.c_int
    x11.XFree.argtypes = [ctypes.c_void_p]
    chain = [int(win_id)]
    cur = int(win_id)
    for _ in range(6):
        root_w = ctypes.c_ulong(0)
        parent_w = ctypes.c_ulong(0)
        children_p = ctypes.POINTER(ctypes.c_ulong)()
        nchildren = ctypes.c_uint(0)
        if not x11.XQueryTree(dpy, cur, ctypes.byref(root_w), ctypes.byref(parent_w), ctypes.byref(children_p), ctypes.byref(nchildren)):
            break
        if children_p:
            x11.XFree(children_p)
        pw = int(parent_w.value)
        rw = int(root_w.value)
        if not pw or pw == rw or pw in chain:
            break
        chain.append(pw)
        cur = pw
    return chain


_X11_ERR_HANDLER_TYPE = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
_NOOP_X11_ERR_HANDLER = _X11_ERR_HANDLER_TYPE(lambda _dpy, _ev: 0)


def _sync_x11_overlay_shape(win_id: int, bboxes: list[tuple[int, int, int, int]]) -> None:
    """On X11 desktop simulations (Xvfb / WSLg), cut out `TRANSPARENT_KEY` and make input click-through via XShape."""
    if sys.platform == "win32" or not win_id:
        return
    try:
        x11 = ctypes.cdll.LoadLibrary("libX11.so.6")
        xext = ctypes.cdll.LoadLibrary("libXext.so.6")
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        x11.XFlush.argtypes = [ctypes.c_void_p]
        xext.XShapeCombineRectangles.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(_XRectangle),
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
        ]
        x11.XSetErrorHandler.argtypes = [ctypes.c_void_p]
        x11.XSetErrorHandler.restype = ctypes.c_void_p
        x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        dpy = x11.XOpenDisplay(None)
        if not dpy:
            return
        prev_h = x11.XSetErrorHandler(ctypes.cast(_NOOP_X11_ERR_HANDLER, ctypes.c_void_p))
        try:
            targets = _collect_x11_window_chain(x11, dpy, int(win_id))
            rects: list[_XRectangle] = []
            for x0, y0, x1, y1 in bboxes:
                rx = max(0, int(x0) - 3)
                ry = max(0, int(y0) - 3)
                rw = max(1, int(x1 - x0) + 6)
                rh = max(1, int(y1 - y0) + 6)
                rects.append(_XRectangle(rx, ry, rw, rh))
            arr = (_XRectangle * len(rects))(*rects) if rects else None
            for target_xid in targets:
                # ShapeInput (2) = empty -> 100% click-through on X11 (matches Win32 WS_EX_TRANSPARENT)
                xext.XShapeCombineRectangles(dpy, target_xid, 2, 0, 0, None, 0, 0, 0)
                # ShapeBounding (0) = union of active canvas item bounding boxes
                if arr is not None:
                    xext.XShapeCombineRectangles(dpy, target_xid, 0, 0, 0, arr, len(rects), 0, 0)
                else:
                    xext.XShapeCombineRectangles(dpy, target_xid, 0, 0, 0, None, 0, 0, 0)
            x11.XSync(dpy, 0)
        finally:
            x11.XSetErrorHandler(prev_h)
            x11.XCloseDisplay(dpy)
    except Exception:
        pass


class _Win32GlassLayer:
    """Frosted backdrop + antialiased rim around the Tk colour-key window.

    Ported from EasySkydive: a per-pixel alpha layered window sits below Tk
    with a blurred sample of the surrounding desktop masked to the panel
    silhouette; another layered layer above Tk carries the fractional alpha
    edge pixels so rounded corners stay smooth.  Tk's ``-alpha`` lets the
    frost show through the card surfaces.
    """

    def __init__(self, root: Any) -> None:
        from ctypes import wintypes as wt

        self.root = root
        self.user = u = ctypes.WinDLL("user32", use_last_error=True)
        self.gdi = g = ctypes.WinDLL("gdi32", use_last_error=True)
        ptr = ctypes.c_void_p
        u.GetParent.argtypes = [wt.HWND]
        u.GetParent.restype = wt.HWND
        u.CreateWindowExW.argtypes = [
            wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, wt.INT, wt.INT, wt.INT, wt.INT,
            wt.HWND, wt.HMENU, wt.HINSTANCE, ptr,
        ]
        u.CreateWindowExW.restype = wt.HWND
        u.UpdateLayeredWindow.argtypes = [
            wt.HWND, wt.HDC, ptr, ptr, wt.HDC, ptr, wt.DWORD, ptr, wt.DWORD,
        ]
        u.SetWindowPos.argtypes = [wt.HWND, wt.HWND, wt.INT, wt.INT, wt.INT, wt.INT, wt.UINT]
        u.ShowWindow.argtypes = [wt.HWND, wt.INT]
        u.DestroyWindow.argtypes = [wt.HWND]
        u.GetDC.argtypes = [wt.HWND]
        u.GetDC.restype = wt.HDC
        u.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
        g.CreateCompatibleDC.argtypes = [wt.HDC]
        g.CreateCompatibleDC.restype = wt.HDC
        g.CreateDIBSection.argtypes = [wt.HDC, ptr, wt.UINT, ctypes.POINTER(ptr), wt.HANDLE, wt.DWORD]
        g.CreateDIBSection.restype = wt.HBITMAP
        g.SelectObject.argtypes = [wt.HDC, wt.HANDLE]
        g.SelectObject.restype = wt.HANDLE
        g.DeleteObject.argtypes = [wt.HANDLE]
        g.DeleteDC.argtypes = [wt.HDC]
        g.SetStretchBltMode.argtypes = [wt.HDC, wt.INT]
        g.StretchBlt.argtypes = [
            wt.HDC, wt.INT, wt.INT, wt.INT, wt.INT,
            wt.HDC, wt.INT, wt.INT, wt.INT, wt.INT, wt.DWORD,
        ]

        child = root.winfo_id()
        self.owner = owner = u.GetParent(child) or child
        # WS_EX_LAYERED | TRANSPARENT | NOACTIVATE | TOOLWINDOW, WS_POPUP
        style = 0x80000 | 0x20 | 0x08000000 | 0x80
        self.hwnd = u.CreateWindowExW(style, "STATIC", "", 0x80000000,
                                      0, 0, 0, 0, owner, None, None, None)
        if not self.hwnd:
            raise ctypes.WinError(ctypes.get_last_error())
        # Frost layer is top-level and placed just below the topmost owner.
        self.frost = u.CreateWindowExW(style | 0x08, "STATIC", "", 0x80000000,
                                       0, 0, 0, 0, None, None, None, None)
        self._edge: Image.Image | None = None
        self._shape: Image.Image | None = None
        self._last_sample: Image.Image | None = None
        self._next_sample = 0.0
        self._opacity_set = False
        root.bind("<Destroy>", self._on_destroy, add="+")
        for event in ("<Map>", "<Unmap>", "<Configure>"):
            root.bind(event, self._sync, add="+")

    @property
    def frost_ready(self) -> bool:
        return bool(self.frost and self._opacity_set)

    def _on_destroy(self, event: Any) -> None:
        if event.widget is self.root:
            self.close()

    def set_shape(self, shape: Image.Image) -> None:
        if self._shape is None or self._shape.size != shape.size or self._shape.tobytes() != shape.tobytes():
            self._shape = shape.copy()
            self._last_sample = None
            self._next_sample = 0.0

    def _sync(self, event: Any = None) -> None:
        from ctypes import wintypes as wt

        if event is not None and getattr(event, "widget", None) is not self.root:
            return
        if not self.hwnd:
            return
        if not self.root.winfo_ismapped():
            self.user.ShowWindow(self.hwnd, 0)
            if self.frost:
                self.user.ShowWindow(self.frost, 0)
            return
        x, y = self.root.winfo_rootx(), self.root.winfo_rooty()
        # Edge layer stays above the topmost Tk root.
        self.user.SetWindowPos(self.hwnd, wt.HWND(-1), x, y, 0, 0, 0x01 | 0x10 | 0x40)
        if self.frost:
            # Insert directly below owner in the topmost band.
            self.user.SetWindowPos(self.frost, self.owner, x, y, 0, 0, 0x01 | 0x10 | 0x40)
            self.user.ShowWindow(self.frost, 4)
        if self._edge is not None:
            self._paint_edge_now()
        if self._shape is not None:
            self._next_sample = 0.0
            self.refresh_frost(time.monotonic())

    def paint(self, edge: Image.Image) -> None:
        self._edge = edge.copy()
        if self.hwnd and self.root.winfo_ismapped():
            self._paint_edge_now()

    def _paint_edge_now(self) -> None:
        if not self.hwnd or self._edge is None or not self.root.winfo_ismapped():
            return
        edge = self._edge
        if self._opacity_set:
            edge = edge.copy()
            edge.putalpha(edge.getchannel("A").point(lambda a: int(a * GLASS_OPACITY)))
        self._paint_layer(edge, self.hwnd, 255)

    def _paint_layer(self, image: Image.Image, hwnd: int, alpha: int) -> None:
        from ctypes import byref, wintypes as wt

        w, h = image.size
        pixels = image.convert("RGBa").tobytes("raw", "BGRa")
        g = self.gdi
        # Top-down 32-bit BI_RGB DIB, with premultiplied BGRA for AC_SRC_ALPHA.
        header = struct.pack("<IiiHHIIiiII", 40, w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
        dc = g.CreateCompatibleDC(None)
        if not dc:
            raise ctypes.WinError(ctypes.get_last_error())
        bitmap = previous = None
        try:
            bits = ctypes.c_void_p()
            bitmap = g.CreateDIBSection(dc, header, 0, byref(bits), None, 0)
            if not bitmap or not bits.value:
                raise ctypes.WinError(ctypes.get_last_error())
            previous = g.SelectObject(dc, bitmap)
            if not previous:
                raise ctypes.WinError(ctypes.get_last_error())
            ctypes.memmove(bits, pixels, len(pixels))
            pos = wt.POINT(self.root.winfo_rootx(), self.root.winfo_rooty())
            blend = (ctypes.c_ubyte * 4)(0, 0, alpha, 1)
            if not self.user.UpdateLayeredWindow(hwnd, None, byref(pos), byref(wt.SIZE(w, h)),
                                                 dc, byref(wt.POINT()), 0, byref(blend), 2):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            if previous:
                g.SelectObject(dc, previous)
            if bitmap:
                g.DeleteObject(bitmap)
            g.DeleteDC(dc)

    def refresh_frost(self, now: float, *, force: bool = False) -> None:
        if not self.frost or self._shape is None or not self.root.winfo_ismapped():
            return
        if not force and now < self._next_sample:
            return
        try:
            self._next_sample = now + FROST_INTERVAL_S
            self.user.ShowWindow(self.frost, 4)
            bbox = self._shape.getbbox()
            if not bbox:
                return
            W, H = self._shape.size
            sw = max(6, min(18, W // 36))
            sh = max(6, min(18, H // 36))
            sample = self._sample_ring(sw, sh)
            if self._last_sample is None or sample.tobytes() != self._last_sample.tobytes():
                self._last_sample = sample
                frost = Image.new("RGBA", (W, H), (0, 0, 0, 0))
                frost.paste(sample.resize((W, H), Image.Resampling.BILINEAR), (0, 0))
                frost.putalpha(self._shape)
                self._paint_layer(frost, self.frost, FROST_ALPHA)
                self.user.SetWindowPos(self.frost, self.owner, self.root.winfo_rootx(),
                                       self.root.winfo_rooty(), 0, 0, 0x01 | 0x10 | 0x40)
                self.user.ShowWindow(self.frost, 4)
                if not self._opacity_set:
                    self.root.wm_attributes("-alpha", GLASS_OPACITY)
                    self._opacity_set = True
                    if self._edge is not None:
                        self._paint_edge_now()
        except OSError:
            self._remove_frost()

    def _remove_frost(self) -> None:
        if self.frost:
            self.user.DestroyWindow(self.frost)
            self.frost = None
            try:
                self.root.wm_attributes("-alpha", 1.0)
            except Exception:
                pass
            self._opacity_set = False

    def _sample_ring(self, sw: int, sh: int) -> Image.Image:
        """Blurred desktop colours sampled from thin strips just outside the panel."""
        from ctypes import byref

        g = self.gdi
        W, H = self._shape.size if self._shape is not None else (1, 1)
        x0, y0 = self.root.winfo_rootx(), self.root.winfo_rooty()
        screen_w, screen_h = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        margin = 6
        dw, dh = sw + 2, sh + 2
        header = struct.pack("<IiiHHIIiiII", 40, dw, -dh, 1, 32, 0, 0, 0, 0, 0, 0)
        dc = g.CreateCompatibleDC(None)
        if not dc:
            raise OSError("CreateCompatibleDC failed")
        bitmap = previous = None
        try:
            bits = ctypes.c_void_p()
            bitmap = g.CreateDIBSection(dc, header, 0, byref(bits), None, 0)
            if not bitmap or not bits.value:
                raise OSError("CreateDIBSection failed")
            previous = g.SelectObject(dc, bitmap)
            if not previous:
                raise OSError("SelectObject failed")
            screen = self.user.GetDC(None)
            if not screen:
                raise OSError("GetDC failed")
            try:
                g.SetStretchBltMode(dc, 4)  # HALFTONE

                def blit(dx: int, dy: int, dw_: int, dh_: int, sx: int, sy: int, sw_: int, sh_: int) -> None:
                    sx = max(0, min(screen_w - 1, sx))
                    sy = max(0, min(screen_h - 1, sy))
                    sw_ = max(1, min(screen_w - sx, sw_))
                    sh_ = max(1, min(screen_h - sy, sh_))
                    g.StretchBlt(dc, dx, dy, dw_, dh_, screen, sx, sy, sw_, sh_, 0x00CC0020)

                top_y = max(0, y0 - margin)
                blit(1, 0, sw, 1, x0, top_y, W, max(1, y0 - top_y))
                bottom_y = min(screen_h - 1, y0 + H + margin - 1)
                blit(1, dh - 1, sw, 1, x0, y0 + H, W, max(1, bottom_y - (y0 + H) + 1))
                left_x = max(0, x0 - margin)
                blit(0, 1, 1, sh, left_x, y0, left_x + margin - left_x if left_x < x0 else 1, H)
                right_x = min(screen_w - 1, x0 + W + margin - 1)
                blit(dw - 1, 1, 1, sh, x0 + W, y0, max(1, right_x - (x0 + W) + 1), H)
                g.GdiFlush()
                raw = np.frombuffer(ctypes.string_at(bits, dw * dh * 4), dtype=np.uint8).reshape(dh, dw, 4)
                arr = raw[..., :3][..., ::-1].astype(np.float64)
            finally:
                self.user.ReleaseDC(None, screen)
        finally:
            if previous:
                g.SelectObject(dc, previous)
            if bitmap:
                g.DeleteObject(bitmap)
            g.DeleteDC(dc)
        top = arr[0, 1:sw + 1]
        bottom = arr[dh - 1, 1:sw + 1]
        left = arr[1:sh + 1, 0]
        right = arr[1:sh + 1, dw - 1]
        u = np.linspace(0.0, 1.0, sw)[None, :, None]
        v = np.linspace(0.0, 1.0, sh)[:, None, None]
        tl, tr, bl, br = top[0], top[-1], bottom[0], bottom[-1]
        grid = ((1 - v) * top[None, :, :] + v * bottom[None, :, :]
                + (1 - u) * left[:, None, :] + u * right[:, None, :]
                - ((1 - u) * (1 - v) * tl + u * (1 - v) * tr + (1 - u) * v * bl + u * v * br))
        sample = Image.fromarray(np.clip(grid, 0, 255).astype(np.uint8))
        return sample.filter(ImageFilter.GaussianBlur(1.2))

    def close(self) -> None:
        if self.hwnd:
            self.user.DestroyWindow(self.hwnd)
            self.hwnd = None
        self._remove_frost()


class MiniSkydiveWindowsClient:
    def __init__(
        self,
        ws_url: str,
        *,
        max_edge: int = 1280,
        tk_module: Any = None,
        owns_backend: bool = False,
        virtual_cursor: bool = True,
        theme: str = "auto",
    ) -> None:
        enable_windows_dpi_awareness()
        if tk_module is None:
            import tkinter as tk_mod

            self.tk = tk_mod
        else:
            self.tk = tk_module
        self.ws_url = ws_url
        self.max_edge = max_edge
        self.jpeg_quality = 58
        self.owns_backend = bool(owns_backend)
        saved_init = _load_saved_win_settings()
        self.virtual_cursor_enabled = bool(saved_init.get("virtual_cursor", virtual_cursor))
        self.session_id: str = ""
        self.ui_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.out_queue: asyncio.Queue[tuple[str, Any]] | None = None
        self.net_loop: asyncio.AbstractEventLoop | None = None
        self._live_state_event: asyncio.Event | None = None
        self.stop_flag = threading.Event()

        self.live_on = True
        self.task_active = False
        self.status_label = "Connecting"
        self.executor = WindowsExecutor(coord_space="pixel")

        self._real_ui = getattr(self.tk, "__name__", "") == "tkinter"
        self.drawer = "none"
        self.bubble: dict[str, Any] | None = None
        self.connection_note: str | None = None
        self.tasks: list[dict[str, Any]] = []
        self.active_task_title: str | None = None
        self.active_notes: list[str] = []
        self._pending_task_title: str | None = None
        self._known_task_titles: set[str] = set()
        self._anim_t = 0.0
        self._last_anim_render = 0.0
        self._hover_action: str | None = None
        self._pressed_hit: tuple[str, Any] | None = None
        self._hit_regions: list[tuple[float, float, float, float, str, Any]] = []
        self._layout: Any = None
        self._photo: Any = None
        self._backdrop: Image.Image | None = None
        self._mac_renderer = MacRenderer()
        t_req = str(theme or "auto").strip().lower()
        self._theme = _windows_theme() if t_req in ("", "auto") else ("light" if t_req == "light" else "dark")
        self._drag_window_origin = (0, 0)
        self._panel_x = 0
        self._panel_bottom = 0
        self._last_geom: tuple[int, int, int, int] | None = None
        self._api_entries: dict[str, Any] = {}
        self._api_entry_vars: dict[str, Any] = {}
        self._api_values: dict[str, Any] = {}
        self._api_asr_mode = "local"
        self._api_banner = ""
        self._api_saving = False
        self._ink_tool = "pen"
        self._ink_color = "coral"
        self._draw_mode_active = False
        self._route_captions = True
        self._entry_focused = False
        self._last_draft = ""

        _, _, self.screen_w, self.screen_h = get_windows_primary_bounds()
        self.root = self.tk.Tk()
        self.root.title("MiniSkydive")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.configure(bg=TRANSPARENT_KEY if self._real_ui else "#111622")
        self.dpi_scale = _detect_dpi_scale(self.root)

        self._drag_origin = (0, 0)
        if self._real_ui:
            self.root.withdraw()
            if sys.platform == "win32":
                try:
                    self.root.wm_attributes("-transparentcolor", TRANSPARENT_KEY)
                except Exception:
                    pass
            # Solid flat surfaces: no frosted-glass backdrop capture.
            self._backdrop = None
        self._edge_overlay: _Win32GlassLayer | None = None
        self._build_floating_bar()
        self._layout_floating_bar()
        if sys.platform == "win32" and self._real_ui:
            try:
                self._edge_overlay = _Win32GlassLayer(self.root)
            except Exception as exc:
                print(f"[UI] Edge overlay unavailable, using colour-key fallback: {exc}", file=sys.stderr)
            if self._edge_overlay is not None:
                self._refresh_mac_ui()
        self._build_overlay_window()

        self._ink_items: list[tuple[list[int], float]] = []
        self._caption_expiry: float = 0.0
        self._caption_ids: list[int] = []
        self._cursor_item_ids: list[int] = []
        self._cursor_pos: tuple[float, float] = (self.screen_w * 0.5, self.screen_h * 0.5)
        self._cursor_target: tuple[float, float] = self._cursor_pos
        self._cursor_verb: str = "move"
        self._cursor_expiry: float = 0.0

    def _sp(self, px: int) -> int:
        return max(1, int(round(px * self.dpi_scale)))

    # ------------------------------------------------------------------
    # macOS-style floating companion (real Tk only; legacy widgets are kept
    # for the headless Tk stubs used by the upstream test-suite).
    # ------------------------------------------------------------------
    def _mac_state(self) -> dict[str, Any]:
        label = self.status_label.upper()
        if self.task_active and label in ("", "LISTENING", "LIVE", "PAUSED", "IDLE", "CONNECTING"):
            label = "ACTION"
        if not self.live_on and not self.task_active and label not in ("OFFLINE", "RECONNECTING", "CONNECTING", "SYNC"):
            label = "PAUSED"
        draft = ""
        try:
            draft = self._input.get() if getattr(self, "_real_ui", False) else self.entry.get()
        except Exception:
            draft = ""
        return {
            "scale": self.dpi_scale,
            "theme": self._theme,
            "root_x": self._panel_x,
            "root_y": self._panel_bottom - int(round((getattr(self, "_layout", None).height if getattr(self, "_layout", None) else 82.0) * self.dpi_scale)),
            "backdrop": self._backdrop,
            "status": {"label": label},
            "live_on": self.live_on,
            "draft_has_text": bool(draft.strip()),
            "draft_text": draft,
            "entry_focused": self._entry_focused,
            "task_active": self.task_active,
            "drawer": self.drawer,
            "bubble": self.bubble,
            "connection_note": self.connection_note,
            "tasks": self.tasks,
            "active_task_title": self.active_task_title,
            "active_notes": self.active_notes,
            "anim_t": self._anim_t,
            "mic_level": 0.34,
            "ink_tool": self._ink_tool,
            "ink_color": self._ink_color,
            "draw_mode_active": self._draw_mode_active,
            "route_captions": self._route_captions,
            "api_values": self._api_values,
            "api_asr_mode": self._api_asr_mode,
            "api_banner": self._api_banner,
            "api_saving": self._api_saving,
        }

    def _refresh_mac_ui(self, *, force_layout: bool = True) -> None:
        if not getattr(self, "_real_ui", False) or not hasattr(self, "capsule"):
            return
        try:
            from PIL import ImageTk

            state = self._mac_state()
            layout = compute_layout(state)
            Wp = max(1, int(round(layout.width * self.dpi_scale)))
            Hp = max(1, int(round(layout.height * self.dpi_scale)))
            if not self._panel_x:
                self._panel_x = max(0, (self.screen_w - Wp) // 2)
            if not self._panel_bottom:
                self._panel_bottom = self.screen_h - self._sp(48)
            x = max(-Wp + 160, min(self.screen_w - 160, self._panel_x))
            y = self._panel_bottom - Hp
            self._panel_x = x
            state["root_x"] = x
            state["root_y"] = y
            img, hits, layout = self._mac_renderer.render(state)
            # Paint the fractional-alpha contour on a layered Win32 window so
            # rounded corners stay antialiased; Tk gets only fully opaque pixels.
            # The same layered helper keeps a blurred desktop frost behind Tk.
            alpha = img.getchannel("A")
            overlay_painted = False
            if self._edge_overlay is not None:
                try:
                    self._edge_overlay.set_shape(alpha)
                    self._edge_overlay.refresh_frost(time.monotonic())
                    edge = img.copy()
                    edge.putalpha(alpha.point(lambda a: a if 0 < a < 255 else 0))
                    self._edge_overlay.paint(edge)
                    mask = alpha.point(lambda a: 255 if a >= 255 else 0)
                    overlay_painted = True
                except Exception as exc:
                    print(f"[UI] Glass overlay paint failed: {exc}", file=sys.stderr)
                    self._edge_overlay.close()
                    self._edge_overlay = None
            if not overlay_painted:
                mask = alpha.point(lambda a: 255 if a >= 128 else 0)
            key_rgb = (1, 2, 3)
            flat = Image.new("RGB", img.size, key_rgb)
            flat.paste(img.convert("RGB"), (0, 0), mask)
            img = flat
            Wp, Hp = img.size
            self._hit_regions = hits
            self._layout = layout
            geom = (Wp, Hp, int(x), int(y))
            if force_layout and geom != self._last_geom:
                self.capsule.configure(width=Wp, height=Hp)
                self.root.geometry(f"{Wp}x{Hp}+{int(x)}+{int(y)}")
                self._last_geom = geom
                try:
                    if not self.root.winfo_ismapped():
                        self.root.deiconify()
                except Exception:
                    pass
            self._photo = ImageTk.PhotoImage(img, master=self.root)
            self.capsule.itemconfigure(self._surface, image=self._photo)
            self._place_mac_entries(layout, img)
        except Exception as exc:
            print(f"[WIN-UI] macOS render warning: {exc}", flush=True)

    def _place_mac_entries(self, layout: Any, img: Image.Image) -> None:
        scale = self.dpi_scale
        dark = self._theme != "light"
        fg = "#FAFAFF" if dark else "#1C1C22"
        input_bg = "#252535" if dark else "#F4F3F8"
        ex, ey, ew, eh = layout.entry
        px, py, pw, ph = (int(round(ex * scale)), int(round(ey * scale)), max(20, int(round(ew * scale))), max(18, int(round(eh * scale))))
        if not self._entry_focused:
            try:
                self.entry.place_forget()
                self._hint.place_forget()
            except Exception:
                pass
        else:
            # Match the Tk Entry background to the frosted glass underneath.
            try:
                sx = max(0, min(img.width - 1, px + pw // 2))
                sy = max(0, min(img.height - 1, py + ph // 2))
                r, g, b = img.getpixel((sx, sy))[:3]
                input_bg = f"#{r:02x}{g:02x}{b:02x}"
            except Exception:
                pass
            self.entry.configure(
                bg=input_bg,
                fg=fg,
                insertbackground=fg,
                selectbackground="#6366F1" if dark else "#818CF8",
                selectforeground="#FFFFFF",
            )
            self.entry.place(x=px, y=py, width=pw, height=ph)
            draft = ""
            try:
                draft = self._input.get()
            except Exception:
                pass
            if draft:
                self._hint.place_forget()
            else:
                placeholder = "Ask MiniSkydive…" if self.task_active else "Ask MiniSkydive, or just speak…"
                self._hint.configure(text=placeholder, bg=input_bg, fg=("#B9B9CD" if dark else "#777787"))
                self._hint.place(x=px + 1, y=py, width=max(10, pw - 2), height=ph)
                self._hint.lift()

        # API drawer embedded inputs
        wanted = layout.api_entries if self.drawer == "api" else {}
        for key, ent in list(self._api_entries.items()):
            if key not in wanted:
                try:
                    ent.place_forget()
                except Exception:
                    pass
        for key, (rx, ry, rw, rh) in wanted.items():
            ent = self._api_entries.get(key)
            if ent is None:
                tk = self.tk
                var = tk.StringVar(master=self.root, value=str(self._api_values.get(key, "")))
                ent = tk.Entry(
                    self.capsule,
                    textvariable=var,
                    relief="flat",
                    bd=0,
                    highlightthickness=0,
                    font=("Microsoft YaHei UI", -max(8, int(round(11 * scale)))),
                )
                if key.endswith("_key"):
                    ent.configure(show="•")
                ent.bind("<Return>", lambda _e: self._save_api_drawer())
                ent.bind("<FocusOut>", self._on_api_entry_blur)
                self._api_entries[key] = ent
                self._api_entry_vars[key] = var
            ix, iy, iw, ih = (
                int(round(rx * scale)) + max(2, int(round(4 * scale))),
                int(round(ry * scale)) + 1,
                max(20, int(round(rw * scale)) - max(4, int(round(8 * scale)))),
                max(14, int(round(rh * scale)) - 2),
            )
            field_bg = "#2D2E3D" if dark else "#EEEEF6"
            try:
                sx = max(0, min(img.width - 1, ix + 4))
                sy = max(0, min(img.height - 1, iy + ih // 2))
                r, g, b = img.getpixel((sx, sy))[:3]
                field_bg = f"#{r:02x}{g:02x}{b:02x}"
            except Exception:
                pass
            ent.configure(bg=field_bg, fg=fg, insertbackground=fg, selectbackground="#6366F1", selectforeground="#FFFFFF")
            ent.place(x=ix, y=iy, width=iw, height=ih)

    def _on_api_entry_blur(self, _event: Any = None) -> None:
        for key, ent in self._api_entries.items():
            try:
                self._api_values[key] = ent.get()
            except Exception:
                pass

    def _layout_floating_bar(self) -> None:
        if self._real_ui:
            self._refresh_mac_ui()
            return
        self._layout_compat_floating_bar()

    def _layout_compat_floating_bar(self) -> None:
        self.root.update_idletasks()
        req_w = int(getattr(self.bar_frame, "winfo_reqwidth", lambda: 0)() or 0)
        req_h = int(getattr(self.bar_frame, "winfo_reqheight", lambda: 0)() or 0)
        max_w = max(360, self.screen_w - self._sp(32))
        bar_w = min(max_w, max(self._sp(660), req_w + self._sp(180)))
        bar_h = max(self._sp(54), req_h + self._sp(8))
        bx = max(16, (self.screen_w - bar_w) // 2)
        by = max(32, self.screen_h - bar_h - self._sp(64))
        self.root.geometry(f"{bar_w}x{bar_h}+{bx}+{by}")

    def _build_floating_bar(self) -> None:
        if not self._real_ui:
            self._build_compat_floating_bar()
            return
        tk = self.tk
        self.capsule = tk.Canvas(self.root, bg=TRANSPARENT_KEY, bd=0, highlightthickness=0)
        self.capsule.pack(fill="both", expand=True)
        self._input = tk.StringVar(master=self.root)
        self._input.trace_add("write", lambda *_a: self._on_entry_changed())
        self.entry = tk.Entry(
            self.capsule,
            textvariable=self._input,
            bg="#252535",
            fg="#FAFAFF",
            insertbackground="#FFFFFF",
            selectbackground="#6366F1",
            selectforeground="#FFFFFF",
            relief="flat",
            bd=0,
            highlightthickness=0,
            font=("Microsoft YaHei UI", -max(8, int(round(14 * self.dpi_scale)))),
        )
        self.entry.bind("<Return>", self._on_submit_text)
        self.entry.bind("<FocusIn>", self._on_entry_focus_in)
        self.entry.bind("<FocusOut>", self._on_entry_focus_out)
        self._hint = tk.Label(
            self.capsule,
            font=("Microsoft YaHei UI", -max(8, int(round(14 * self.dpi_scale)))),
            bd=0,
            padx=0,
            pady=0,
            anchor="w",
            cursor="xterm",
        )
        self._hint.bind("<Button-1>", lambda _e: self.entry.focus_set())
        self.capsule.bind("<ButtonPress-1>", self._on_canvas_press)
        self.capsule.bind("<B1-Motion>", self._on_canvas_drag)
        self.capsule.bind("<ButtonRelease-1>", self._on_canvas_release)
        self.capsule.bind("<Motion>", self._on_canvas_hover)
        self._surface = self.capsule.create_image(0, 0, anchor="nw")
        self.root.bind("<Escape>", lambda _e: self._handle_action("action", None))
        self.root.bind("<Control-comma>", lambda _e: self._open_settings_dialog())
        self.state_lbl = _TextStub("CONNECTING")
        self.dot_lbl = _TextStub("●")
        self.mic_btn = _TextStub("🎙 Mic ON")
        self.clear_btn = _TextStub("✕")
        self.stop_btn = _TextStub("■ Stop", packed=False)
        self.settings_btn = _TextStub("⚙")

    def _build_compat_floating_bar(self) -> None:
        tk = self.tk
        sp = self._sp
        bar = tk.Frame(self.root, bg="#111622", highlightthickness=1, highlightbackground="#2A3548")
        bar.pack(fill="both", expand=True)
        bar.bind("<ButtonPress-1>", self._on_drag_start)
        bar.bind("<B1-Motion>", self._on_drag_move)
        self.bar_frame = bar

        self.dot_lbl = tk.Label(bar, text="●", fg="#34D399", bg="#111622", font=("Segoe UI", 12, "bold"))
        self.dot_lbl.pack(side="left", padx=(sp(12), sp(4)))
        self.dot_lbl.bind("<ButtonPress-1>", self._on_drag_start)
        self.dot_lbl.bind("<B1-Motion>", self._on_drag_move)

        self.state_lbl = tk.Label(bar, text="LISTENING", fg="#E2E8F0", bg="#111622", font=("Segoe UI", 9, "bold"), width=11, anchor="w")
        self.state_lbl.pack(side="left", padx=(0, sp(6)))
        self.state_lbl.bind("<ButtonPress-1>", self._on_drag_start)
        self.state_lbl.bind("<B1-Motion>", self._on_drag_move)

        # Pack right-side controls outside-in so left-to-right visual order is:
        #   [● LISTENING] [entry] [■ Stop] [🎙 Mic ON] [⚙] [✕]
        self.clear_btn = tk.Button(
            bar,
            text="✕",
            command=self._quit_app,
            bg="#1E293B",
            fg="#FDA4AF",
            activebackground="#334155",
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=sp(8),
        )
        self.clear_btn.pack(side="right", padx=(sp(4), sp(12)), pady=sp(9))

        self.settings_btn = tk.Button(
            bar,
            text="⚙",
            command=self._open_settings_dialog,
            bg="#1E293B",
            fg="#E2E8F0",
            activebackground="#334155",
            relief="flat",
            font=("Segoe UI", 10),
            padx=sp(8),
        )
        self.settings_btn.pack(side="right", padx=(sp(4), sp(2)), pady=sp(9))

        self.mic_btn = tk.Button(
            bar,
            text="🎙 Mic ON",
            command=self._toggle_mic,
            bg="#1D4ED8",
            fg="#FFFFFF",
            activebackground="#2563EB",
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=sp(9),
        )
        self.mic_btn.pack(side="right", padx=(sp(6), sp(2)), pady=sp(9))

        self.stop_btn = tk.Button(
            bar,
            text="■ Stop",
            command=self._on_stop_clicked,
            bg="#EF4444",
            fg="#FFFFFF",
            activebackground="#DC2626",
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=sp(8),
        )

        self.entry = tk.Entry(
            bar,
            bg="#1B2335",
            fg="#F8FAFC",
            insertbackground="#38BDF8",
            relief="flat",
            font=("Segoe UI", 10),
        )
        self.entry.pack(side="left", fill="x", expand=True, padx=sp(6), pady=sp(10), ipady=sp(4))
        self.entry.insert(0, "")
        self.entry.bind("<Return>", self._on_submit_text)
        self.entry.bind("<Escape>", lambda _e: self._on_stop_clicked())

    def _refresh_overlay_platform_mask(self) -> None:
        ov = getattr(self, "overlay_win", None)
        if ov is None:
            return
        if sys.platform == "win32":
            hwnd = ctypes.windll.user32.GetParent(ov.winfo_id()) or ov.winfo_id()  # type: ignore[attr-defined]
            _make_win32_click_through(hwnd)
        elif ov.winfo_id():
            find_all = getattr(self.canvas, "find_all", None)
            bboxes: list[tuple[int, int, int, int]] = []
            if callable(find_all):
                for cid in find_all():
                    bb = self.canvas.bbox(cid)
                    if bb and len(bb) == 4:
                        bboxes.append((int(bb[0]), int(bb[1]), int(bb[2]), int(bb[3])))
            _sync_x11_overlay_shape(int(ov.winfo_id()), bboxes)

    def _build_overlay_window(self) -> None:
        tk = self.tk
        ov = tk.Toplevel(self.root)
        ov.overrideredirect(True)
        ov.attributes("-topmost", True)
        ov.geometry(f"{self.screen_w}x{self.screen_h}+0+0")
        ov.configure(bg=TRANSPARENT_KEY)
        if sys.platform == "win32":
            ov.wm_attributes("-transparentcolor", TRANSPARENT_KEY)
        self.canvas = tk.Canvas(ov, width=self.screen_w, height=self.screen_h, bg=TRANSPARENT_KEY, highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        ov.update_idletasks()
        self.overlay_win = ov
        self._refresh_overlay_platform_mask()
        if callable(getattr(self.root, "after", None)):
            self.root.after(80, self._refresh_overlay_platform_mask)

    def _on_drag_start(self, event: Any) -> None:
        self._drag_origin = (event.x_root - self.root.winfo_x(), event.y_root - self.root.winfo_y())

    def _on_drag_move(self, event: Any) -> None:
        nx = event.x_root - self._drag_origin[0]
        ny = event.y_root - self._drag_origin[1]
        self.root.geometry(f"+{nx}+{ny}")

    def _post_net(self, kind: str, payload: Any) -> bool:
        loop, out_queue = self.net_loop, self.out_queue
        if loop is None or out_queue is None or loop.is_closed():
            return False
        try:
            # Bind to this connection's queue, never to a future connection.
            loop.call_soon_threadsafe(out_queue.put_nowait, (kind, payload))
        except RuntimeError:
            return False
        return True

    def _on_submit_text(self, _event: Any = None) -> None:
        txt = self.entry.get().strip()
        if not txt:
            return
        if self._post_net("json", {"type": "input.text.append", "data": {"text": txt}}):
            self._pending_task_title = txt[:78]
            self.entry.delete(0, "end")
            self._refresh_mac_ui()
        else:
            if getattr(self, "_real_ui", False):
                self._show_bubble("Not sent: backend disconnected. Retry after reconnecting.")
            else:
                self._show_caption("Not sent: backend disconnected. Retry after reconnecting.")

    def _on_stop_clicked(self) -> None:
        self.clear_ink()
        self._post_net("json", {"type": "computer.input.nack", "data": {"scope": "user"}})
        if self._real_ui:
            if self.active_task_title:
                self._record_task(self.active_task_title, "stopped")
            self.task_active = False
            self.active_task_title = None
            self.active_notes = []
            self.stop_btn.packed = False
            self._refresh_mac_ui()

    def _record_task(self, title: str, state: str = "done") -> None:
        title = (title or "Untitled task").strip()[:90]
        self.tasks = [t for t in self.tasks if t.get("title") != title]
        self.tasks.insert(0, {"title": title, "state": state, "age": "just now", "is_active": False})
        self.tasks = self.tasks[:8]

    def _wake_live_event(self) -> None:
        ev = self._live_state_event
        loop = self.net_loop
        if ev is not None and loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(ev.set)
            except Exception:
                pass

    def _apply_status_badge(self, lbl: str) -> None:
        self.status_label = lbl
        self.state_lbl.configure(text=lbl.upper()[:12])
        low = lbl.lower()
        is_work = low in ("working", "action", "thinking", "planning", "search", "tool")
        if is_work:
            dot_col = "#38BDF8"
        elif low in ("offline", "reconnecting"):
            dot_col = "#EF4444"
        elif low in ("paused", "idle"):
            dot_col = "#94A3B8"
        else:
            dot_col = "#34D399"
        self.dot_lbl.configure(fg=dot_col)
        if not self._real_ui:
            if is_work and not self.task_active:
                self.task_active = True
                self.stop_btn.pack(side="right", before=self.entry, padx=(self._sp(4), self._sp(2)), pady=self._sp(9))
            elif not is_work and self.task_active:
                self.task_active = False
                self.stop_btn.pack_forget()
            return
        if low in ("offline", "reconnecting"):
            if low == "offline":
                self.connection_note = "MiniSkydive runtime is offline. Start it or reconnect."
            else:
                self.connection_note = "Reconnecting to MiniSkydive runtime…"
        elif low in ("connected", "listening", "paused", "idle", "initializing", "starting", "live"):
            self.connection_note = None
        if is_work:
            if not self.task_active:
                self.task_active = True
                self.active_task_title = self._pending_task_title or "Working on your request…"
                self.active_notes = []
                self._pending_task_title = None
            self.stop_btn.packed = True
            note = lbl.strip()
            if note and (not self.active_notes or self.active_notes[-1] != note):
                self.active_notes.append(note)
                self.active_notes = self.active_notes[-4:]
        else:
            if self.task_active:
                state = "stopped" if low in ("paused", "offline") else "done"
                if self.active_task_title:
                    self._record_task(self.active_task_title, state)
                self.task_active = False
                self.active_task_title = None
                self.active_notes = []
            self.stop_btn.packed = False
        self._refresh_mac_ui()

    def _apply_live_state(self, on: bool, *, status_hint: str | None = None) -> None:
        self.live_on = bool(on)
        self.mic_btn.configure(text="🎙 Mic ON" if self.live_on else "🔇 Mic OFF")
        if not self._real_ui:
            self.mic_btn.configure(bg="#1D4ED8" if self.live_on else "#334155")
        if status_hint and not self.task_active:
            self._apply_status_badge(status_hint)
        self._wake_live_event()
        if self._real_ui:
            self._refresh_mac_ui()

    def _toggle_mic(self) -> None:
        new_on = not self.live_on
        self._apply_live_state(new_on, status_hint="Listening" if new_on else "Paused")
        self._post_net("json", {"type": "live.start" if new_on else "live.stop", "data": {}})

    def _request_owned_backend_shutdown(self) -> bool:
        if not self.owns_backend:
            return False
        http_base = self._http_base()
        body = json.dumps({"exclude_session": self.session_id}).encode("utf-8")
        req = urllib.request.Request(
            f"{http_base}/v1/shutdown",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with _NO_PROXY_OPENER.open(req, timeout=1.2) as resp:
                return int(getattr(resp, "status", 200)) == 200
        except Exception as exc:
            print(f"[WIN-QUIT] Backend shutdown notice: {exc}", flush=True)
            return False

    def _quit_app(self) -> None:
        self.stop_flag.set()
        self._wake_live_event()
        self._request_owned_backend_shutdown()
        self.root.destroy()

    def _http_base(self) -> str:
        base = self.ws_url.replace("wss://", "https://").replace("ws://", "http://")
        return base.split("/v1/")[0].rstrip("/")

    def _push_settings_to_backend(self, payload: dict[str, Any], device_target: str) -> tuple[bool, str]:
        http_base = self._http_base()
        try:
            req1 = urllib.request.Request(
                f"{http_base}/v1/config",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            _NO_PROXY_OPENER.open(req1, timeout=3.0).read()
            req2 = urllib.request.Request(
                f"{http_base}/v1/device",
                data=json.dumps({"device_target": device_target}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            _NO_PROXY_OPENER.open(req2, timeout=3.0).read()
            return True, ""
        except Exception as exc:
            err_msg = f"Saved locally, but local runtime is offline ({http_base}): {exc}"
            print(f"[WIN-SETTINGS] {err_msg}", flush=True)
            self.ui_queue.put(("status", "Offline"))
            self.ui_queue.put(("say", f"Saved locally — local runtime is offline ({http_base}). Please relaunch MiniSkydive."))
            return False, err_msg

    def _open_settings_dialog(self) -> None:
        tk = self.tk
        http_base = self._http_base()
        cfg_data: dict[str, Any] = {}
        dev_data: dict[str, Any] = {}
        backend_reachable = False
        try:
            with _NO_PROXY_OPENER.open(f"{http_base}/v1/config", timeout=2.0) as r:
                cfg_data = json.loads(r.read())
            with _NO_PROXY_OPENER.open(f"{http_base}/v1/device", timeout=2.0) as r:
                dev_data = json.loads(r.read())
            backend_reachable = True
        except Exception:
            saved_fallback = _load_saved_win_settings()
            cfg_data = {
                "url": saved_fallback.get("url", ""),
                "model": saved_fallback.get("model", ""),
                "llm": {"dialect": saved_fallback.get("dialect", "deepseek")},
                "asr": {"mode": saved_fallback.get("asr_mode", "local")},
            }
            dev_data = {"configured_target": saved_fallback.get("device_target", "windows")}

        sp = self._sp
        win = tk.Toplevel(self.root)
        win.title("MiniSkydive Settings")
        win.configure(bg="#111622")
        win.attributes("-topmost", True)
        if callable(getattr(win, "resizable", None)):
            win.resizable(True, True)

        def add_field(label_txt: str, initial: str, *, secret: bool = False) -> Any:
            tk.Label(win, text=label_txt, fg="#94A3B8", bg="#111622", font=("Segoe UI", 9, "bold"), anchor="w").pack(fill="x", padx=sp(18), pady=(sp(10), sp(2)))
            ent = tk.Entry(win, bg="#1B2335", fg="#F8FAFC", insertbackground="#38BDF8", relief="flat", font=("Segoe UI", 10), show="•" if secret else "")
            ent.pack(fill="x", padx=sp(18), ipady=sp(4))
            if initial:
                ent.insert(0, initial)
            return ent

        llm_sec = cfg_data.get("llm") or {}
        asr_sec = cfg_data.get("asr") or {}
        dialect_var = tk.StringVar(value=str(llm_sec.get("dialect") or "deepseek"))
        tk.Label(win, text="Protocol / API Mode", fg="#94A3B8", bg="#111622", font=("Segoe UI", 9, "bold"), anchor="w").pack(fill="x", padx=sp(18), pady=(sp(10), sp(2)))
        dial_row = tk.Frame(win, bg="#111622")
        dial_row.pack(fill="x", padx=sp(18))

        _known_default_urls = {
            "",
            "http://127.0.0.1:8000/v1",
            "wss://api.openai.com/v1/realtime",
            "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent",
        }
        _known_default_models = {"", "your-vision-model", "gpt-4o-realtime-preview", "gemini-2.0-flash-live-001"}

        url_e: Any = None
        mod_e: Any = None

        def _on_dialect_selected() -> None:
            if url_e is None or mod_e is None:
                return
            sel = dialect_var.get()
            cur_u = url_e.get().strip()
            cur_m = mod_e.get().strip()
            if sel == "openai_realtime":
                if cur_u in _known_default_urls:
                    url_e.delete(0, "end")
                    url_e.insert(0, "wss://api.openai.com/v1/realtime")
                if cur_m in _known_default_models:
                    mod_e.delete(0, "end")
                    mod_e.insert(0, "gpt-4o-realtime-preview")
            elif sel == "gemini_live":
                if cur_u in _known_default_urls:
                    url_e.delete(0, "end")
                    url_e.insert(0, "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent")
                if cur_m in _known_default_models:
                    mod_e.delete(0, "end")
                    mod_e.insert(0, "gemini-2.0-flash-live-001")
            else:
                if cur_u in _known_default_urls:
                    url_e.delete(0, "end")
                    url_e.insert(0, "http://127.0.0.1:8000/v1")

        tk.Radiobutton(dial_row, text="HTTP VLM", variable=dialect_var, value="deepseek", command=_on_dialect_selected, bg="#111622", fg="#F8FAFC", selectcolor="#1E293B").pack(side="left")
        tk.Radiobutton(dial_row, text="OpenAI Realtime", variable=dialect_var, value="openai_realtime", command=_on_dialect_selected, bg="#111622", fg="#F8FAFC", selectcolor="#1E293B").pack(side="left", padx=sp(10))
        tk.Radiobutton(dial_row, text="Gemini Live", variable=dialect_var, value="gemini_live", command=_on_dialect_selected, bg="#111622", fg="#F8FAFC", selectcolor="#1E293B").pack(side="left")

        url_e = add_field("Vision LLM Base URL / Realtime WS URL", str(llm_sec.get("base_url") or cfg_data.get("url") or "http://127.0.0.1:8000/v1"))
        mod_e = add_field("Vision / Realtime Model ID", str(llm_sec.get("model") or cfg_data.get("model") or ""))
        key_e = add_field("Vision LLM API Key (leave blank to keep existing)", "", secret=True)
        asr_mode_var = tk.StringVar(value=str(asr_sec.get("mode") or "local"))
        tk.Label(win, text="Speech Recognition (ASR)", fg="#94A3B8", bg="#111622", font=("Segoe UI", 9, "bold"), anchor="w").pack(fill="x", padx=18, pady=(10, 2))
        asr_row = tk.Frame(win, bg="#111622")
        asr_row.pack(fill="x", padx=18)
        tk.Radiobutton(asr_row, text="Local", variable=asr_mode_var, value="local", bg="#111622", fg="#F8FAFC", selectcolor="#1E293B").pack(side="left")
        tk.Radiobutton(asr_row, text="Remote ASR API", variable=asr_mode_var, value="http", bg="#111622", fg="#F8FAFC", selectcolor="#1E293B").pack(side="left", padx=12)
        asr_key_e = add_field("Remote ASR API Key (optional)", "", secret=True)

        tgt_var = tk.StringVar(value="android" if dev_data.get("configured_target") == "android" else "windows")
        tk.Label(win, text="Control Target", fg="#94A3B8", bg="#111622", font=("Segoe UI", 9, "bold"), anchor="w").pack(fill="x", padx=18, pady=(10, 2))
        tgt_row = tk.Frame(win, bg="#111622")
        tgt_row.pack(fill="x", padx=18)
        tk.Radiobutton(tgt_row, text="🪟 Windows Desktop", variable=tgt_var, value="windows", bg="#111622", fg="#F8FAFC", selectcolor="#1E293B").pack(side="left")
        tk.Radiobutton(tgt_row, text="📱 Android Phone (ADB)", variable=tgt_var, value="android", bg="#111622", fg="#F8FAFC", selectcolor="#1E293B").pack(side="left", padx=12)

        vcur_var = tk.StringVar(value="1" if self.virtual_cursor_enabled else "0")
        vcur_row = tk.Frame(win, bg="#111622")
        vcur_row.pack(fill="x", padx=sp(18), pady=(sp(6), 0))
        tk.Radiobutton(vcur_row, text="↖ Virtual AI Cursor ON", variable=vcur_var, value="1", bg="#111622", fg="#38BDF8", selectcolor="#1E293B").pack(side="left")
        tk.Radiobutton(vcur_row, text="Virtual Cursor OFF", variable=vcur_var, value="0", bg="#111622", fg="#94A3B8", selectcolor="#1E293B").pack(side="left", padx=12)

        cap_sec = cfg_data.get("capture") if isinstance(cfg_data.get("capture"), dict) else {}
        cap_edge_e = add_field(
            "Capture max edge (640-3840)",
            str(cap_sec.get("max_edge") if cap_sec.get("max_edge") is not None else self.max_edge),
        )
        cap_quality_e = add_field(
            "Capture JPEG quality (30-95)",
            str(cap_sec.get("jpeg_quality") if cap_sec.get("jpeg_quality") is not None else self.jpeg_quality),
        )

        status_notice_lbl = tk.Label(
            win,
            text="" if backend_reachable else f"⚠ Local runtime is offline ({http_base}). Settings will be saved locally until backend starts.",
            fg="#FCA5A5",
            bg="#111622",
            font=("Segoe UI", 8, "bold"),
            anchor="w",
            justify="left",
            wraplength=sp(460),
        )
        status_notice_lbl.pack(fill="x", padx=sp(18), pady=(sp(8), 0))

        btn_row = tk.Frame(win, bg="#111622")
        btn_row.pack(fill="x", padx=sp(18), pady=sp(14))

        def save_all() -> None:
            clean_url = _clean_ascii_field(url_e.get())
            clean_model = _clean_ascii_field(mod_e.get())
            clean_key = _clean_ascii_field(key_e.get())
            clean_asr_key = _clean_ascii_field(asr_key_e.get())
            self.virtual_cursor_enabled = vcur_var.get() == "1"
            if not self.virtual_cursor_enabled:
                self._clear_virtual_cursor()
            cap_payload: dict[str, Any] = {}
            edge_txt = str(cap_edge_e.get()).strip()
            quality_txt = str(cap_quality_e.get()).strip()
            try:
                if edge_txt:
                    cap_payload["max_edge"] = int(edge_txt)
                if quality_txt:
                    cap_payload["jpeg_quality"] = int(quality_txt)
            except ValueError:
                status_notice_lbl.configure(text="⚠ Capture values must be integers: max edge 640-3840, JPEG quality 30-95.")
                return
            payload: dict[str, Any] = {
                "dialect": dialect_var.get(),
                "url": clean_url,
                "model": clean_model,
                "virtual_cursor": self.virtual_cursor_enabled,
                "asr": {"mode": asr_mode_var.get()},
            }
            if clean_key:
                payload["token"] = clean_key
            if clean_asr_key:
                payload["asr"]["api_key"] = clean_asr_key
            if cap_payload:
                payload["capture"] = cap_payload
            persist_rec: dict[str, Any] = {
                "dialect": dialect_var.get(),
                "url": clean_url,
                "model": clean_model,
                "asr_mode": asr_mode_var.get(),
                "device_target": tgt_var.get(),
                "virtual_cursor": self.virtual_cursor_enabled,
            }
            if clean_key:
                persist_rec["token"] = clean_key
            if clean_asr_key:
                persist_rec["asr_api_key"] = clean_asr_key
            if "max_edge" in cap_payload:
                persist_rec["capture_max_edge"] = cap_payload["max_edge"]
            if "jpeg_quality" in cap_payload:
                persist_rec["capture_jpeg_quality"] = cap_payload["jpeg_quality"]
            _save_win_settings(persist_rec)
            ok, err_msg = self._push_settings_to_backend(payload, tgt_var.get())
            if ok:
                self._sync_runtime_config_from_backend()
                win.destroy()
            else:
                status_notice_lbl.configure(text=f"⚠ {err_msg}")

        def _restart_as_admin() -> None:
            if relaunch_windows_as_admin():
                win.destroy()
                self._quit_app()
            else:
                status_notice_lbl.configure(text="⚠ UAC elevation was cancelled or unavailable.")

        tk.Button(btn_row, text="Open Web Mirror", command=lambda: webbrowser.open(f"{http_base}/console"), bg="#1E293B", fg="#E2E8F0", relief="flat", padx=sp(10), pady=sp(5)).pack(side="left")
        if sys.platform == "win32" and not is_windows_admin_or_high_integrity():
            tk.Button(btn_row, text="🛡 Restart as Admin", command=_restart_as_admin, bg="#334155", fg="#FDE047", relief="flat", padx=sp(10), pady=sp(5)).pack(side="left", padx=(sp(8), 0))
        tk.Button(btn_row, text="Save & Apply", command=save_all, bg="#0284C7", fg="#FFFFFF", relief="flat", font=("Segoe UI", 9, "bold"), padx=sp(14), pady=sp(5)).pack(side="right")
        tk.Button(btn_row, text="Close", command=win.destroy, bg="#1E293B", fg="#CBD5E1", relief="flat", padx=sp(10), pady=sp(5)).pack(side="right", padx=(0, sp(8)))

        # Auto-fit dialog height/width after packing so High-DPI (125%–200%) never clips bottom buttons
        win.update_idletasks()
        req_w = int(getattr(win, "winfo_reqwidth", lambda: 0)() or 0)
        req_h = int(getattr(win, "winfo_reqheight", lambda: 0)() or 0)
        dlg_w = min(max(380, self.screen_w - sp(40)), max(sp(520), req_w + sp(24)))
        dlg_h = min(max(360, self.screen_h - sp(40)), max(sp(440), req_h + sp(20)))
        dx = max(20, (self.screen_w - dlg_w) // 2)
        dy = max(20, (self.screen_h - dlg_h) // 2)
        win.geometry(f"{dlg_w}x{dlg_h}+{dx}+{dy}")
        if callable(getattr(win, "minsize", None)):
            win.minsize(min(dlg_w, sp(480)), min(dlg_h, req_h + sp(12) if req_h else dlg_h))
        if callable(getattr(win, "lift", None)):
            win.lift()

    def clear_ink(self) -> None:
        self.canvas.delete("all")
        self._ink_items.clear()
        self._caption_ids.clear()
        self._caption_expiry = 0.0
        self._cursor_item_ids.clear()
        self._cursor_expiry = 0.0

    def _clear_virtual_cursor(self) -> None:
        if self._cursor_item_ids:
            old_set = set(self._cursor_item_ids)
            for cid in self._cursor_item_ids:
                self.canvas.delete(cid)
            self._ink_items = [(ids, exp) for ids, exp in self._ink_items if not old_set.intersection(ids)]
            self._cursor_item_ids.clear()
        self._cursor_expiry = 0.0

    def _move_virtual_cursor(self, px: int, py: int, verb: str = "move") -> None:
        if not self.virtual_cursor_enabled:
            return
        tx = float(max(0, min(self.screen_w - 1, int(px))))
        ty = float(max(0, min(self.screen_h - 1, int(py))))
        self._cursor_target = (tx, ty)
        self._cursor_verb = verb
        self._cursor_expiry = time.monotonic() + 3.2
        self._render_virtual_cursor_step()

    def _render_virtual_cursor_step(self) -> None:
        if not self.virtual_cursor_enabled or self._cursor_expiry <= 0.0:
            return
        cx, cy = self._cursor_pos
        tx, ty = self._cursor_target
        nx = cx + (tx - cx) * 0.45
        ny = cy + (ty - cy) * 0.45
        if abs(tx - nx) < 1.0 and abs(ty - ny) < 1.0:
            nx, ny = tx, ty
        self._cursor_pos = (nx, ny)
        ix, iy = int(round(nx)), int(round(ny))

        if self._cursor_item_ids:
            old_set = set(self._cursor_item_ids)
            for cid in self._cursor_item_ids:
                self.canvas.delete(cid)
            self._ink_items = [(ids, exp) for ids, exp in self._ink_items if not old_set.intersection(ids)]
            self._cursor_item_ids.clear()

        is_click = self._cursor_verb in ("click", "double_click", "right_click", "drag")
        col = "#22D3EE" if is_click else "#38BDF8"
        # Vector pointer chevron + shaft using `create_line` + `"AI"` callout badge
        l1 = self.canvas.create_line(ix, iy, ix + 5, iy + 16, fill=col, width=3)
        l2 = self.canvas.create_line(ix, iy, ix + 15, iy + 6, fill=col, width=3)
        l3 = self.canvas.create_line(ix, iy, ix + 13, iy + 13, fill=col, width=2)
        tid = self.canvas.create_text(ix + 16, iy + 14, text="AI", fill="#FFFFFF", font=("Segoe UI", 8, "bold"), anchor="nw")
        bbox = self.canvas.bbox(tid) or (ix + 16, iy + 14, ix + 34, iy + 28)
        rid = self.canvas.create_rectangle(
            bbox[0] - 5, bbox[1] - 2, bbox[2] + 5, bbox[3] + 2,
            fill="#0284C7" if not is_click else "#0EA5E9",
            outline=col,
            width=1,
        )
        self.canvas.tag_lower(rid, tid)
        ids = [l1, l2, l3, rid, tid]
        self._cursor_item_ids = ids
        self._ink_items.append((ids, self._cursor_expiry))

    def _show_caption(self, text: str, ttl_ms: int = 6500) -> None:
        for cid in self._caption_ids:
            self.canvas.delete(cid)
        self._caption_ids.clear()
        if not text.strip():
            return
        cx = self.screen_w // 2
        cy = self.screen_h - 148
        tid = self.canvas.create_text(
            cx,
            cy,
            text=text.strip(),
            fill="#F8FAFC",
            font=("Segoe UI", 13, "bold"),
            width=min(760, self.screen_w - 120),
            justify="center",
        )
        bbox = self.canvas.bbox(tid) or (cx - 160, cy - 20, cx + 160, cy + 20)
        pad_x, pad_y = 20, 11
        rid = self.canvas.create_rectangle(
            bbox[0] - pad_x,
            bbox[1] - pad_y,
            bbox[2] + pad_x,
            bbox[3] + pad_y,
            fill="#0F172A",
            outline="#38BDF8",
            width=1,
        )
        self.canvas.tag_lower(rid, tid)
        self._caption_ids = [rid, tid]
        self._caption_expiry = time.monotonic() + max(2.0, min(20.0, ttl_ms / 1000.0))

    def _apply_ink(self, data: dict[str, Any]) -> None:
        shape = str(data.get("shape", "")).lower()
        if shape == "clear":
            self.clear_ink()
            return
        params = data.get("params") or {}
        raw_ttl = int(data.get("ttl_ms") or 10_000)
        eff_ttl_s = min(20.0, max(2.0, (raw_ttl if raw_ttl > 0 else 10_000) / 1000.0))
        expiry = time.monotonic() + eff_ttl_s

        if shape == "caption":
            self._show_caption(str(params.get("text", "")), int(eff_ttl_s * 1000))
            return

        color = _resolve_hex_color(data.get("color"), "#FFB547" if shape == "marker" else "#FF685C")
        fw = float(params.get("frame_w") or self.screen_w)
        fh = float(params.get("frame_h") or self.screen_h)

        if shape == "label":
            txt = str(params.get("text", "")).strip()
            if not txt:
                return
            nx = params.get("nx")
            ny = params.get("ny")
            if nx is not None and ny is not None:
                lx, ly = int(float(nx) * self.screen_w), int(float(ny) * self.screen_h)
            else:
                lx = int(float(params.get("x", 0)) / max(1.0, fw) * self.screen_w)
                ly = int(float(params.get("y", 0)) / max(1.0, fh) * self.screen_h)
            tid = self.canvas.create_text(lx, ly, text=txt, fill="#FFFFFF", font=("Segoe UI", 12, "bold"), anchor="nw")
            bbox = self.canvas.bbox(tid) or (lx, ly, lx + 80, ly + 24)
            rid = self.canvas.create_rectangle(
                bbox[0] - 10, bbox[1] - 5, bbox[2] + 10, bbox[3] + 5, fill="#111827", outline=color, width=2
            )
            self.canvas.tag_lower(rid, tid)
            self._extend_and_record([rid, tid], expiry)
            return

        npts = params.get("norm_points") or []
        pts: list[int] = []
        if npts:
            for pair in npts:
                if len(pair) >= 2:
                    pts.extend((int(float(pair[0]) * self.screen_w), int(float(pair[1]) * self.screen_h)))
        else:
            for pair in params.get("points") or []:
                if len(pair) >= 2:
                    pts.extend((
                        int(float(pair[0]) / max(1.0, fw) * self.screen_w),
                        int(float(pair[1]) / max(1.0, fh) * self.screen_h),
                    ))
        if len(pts) >= 4:
            width = max(2, int(round(float(params.get("width") or (22 if shape == "marker" else 5)))))
            lid = self.canvas.create_line(*pts, fill=color, width=width, capstyle="round", joinstyle="round", smooth=True)
            self._extend_and_record([lid], expiry)

    def _extend_and_record(self, ids: list[int], expiry: float) -> None:
        self._ink_items = [(old_ids, max(old_exp, expiry)) for old_ids, old_exp in self._ink_items]
        self._ink_items.append((ids, expiry))

    def _show_ripple(self, px: int, py: int) -> None:
        r = 18
        oid = self.canvas.create_oval(px - r, py - r, px + r, py + r, outline="#22D3EE", width=2)
        self._ink_items.append(([oid], time.monotonic() + 0.45))

    # ------------------------------------------------------------------
    # macOS-style interaction handling
    # ------------------------------------------------------------------
    def _show_bubble(self, text: str, *, is_transcript: bool = False) -> None:
        text = (text or "").strip()
        if not text:
            return
        self.bubble = {"text": text, "is_transcript": bool(is_transcript)}
        self._refresh_mac_ui()

    def _toggle_drawer(self, name: str) -> None:
        self.drawer = "none" if self.drawer == name else name
        if self.drawer == "api":
            self._populate_api_values()
            self._api_banner = ""
        self._refresh_mac_ui()

    def _populate_api_values(self) -> None:
        saved = _load_saved_win_settings()
        self._api_values = {
            "llm_url": str(saved.get("url", "")),
            "llm_model": str(saved.get("model", "")),
            "llm_key": str(saved.get("token", "")),
            "has_llm_key": bool(saved.get("token")),
            "asr_url": str(saved.get("asr_url", "")),
            "asr_model": str(saved.get("asr_model", "")),
            "asr_key": str(saved.get("asr_api_key", "")),
            "has_asr_key": bool(saved.get("asr_api_key")),
        }
        self._api_asr_mode = str(saved.get("asr_mode") or "local")
        for key, var in self._api_entry_vars.items():
            val = self._api_values.get(key, "")
            if key.endswith("_key") and not val:
                val = ""
            try:
                var.set(str(val))
            except Exception:
                pass

    def _save_api_drawer(self) -> None:
        self._on_api_entry_blur()
        for key, var in self._api_entry_vars.items():
            try:
                self._api_values[key] = var.get()
            except Exception:
                pass
        saved = _load_saved_win_settings()
        dialect = str(saved.get("dialect") or "deepseek")
        payload: dict[str, Any] = {"dialect": dialect}
        url = _clean_ascii_field(str(self._api_values.get("llm_url", "")).strip())
        model = _clean_ascii_field(str(self._api_values.get("llm_model", "")).strip())
        token = _clean_ascii_field(str(self._api_values.get("llm_key", "")).strip())
        if url:
            payload["url"] = url
        if model:
            payload["model"] = model
        if token:
            payload["token"] = token
        asr_key = _clean_ascii_field(str(self._api_values.get("asr_key", "")).strip())
        asr_payload: dict[str, Any] = {"mode": self._api_asr_mode}
        if asr_key:
            asr_payload["api_key"] = asr_key
        payload["asr"] = asr_payload
        local_payload = dict(saved)
        local_payload.update({
            "dialect": dialect,
            "url": url or saved.get("url", ""),
            "model": model or saved.get("model", ""),
            "asr_mode": self._api_asr_mode,
        })
        if token:
            local_payload["token"] = token
        if asr_key:
            local_payload["asr_api_key"] = asr_key
        _save_win_settings(local_payload)
        self._api_saving = True
        self._api_banner = ""
        self._refresh_mac_ui()
        ok, err = self._push_settings_to_backend(payload, "windows")
        self._api_saving = False
        self._api_banner = "Saved & applied" if ok else "Saved locally (runtime offline)"
        self._refresh_mac_ui()

    def _open_history_window(self) -> None:
        tk = self.tk
        win = tk.Toplevel(self.root)
        win.title("MiniSkydive History")
        win.configure(bg="#111622" if self._theme != "light" else "#F7F7FB")
        win.attributes("-topmost", True)
        win.geometry(f"{self._sp(540)}x{self._sp(430)}")
        dark = self._theme != "light"
        fg = "#FAFAFF" if dark else "#1C1C22"
        sub = "#9C9DB2" if dark else "#6E6E80"
        bg = "#14141F" if dark else "#F7F7FB"
        tk.Label(win, text="Session Runs", bg=bg, fg=fg, font=("Segoe UI", 18, "bold"), anchor="w").pack(fill="x", padx=22, pady=(20, 4))
        tk.Label(win, text=f"{len(self.tasks)} recorded · answers & run history", bg=bg, fg=sub, font=("Segoe UI", 10), anchor="w").pack(fill="x", padx=22, pady=(0, 12))
        body = tk.Frame(win, bg=bg)
        body.pack(fill="both", expand=True, padx=22)
        if not self.tasks:
            tk.Label(body, text="No runs yet — speak or type in the floating bar to get started.", bg=bg, fg=sub, font=("Microsoft YaHei UI", 11), anchor="w", justify="left").pack(fill="x", pady=28)
        for t in self.tasks:
            row = tk.Frame(body, bg=bg)
            row.pack(fill="x", pady=5)
            state_s = str(t.get("state", "done"))
            dot = "#34D399" if state_s == "done" else "#FB7185"
            tk.Label(row, text="●", bg=bg, fg=dot, font=("Segoe UI", 11)).pack(side="left")
            tk.Label(row, text=str(t.get("title", "")), bg=bg, fg=fg, font=("Microsoft YaHei UI", 11), anchor="w").pack(side="left", padx=8)
            tk.Label(row, text=state_s.upper(), bg=bg, fg=sub, font=("Consolas", 8, "bold")).pack(side="right")
        foot = tk.Frame(win, bg=bg)
        foot.pack(fill="x", padx=22, pady=14)
        tk.Button(foot, text="Clear Finished", command=self._clear_finished_history, bg="#242536" if dark else "#E7E7F2", fg=fg, relief="flat", padx=12, pady=5).pack(side="left")
        tk.Button(foot, text="Close", command=win.destroy, bg="#6366F1", fg="#FFFFFF", relief="flat", padx=14, pady=5).pack(side="right")

    def _clear_finished_history(self) -> None:
        self.tasks = []
        self._refresh_mac_ui()

    def _handle_action(self, action: str, payload: Any) -> None:
        if action == "live":
            self._toggle_mic()
        elif action == "action":
            if self.task_active or getattr(getattr(self, "_layout", None), "action_kind", "") == "stop":
                self._on_stop_clicked()
            else:
                self._on_submit_text()
        elif action == "drawer_ink":
            self._toggle_drawer("ink")
        elif action == "drawer_api":
            self._toggle_drawer("api")
        elif action == "drawer_activity":
            self._toggle_drawer("activity")
        elif action == "settings" or action == "drawer_settings":
            self._open_settings_dialog()
        elif action == "drawer_close":
            self.drawer = "none"
            self._refresh_mac_ui()
        elif action == "bubble_close":
            self.bubble = None
            self._refresh_mac_ui()
        elif action == "reconnect":
            self.connection_note = "Reconnecting to MiniSkydive runtime…"
            self._apply_status_badge("Reconnecting")
            self._wake_live_event()
            self._refresh_mac_ui()
        elif action == "toggle_draw":
            self._draw_mode_active = not self._draw_mode_active
            self._refresh_mac_ui()
        elif action == "toggle_captions":
            self._route_captions = not self._route_captions
            self._refresh_mac_ui()
        elif action == "clear_ink":
            self.clear_ink()
            self._refresh_mac_ui()
        elif action == "ink_tool":
            self._ink_tool = str(payload or "pen")
            self._refresh_mac_ui()
        elif action == "ink_color":
            self._ink_color = str(payload or "coral")
            self._refresh_mac_ui()
        elif action == "api_save":
            self._save_api_drawer()
        elif action == "history":
            self._open_history_window()
        elif action == "quit":
            self._quit_app()
        elif action.startswith("asr_mode:"):
            self._api_asr_mode = action.split(":", 1)[1]
            self._api_banner = ""
            self._refresh_mac_ui()

    def _hit_at(self, lx: float, ly: float) -> tuple[str, Any] | None:
        for x0, y0, x1, y1, action, payload in reversed(self._hit_regions):
            if x0 <= lx <= x1 and y0 <= ly <= y1:
                return action, payload
        return None

    def _on_entry_changed(self) -> None:
        val = ""
        try:
            val = self._input.get()
        except Exception:
            pass
        if val != self._last_draft:
            self._last_draft = val
            if getattr(self, "_real_ui", False):
                self._refresh_mac_ui(force_layout=False)

    def _on_entry_focus_in(self, _event: Any = None) -> None:
        if not self._entry_focused:
            self._entry_focused = True
            if getattr(self, "_real_ui", False):
                self._refresh_mac_ui(force_layout=False)

    def _on_entry_focus_out(self, _event: Any = None) -> None:
        if self._entry_focused:
            self._entry_focused = False
            if getattr(self, "_real_ui", False):
                self._refresh_mac_ui(force_layout=False)

    def _on_canvas_hover(self, event: Any) -> None:
        lx = event.x / max(self.dpi_scale, 0.01)
        ly = event.y / max(self.dpi_scale, 0.01)
        hit = self._hit_at(lx, ly)
        act = hit[0] if hit else None
        if act != self._hover_action:
            self._hover_action = act
            if act == "entry":
                self.capsule.configure(cursor="xterm")
            elif act:
                self.capsule.configure(cursor="hand2")
            else:
                self.capsule.configure(cursor="")

    def _on_canvas_press(self, event: Any) -> None:
        lx = event.x / max(self.dpi_scale, 0.01)
        ly = event.y / max(self.dpi_scale, 0.01)
        hit = self._hit_at(lx, ly)
        self._pressed_hit = hit
        if hit and hit[0] == "entry":
            key = hit[1]
            if isinstance(key, str) and key in self._api_entries:
                self._api_entries[key].focus_set()
            else:
                self._entry_focused = True
                self._refresh_mac_ui(force_layout=False)
                self.root.update_idletasks()
                self.entry.focus_set()
            self._pressed_hit = None
            return
        if hit is not None:
            return
        # Start dragging the floating panel from empty capsule/card background.
        self._drag_window_origin = (event.x_root - self.root.winfo_x(), event.y_root - self.root.winfo_y())
        self._pressed_hit = None

    def _on_canvas_drag(self, event: Any) -> None:
        if not hasattr(self, "_drag_window_origin"):
            return
        # Only drag if the press did not hit an interactive control.
        if self._pressed_hit is not None:
            return
        ox, oy = self._drag_window_origin
        nx = event.x_root - ox
        ny = event.y_root - oy
        self.root.geometry(f"+{int(nx)}+{int(ny)}")
        self._panel_x = int(nx)
        Hp = int(round((self._layout.height if self._layout else 82.0) * self.dpi_scale))
        self._panel_bottom = int(ny) + Hp

    def _on_canvas_release(self, event: Any) -> None:
        hit = self._pressed_hit
        self._pressed_hit = None
        if hit is not None:
            self._handle_action(hit[0], hit[1])
            return
        # Refresh geometry/backdrop after a drag.
        if getattr(self, "_real_ui", False):
            try:
                self.root.update_idletasks()
                self._panel_x = self.root.winfo_x()
                self._panel_bottom = self.root.winfo_y() + self.root.winfo_height()
            except Exception:
                pass
            self._refresh_mac_ui()

    def _ui_tick(self) -> None:
        now = time.monotonic()
        # Drain incoming events from network thread
        while True:
            try:
                kind, payload = self.ui_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "status":
                self._apply_status_badge(str(payload))
            elif kind == "live_state":
                if isinstance(payload, dict):
                    self._apply_live_state(bool(payload.get("on", False)), status_hint=payload.get("status_hint"))
                else:
                    self._apply_live_state(bool(payload), status_hint="Listening" if payload else "Paused")
            elif kind == "ink":
                self._apply_ink(payload)
            elif kind == "say":
                txt = str(payload)
                if self._real_ui:
                    self._show_bubble(txt, is_transcript=txt.startswith("🎙 "))
                else:
                    self._show_caption(txt, 7000)
            elif kind == "ripple":
                self._show_ripple(int(payload[0]), int(payload[1]))
            elif kind == "cursor":
                self._move_virtual_cursor(int(payload[0]), int(payload[1]), str(payload[2]))

        # Auto-expire on-screen drawings, virtual cursor & captions
        if self._ink_items:
            keep: list[tuple[list[int], float]] = []
            cursor_set = set(self._cursor_item_ids)
            for ids, exp in self._ink_items:
                if now >= exp:
                    for cid in ids:
                        self.canvas.delete(cid)
                    if cursor_set and cursor_set.intersection(ids):
                        self._cursor_item_ids.clear()
                        self._cursor_expiry = 0.0
                else:
                    keep.append((ids, exp))
            self._ink_items = keep

        if self._cursor_item_ids and now < self._cursor_expiry:
            cx, cy = self._cursor_pos
            tx, ty = self._cursor_target
            if abs(tx - cx) >= 1.0 or abs(ty - cy) >= 1.0:
                self._render_virtual_cursor_step()
        elif self._cursor_item_ids and now >= self._cursor_expiry:
            self._clear_virtual_cursor()

        if self._caption_ids and now >= self._caption_expiry:
            for cid in self._caption_ids:
                self.canvas.delete(cid)
            self._caption_ids.clear()

        if self._real_ui and hasattr(self, "capsule"):
            # Refresh the blurred backdrop periodically while the panel moves/changes.
            if self._edge_overlay is not None:
                try:
                    self._edge_overlay.refresh_frost(now)
                except Exception:
                    self._edge_overlay._remove_frost()
            # Gently animate waveform/waiting states without flooding Tk.
            active_anim = self.live_on or self.task_active
            if active_anim and (now - self._last_anim_render) >= 0.14:
                self._last_anim_render = now
                self._anim_t += 0.14
                self._refresh_mac_ui(force_layout=False)

        if sys.platform != "win32":
            self._refresh_overlay_platform_mask()

        if not self.stop_flag.is_set():
            self.root.after(40, self._ui_tick)

    def _hydrate_saved_settings_to_backend(self) -> None:
        saved = _load_saved_win_settings()
        if not saved:
            return
        http_base = self._http_base()
        cfg_payload: dict[str, Any] = {}
        if saved.get("dialect"):
            cfg_payload["dialect"] = str(saved["dialect"])
        if saved.get("url"):
            cfg_payload["url"] = _clean_ascii_field(str(saved["url"]))
        if saved.get("model"):
            cfg_payload["model"] = _clean_ascii_field(str(saved["model"]))
        if saved.get("token"):
            cfg_payload["token"] = _clean_ascii_field(str(saved["token"]))
        if "virtual_cursor" in saved:
            cfg_payload["virtual_cursor"] = bool(saved["virtual_cursor"])
        asr_sec: dict[str, Any] = {}
        if saved.get("asr_mode"):
            asr_sec["mode"] = str(saved["asr_mode"])
        if saved.get("asr_api_key"):
            asr_sec["api_key"] = _clean_ascii_field(str(saved["asr_api_key"]))
        if asr_sec:
            cfg_payload["asr"] = asr_sec
        cap_sec: dict[str, Any] = {}
        if saved.get("capture_max_edge") is not None:
            cap_sec["max_edge"] = saved["capture_max_edge"]
        if saved.get("capture_jpeg_quality") is not None:
            cap_sec["jpeg_quality"] = saved["capture_jpeg_quality"]
        if cap_sec:
            cfg_payload["capture"] = cap_sec
        try:
            if cfg_payload:
                req1 = urllib.request.Request(
                    f"{http_base}/v1/config",
                    data=json.dumps(cfg_payload).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                _NO_PROXY_OPENER.open(req1, timeout=3.0).read()
            if saved.get("device_target"):
                req2 = urllib.request.Request(
                    f"{http_base}/v1/device",
                    data=json.dumps({"device_target": str(saved["device_target"])}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                _NO_PROXY_OPENER.open(req2, timeout=3.0).read()
        except Exception as exc:
            print(f"[WIN-SETTINGS] Startup hydrate warning: {exc}", flush=True)

    def _sync_runtime_config_from_backend(self) -> None:
        """Apply `/v1/config` runtime settings (`virtual_cursor`, `capture.max_edge` / `capture.jpeg_quality`)."""
        http_base = self._http_base()
        try:
            with _NO_PROXY_OPENER.open(f"{http_base}/v1/config", timeout=2.0) as r:
                cfg = json.loads(r.read())
        except Exception as exc:
            print(f"[WIN-CONFIG] config sync skipped: {exc}", flush=True)
            return
        if not isinstance(cfg, dict):
            return
        if isinstance(cfg.get("virtual_cursor"), bool):
            self.virtual_cursor_enabled = bool(cfg["virtual_cursor"])
        cap = cfg.get("capture")
        if not isinstance(cap, dict):
            return
        try:
            if cap.get("max_edge") is not None:
                self.max_edge = max(640, min(3840, int(cap["max_edge"])))
        except (TypeError, ValueError):
            pass
        try:
            if cap.get("jpeg_quality") is not None:
                self.jpeg_quality = max(30, min(95, int(cap["jpeg_quality"])))
        except (TypeError, ValueError):
            pass

    async def _network_main(self) -> None:
        import websockets

        _ensure_loopback_no_proxy()
        self.net_loop = asyncio.get_running_loop()
        self._live_state_event = asyncio.Event()
        seq = 0
        t0 = time.monotonic()

        while not self.stop_flag.is_set():
            try:
                await asyncio.to_thread(self._hydrate_saved_settings_to_backend)
                await asyncio.to_thread(self._sync_runtime_config_from_backend)
                async with websockets.connect(self.ws_url, max_size=24 * 1024 * 1024) as ws:
                    self.ui_queue.put(("status", "Listening" if self.live_on else "Paused"))
                    await ws.send(json.dumps({
                        "type": "session.create",
                        "id": "win_init",
                        "ts": 0.0,
                        "data": {
                            "client": "MiniSkydive-Windows/0.1",
                            "mode": "drive",
                            "modes": ["drive", "dry-run"],
                            "drive_consent": True,
                            "live": bool(self.live_on),
                            "capabilities": ["fresh_frame", "virtual_cursor"],
                            "displays": [{
                                "id": 1,
                                "width_pt": self.screen_w,
                                "height_pt": self.screen_h,
                                "scale": 1.0,
                                "origin": [0, 0],
                            }],
                        },
                    }))
                    if self.live_on:
                        await ws.send(json.dumps({"type": "live.start", "id": "win_live", "ts": 0.0, "data": {}}))
                    else:
                        await ws.send(json.dumps({"type": "live.stop", "id": "win_live_stop", "ts": 0.0, "data": {}}))
                    # Keep pending input scoped to this socket.
                    out_queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
                    self.out_queue = out_queue

                    latest_sent_frame: dict[str, ScreenFrame | None] = {"frame": None}

                    async def sender_loop() -> None:
                        while not self.stop_flag.is_set():
                            kind, payload = await out_queue.get()
                            if kind == "json":
                                await ws.send(json.dumps(payload))
                            elif kind == "bytes":
                                await ws.send(payload)

                    async def screen_loop() -> None:
                        nonlocal seq
                        prev_gray: np.ndarray | None = None
                        last_emit = 0.0
                        while not self.stop_flag.is_set():
                            # When Live is paused, upload at most one silent baseline frame (`change_ratio=0.0`)
                            # so manual text tasks have an initial screen reference, then suspend passive capture
                            # until Live is resumed (on-demand `media.frame.request` remains active!).
                            if not self.live_on and latest_sent_frame["frame"] is not None:
                                prev_gray = None
                                assert self._live_state_event is not None
                                self._live_state_event.clear()
                                if not self.live_on and not self.stop_flag.is_set():
                                    try:
                                        await asyncio.wait_for(self._live_state_event.wait(), timeout=0.5)
                                    except TimeoutError:
                                        pass
                                continue
                            await asyncio.sleep(0.24)
                            try:
                                frame = await asyncio.to_thread(
                                    capture_windows_screen,
                                    max_edge=self.max_edge,
                                    jpeg_quality=self.jpeg_quality,
                                    seq=seq + 1,
                                )
                            except Exception:
                                continue
                            with Image.open(io.BytesIO(frame.jpeg_bytes)) as im:
                                gray = np.asarray(im.convert("L").resize((64, 36)), dtype=np.int16)
                            now = time.monotonic()
                            if not self.live_on:
                                ratio = 0.0
                            else:
                                ratio = _compute_masked_screen_diff(prev_gray, gray)
                                if prev_gray is not None and ratio < 0.005 and (now - last_emit) < 2.0:
                                    continue
                            prev_gray = gray
                            last_emit = now
                            seq += 1
                            latest_sent_frame["frame"] = frame
                            pkt = MEDIA_HEADER.pack(1, now - t0, seq) + frame.jpeg_bytes
                            await ws.send(pkt)
                            await ws.send(json.dumps({
                                "type": "media.frame.meta",
                                "data": {
                                    "seq": seq,
                                    "display": 1,
                                    "width": frame.width,
                                    "height": frame.height,
                                    "change_ratio": round(ratio, 4),
                                },
                            }))

                    async def mic_loop() -> None:
                        try:
                            import sounddevice as sd
                        except ImportError:
                            return
                        loop = asyncio.get_running_loop()
                        aud_seq = 0
                        # Probe compatible Windows WASAPI / DirectSound sample rates cleanly (24kHz -> device default -> 48k -> 44.1k -> 16k)
                        candidate_rates: list[int] = [24000]
                        try:
                            dev_info = sd.query_devices(kind="input")
                            if isinstance(dev_info, dict) and dev_info.get("default_samplerate"):
                                dr = int(round(float(dev_info["default_samplerate"])))
                                if dr > 0 and dr not in candidate_rates:
                                    candidate_rates.append(dr)
                        except Exception:
                            pass
                        for r_fallback in (48000, 44100, 16000):
                            if r_fallback not in candidate_rates:
                                candidate_rates.append(r_fallback)

                        warned_unavailable = False
                        while not self.stop_flag.is_set():
                            # Release OS microphone stream completely whenever Live is OFF / paused
                            if not self.live_on:
                                assert self._live_state_event is not None
                                self._live_state_event.clear()
                                if not self.live_on and not self.stop_flag.is_set():
                                    try:
                                        await asyncio.wait_for(self._live_state_event.wait(), timeout=0.5)
                                    except TimeoutError:
                                        pass
                                continue

                            audio_q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=48)

                            def cb(indata: Any, _frames: int, _time_info: Any, _status: Any) -> None:
                                if self.live_on and not self.stop_flag.is_set():
                                    data = bytes(indata)
                                    try:
                                        loop.call_soon_threadsafe(audio_q.put_nowait, data)
                                    except Exception:
                                        pass

                            opened_rate: int | None = None
                            last_exc: Exception | None = None
                            for rate_try in candidate_rates:
                                if not self.live_on or self.stop_flag.is_set():
                                    break
                                try:
                                    blk = max(256, int(round(rate_try * 0.04)))
                                    with sd.RawInputStream(samplerate=rate_try, blocksize=blk, channels=1, dtype="int16", callback=cb):
                                        opened_rate = rate_try
                                        warned_unavailable = False
                                        while self.live_on and not self.stop_flag.is_set():
                                            try:
                                                pcm = await asyncio.wait_for(audio_q.get(), timeout=0.12)
                                            except TimeoutError:
                                                continue
                                            if not self.live_on:
                                                break
                                            if opened_rate != 24000:
                                                pcm = resample_pcm16(pcm, opened_rate, 24000)
                                            aud_seq += 1
                                            pkt = MEDIA_HEADER.pack(2, time.monotonic() - t0, aud_seq) + pcm
                                            await ws.send(pkt)
                                    break
                                except asyncio.CancelledError:
                                    raise
                                except Exception as exc:
                                    last_exc = exc
                            if opened_rate is None and self.live_on and not self.stop_flag.is_set():
                                if not warned_unavailable:
                                    warned_unavailable = True
                                    print(f"[WIN-AUDIO] Microphone stream unavailable: {last_exc}", flush=True)
                                    self.ui_queue.put(("say", "Microphone unavailable — check Windows Privacy → Microphone settings."))
                                await asyncio.sleep(2.0)

                    tasks = [
                        asyncio.create_task(sender_loop()),
                        asyncio.create_task(screen_loop()),
                        asyncio.create_task(mic_loop()),
                    ]
                    try:
                        async for raw in ws:
                            if not isinstance(raw, str):
                                continue
                            msg = json.loads(raw)
                            etype = msg.get("type", "")
                            d = msg.get("data") or {}
                            if etype == "session.created":
                                self.session_id = str(d.get("session") or "")
                            elif etype == "live.state":
                                on_val = bool(d.get("on", False))
                                self.live_on = on_val
                                if self._live_state_event is not None:
                                    self._live_state_event.set()
                                self.ui_queue.put(("live_state", {"on": on_val, "status_hint": "Listening" if on_val else "Paused"}))
                            elif etype == "computer.label.updated":
                                lbl = d.get("detail") or d.get("label") or ("Listening" if self.live_on else "Paused")
                                if not self.live_on and str(lbl).lower() in ("idle", "listening"):
                                    lbl = "Paused"
                                self.ui_queue.put(("status", lbl))
                            elif etype == "live.activity":
                                if d.get("active"):
                                    self.ui_queue.put(("status", "Hearing"))
                            elif etype == "live.transcript":
                                t_txt = str(d.get("text") or "").strip()
                                if t_txt:
                                    self.ui_queue.put(("say", f"🎙 {t_txt}"))
                            elif etype == "ink.draw":
                                self.ui_queue.put(("ink", d))
                            elif etype == "say":
                                self.ui_queue.put(("say", d.get("text", "")))
                            elif etype == "cursor.move":
                                nx_val = d.get("nx")
                                ny_val = d.get("ny")
                                if isinstance(nx_val, (int, float)) and isinstance(ny_val, (int, float)):
                                    cx = int(float(nx_val) * self.screen_w)
                                    cy = int(float(ny_val) * self.screen_h)
                                    self.ui_queue.put(("cursor", (cx, cy, str(d.get("verb") or "move"))))
                            elif etype == "error":
                                err_msg = str(d.get("message") or "").strip()
                                if err_msg:
                                    self.ui_queue.put(("say", err_msg[:180]))
                            elif etype == "media.frame.request":
                                req_id = d.get("request_id", "")
                                try:
                                    seq += 1
                                    fresh = await asyncio.to_thread(
                                        capture_windows_screen,
                                        max_edge=self.max_edge,
                                        jpeg_quality=self.jpeg_quality,
                                        seq=seq,
                                    )
                                    latest_sent_frame["frame"] = fresh
                                    await ws.send(MEDIA_HEADER.pack(1, time.monotonic() - t0, seq) + fresh.jpeg_bytes)
                                    await ws.send(json.dumps({
                                        "type": "media.frame.result",
                                        "data": {"request_id": req_id, "ok": True, "seq": seq},
                                    }))
                                except Exception:
                                    await ws.send(json.dumps({
                                        "type": "media.frame.result",
                                        "data": {"request_id": req_id, "ok": False},
                                    }))
                            elif etype == "computer.commands":
                                results = []
                                for item in d.get("cmds") or []:
                                    cid = item.get("cmd_id", "")
                                    line = str(item.get("line", ""))
                                    # Wire lines from SkydiveAppSession are translated into frame pixels
                                    wire_norm = line.strip()
                                    if wire_norm.startswith("double "):
                                        wire_norm = "double_click " + wire_norm[7:]
                                    elif wire_norm.startswith("click ") and wire_norm.endswith(" right"):
                                        wire_norm = "right_click " + wire_norm[6:-6].strip()
                                    parsed = parse_action_line(wire_norm)
                                    ok, err = True, None
                                    t_exec0 = time.perf_counter()
                                    if parsed is not None:
                                        tgt = item.get("target")
                                        f_ref = latest_sent_frame["frame"]
                                        if tgt and f_ref and f_ref.width > 0:
                                            rx = int(float(tgt.get("x", 0)) / f_ref.width * self.screen_w)
                                            ry = int(float(tgt.get("y", 0)) / f_ref.height * self.screen_h)
                                            self.ui_queue.put(("cursor", (rx, ry, parsed.verb)))
                                            if parsed.verb in ("click", "double_click", "right_click", "drag"):
                                                self.ui_queue.put(("ripple", (rx, ry)))
                                        res = await self.executor.execute(parsed, latest_sent_frame["frame"])
                                        ok, err = res.ok, res.error
                                        if not ok and err and "Windows UIPI" in str(err):
                                            self.ui_queue.put(("say", "⚠ 目标窗口为管理员权限（Windows UIPI 拦截），请人工接管或在 ⚙ 设置中点击「Restart as Admin」。"))
                                    exec_ms = round((time.perf_counter() - t_exec0) * 1000.0, 1)
                                    results.append({"cmd_id": cid, "ok": ok, "error": err, "exec_ms": exec_ms, "at": time.time()})
                                await ws.send(json.dumps({"type": "computer.command.results", "data": {"results": results}}))
                    finally:
                        self.out_queue = None
                        for t in tasks:
                            t.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
            except Exception:
                pass
            finally:
                self.out_queue = None
            if not self.stop_flag.is_set():
                self.ui_queue.put(("status", "Reconnecting"))
                await asyncio.sleep(1.5)

    def run(self) -> None:
        net_thread = threading.Thread(target=lambda: asyncio.run(self._network_main()), daemon=True)
        net_thread.start()
        self.root.after(40, self._ui_tick)
        self.root.mainloop()
        self.stop_flag.set()


class _HeadlessTkStub:
    """Minimal UI stub used when a minimal Python distribution lacks `_tkinter` (falls back to Edge/Browser `--app` UI)."""

    class _Widget:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            self._text = str(_kw.get("text", ""))
            self.config_kwargs: dict[str, Any] = dict(_kw)

        def pack(self, *_a: Any, **_kw: Any) -> None: pass
        def pack_forget(self) -> None: pass
        def bind(self, *_a: Any, **_kw: Any) -> None: pass
        def configure(self, **_kw: Any) -> None:
            self.config_kwargs.update(_kw)
            if "text" in _kw:
                self._text = str(_kw["text"])
        def title(self, *_a: Any) -> None: pass
        def overrideredirect(self, *_a: Any) -> None: pass
        def attributes(self, *_a: Any) -> None: pass
        def wm_attributes(self, *_a: Any) -> None: pass
        def geometry(self, *_a: Any) -> None: pass
        def update_idletasks(self) -> None: pass
        def winfo_id(self) -> int: return 0
        def winfo_x(self) -> int: return 0
        def winfo_y(self) -> int: return 0
        def insert(self, *_a: Any) -> None: pass
        def get(self) -> str: return self._text
        def delete(self, *_a: Any) -> None: self._text = ""
        def create_text(self, *_a: Any, **_kw: Any) -> int: return 1
        def create_rectangle(self, *_a: Any, **_kw: Any) -> int: return 2
        def create_line(self, *_a: Any, **_kw: Any) -> int: return 3
        def create_oval(self, *_a: Any, **_kw: Any) -> int: return 4
        def bbox(self, *_a: Any) -> tuple[int, int, int, int]: return (0, 0, 100, 24)
        def tag_lower(self, *_a: Any) -> None: pass

    class StringVar:
        def __init__(self, value: str = "") -> None: self._v = value
        def get(self) -> str: return self._v
        def set(self, v: str) -> None: self._v = v

    class Tk(_Widget):
        def __init__(self) -> None:
            super().__init__()
            self._stopped = False

        def after(self, ms: int, fn: Any) -> None:
            if not self._stopped:
                t = threading.Timer(ms / 1000.0, fn)
                t.daemon = True
                t.start()

        def mainloop(self) -> None:
            while not self._stopped:
                time.sleep(0.2)

        def destroy(self) -> None:
            self._stopped = True

    Toplevel = Frame = Label = Entry = Button = Radiobutton = Canvas = _Widget


def _load_tk_or_fallback(http_console_url: str) -> Any:
    try:
        import tkinter as tk

        return tk, False
    except Exception as exc:
        print(f"[WIN-UI] tkinter unavailable ({exc}); opening Web Console at {http_console_url}", flush=True)
        try:
            webbrowser.open(http_console_url)
        except Exception:
            pass
        return _HeadlessTkStub, True


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    ap = argparse.ArgumentParser(description="MiniSkydive Native Windows Companion")
    ap.add_argument("--url", default="ws://127.0.0.1:8790/v1/session")
    ap.add_argument("--max-edge", type=int, default=1280)
    ap.add_argument("--owns-backend", action="store_true", help="Shut down launcher-spawned local backend on Quit if no other sessions are active")
    ap.add_argument("--theme", choices=["auto", "dark", "light"], default="auto", help="Floating UI theme (default: follow Windows app theme)")
    args = ap.parse_args()
    http_console = args.url.replace("wss://", "https://").replace("ws://", "http://").split("/v1/")[0] + "/console"
    tk_mod, _ = _load_tk_or_fallback(http_console)
    MiniSkydiveWindowsClient(
        args.url,
        max_edge=args.max_edge,
        tk_module=tk_mod,
        owns_backend=bool(args.owns_backend),
        theme=args.theme,
    ).run()


if __name__ == "__main__":
    main()
