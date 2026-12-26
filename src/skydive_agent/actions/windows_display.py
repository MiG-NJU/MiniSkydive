"""Pick one Windows display, and verify the same target before sending input."""
from __future__ import annotations

import ctypes as C
import os
import time
from contextlib import contextmanager
from ctypes import wintypes as W
from functools import lru_cache
from typing import Any, Iterator

from ..types import ScreenFrame

Bounds = tuple[int, int, int, int]  # left, top, width, height in physical pixels
_ENUM = getattr(C, "WINFUNCTYPE", C.CFUNCTYPE)(W.BOOL, W.HWND, W.LPARAM)
_SHELL = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}


class _MonitorInfo(C.Structure):
    _fields_ = [
        ("cbSize", W.DWORD), ("rcMonitor", W.RECT), ("rcWork", W.RECT), ("dwFlags", W.DWORD),
    ]


@lru_cache(maxsize=1)
def _native_api() -> tuple[Any, Any]:
    # Private libraries avoid conflicting with MSS, Tk, or other ctypes clients.
    user = C.WinDLL("user32", use_last_error=True)
    dwm = C.WinDLL("dwmapi", use_last_error=True)
    user.GetForegroundWindow.restype = W.HWND
    user.GetWindowThreadProcessId.argtypes = [W.HWND, C.POINTER(W.DWORD)]
    user.GetWindowTextW.argtypes = [W.HWND, W.LPWSTR, C.c_int]
    user.GetClassNameW.argtypes = [W.HWND, W.LPWSTR, C.c_int]
    user.GetWindowLongW.argtypes = [W.HWND, C.c_int]
    user.GetWindowRect.argtypes = [W.HWND, C.POINTER(W.RECT)]
    user.SetWindowPos.argtypes = [W.HWND, W.HWND, C.c_int, C.c_int, C.c_int, C.c_int, W.UINT]
    user.IsWindowVisible.argtypes = [W.HWND]
    user.IsIconic.argtypes = [W.HWND]
    user.SetForegroundWindow.argtypes = [W.HWND]
    user.EnumWindows.argtypes = [_ENUM, W.LPARAM]
    user.EnumThreadWindows.argtypes = [W.DWORD, _ENUM, W.LPARAM]
    user.GetWindowDisplayAffinity.argtypes = [W.HWND, C.POINTER(W.DWORD)]
    user.SetWindowDisplayAffinity.argtypes = [W.HWND, W.DWORD]
    user.GetCursorPos.argtypes = [C.POINTER(W.POINT)]
    user.MonitorFromWindow.argtypes = [W.HWND, W.DWORD]
    user.MonitorFromWindow.restype = W.HANDLE
    user.MonitorFromPoint.argtypes = [W.POINT, W.DWORD]
    user.MonitorFromPoint.restype = W.HANDLE
    user.WindowFromPoint.argtypes = [W.POINT]
    user.WindowFromPoint.restype = W.HWND
    user.GetMonitorInfoW.argtypes = [W.HANDLE, C.POINTER(_MonitorInfo)]
    if hasattr(user, "SetThreadDpiAwarenessContext"):
        user.SetThreadDpiAwarenessContext.argtypes = [W.HANDLE]
        user.SetThreadDpiAwarenessContext.restype = W.HANDLE
    dwm.DwmGetWindowAttribute.argtypes = [W.HWND, W.DWORD, C.c_void_p, W.DWORD]
    return user, dwm


def _api() -> tuple[Any, Any]:
    loader = getattr(C, "windll", None)
    if isinstance(loader, C.LibraryLoader):
        return _native_api()
    return getattr(loader, "user32", None), getattr(loader, "dwmapi", None)


@contextmanager
def physical_pixels() -> Iterator[None]:
    """Some hosts set system DPI awareness before importing us. Override only this worker."""
    user, _ = _api()
    set_dpi = getattr(user, "SetThreadDpiAwarenessContext", None)
    old = set_dpi(-4) if set_dpi else None  # PER_MONITOR_AWARE_V2
    try:
        yield
    finally:
        if old:
            set_dpi(old)


def _own(user: Any, hwnd: int) -> bool:
    pid = W.DWORD()
    user.GetWindowThreadProcessId(hwnd, C.byref(pid))
    if pid.value == os.getpid():
        return True
    # Headless/API captures can run in a different process from the Tk companion.
    name = C.create_unicode_buffer(64)
    user.GetClassNameW(hwnd, name, len(name))
    if name.value != "TkTopLevel":
        return False
    title = C.create_unicode_buffer(32)
    user.GetWindowTextW(hwnd, title, len(title))
    return title.value.startswith("MiniSkydive")


# Process-local, one HWND only. No screen data, titles, or activity log.
# The Tk entry may take focus on a different monitor from the application.
_last_target: tuple[Any, int, int] | None = None
_last_seen: tuple[Any, int] | None = None


def remember_foreground() -> None:
    """Sample only the active handle on each existing Tk tick (also while muted)."""
    global _last_target, _last_seen
    user, _ = _api()
    if not hasattr(user, "GetForegroundWindow"):
        return
    hwnd = user.GetForegroundWindow()
    if not hwnd or _last_seen == (user, hwnd):
        return
    _last_seen = (user, hwnd)
    if _own(user, hwnd):
        return
    cls = C.create_unicode_buffer(64)
    user.GetClassNameW(hwnd, cls, len(cls))
    pid = W.DWORD()
    user.GetWindowThreadProcessId(hwnd, C.byref(pid))
    _last_target = (user, hwnd, pid.value) if pid.value and cls.value not in _SHELL else None


def _foreground_target(user: Any, dwm: Any) -> int | None:
    current = user.GetForegroundWindow()
    if current and not _own(user, current) and user.IsWindowVisible(current) and not user.IsIconic(current):
        name = C.create_unicode_buffer(64)
        user.GetClassNameW(current, name, len(name))
        # A deliberate click on the desktop should not resurrect a minimized app.
        return current if name.value not in _SHELL else None

    # A floating utility (e.g. a login dialog) can stay above the last
    # foreground application in Z order. It must not steal the observation.
    remembered = _last_target
    if current and remembered and remembered[0] is user and _own(user, current):
        _, hwnd, owner = remembered
        pid = W.DWORD()
        user.GetWindowThreadProcessId(hwnd, C.byref(pid))
        cloaked = W.DWORD()
        if dwm:
            dwm.DwmGetWindowAttribute(hwnd, 14, C.byref(cloaked), C.sizeof(cloaked))
        if pid.value == owner and not cloaked.value and user.IsWindowVisible(hwnd) and not user.IsIconic(hwnd):
            return hwnd

    target = None

    @_ENUM
    def visit(hwnd: int, _param: int) -> bool:
        nonlocal target
        if not user.IsWindowVisible(hwnd) or user.IsIconic(hwnd) or _own(user, hwnd):
            return True
        if user.GetWindowLongW(hwnd, -20) & (0x80 | 0x08000000):  # TOOLWINDOW / NOACTIVATE
            return True
        name = C.create_unicode_buffer(64)
        user.GetClassNameW(hwnd, name, len(name))
        if name.value in _SHELL:
            return True
        cloaked = W.DWORD()
        if dwm:
            dwm.DwmGetWindowAttribute(hwnd, 14, C.byref(cloaked), C.sizeof(cloaked))
        rect = W.RECT()
        if cloaked.value or not user.GetWindowRect(hwnd, C.byref(rect)):
            return True
        if rect.right <= rect.left or rect.bottom <= rect.top:
            return True
        target = hwnd
        return False

    user.EnumWindows(visit, 0)
    return target


def capture_target(primary: Bounds) -> tuple[Bounds, int | None]:
    """Return a single monitor, even for a window straddling two displays."""
    user, dwm = _api()
    if not hasattr(user, "MonitorFromWindow"):
        return primary, None
    hwnd = _foreground_target(user, dwm)
    if hwnd:
        monitor = user.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
    else:
        point = W.POINT()
        monitor = user.MonitorFromPoint(point, 1) if user.GetCursorPos(C.byref(point)) else None
    info = _MonitorInfo(cbSize=C.sizeof(_MonitorInfo))
    if monitor and user.GetMonitorInfoW(monitor, C.byref(info)):
        r = info.rcMonitor
        if r.right > r.left and r.bottom > r.top:
            return (r.left, r.top, r.right - r.left, r.bottom - r.top), hwnd
    raise RuntimeError("stale_frame: monitor unavailable")


def align_overlay(hwnd: int, bounds: Bounds) -> None:
    """Correct an automatic Tk WM_DPICHANGED resize without activating the HUD."""
    user, _ = _api()
    if not hwnd or not hasattr(user, "SetWindowPos"):
        return
    pid = W.DWORD()
    user.GetWindowThreadProcessId(hwnd, C.byref(pid))
    if pid.value != os.getpid():
        return
    with physical_pixels():
        r = W.RECT()
        if user.GetWindowRect(hwnd, C.byref(r)):
            actual = (r.left, r.top, r.right - r.left, r.bottom - r.top)
            if actual != bounds:
                user.SetWindowPos(hwnd, None, *bounds, 0x0014)  # NOACTIVATE | NOZORDER


@contextmanager
def exclude_client_ui(thread_id: int | None, bounds: Bounds) -> Iterator[list[tuple[int, int, int, int]]]:
    """Exclude only our Tk thread's windows while grabbing pixels. Never hide or move them."""
    masks: list[tuple[int, int, int, int]] = []
    if not thread_id:
        yield masks
        return
    user, _ = _api()
    restore: list[tuple[int, int]] = []
    left, top, w, h = bounds

    @_ENUM
    def visit(hwnd: int, _param: int) -> bool:
        pid, old, r = W.DWORD(), W.DWORD(), W.RECT()
        user.GetWindowThreadProcessId(hwnd, C.byref(pid))
        if pid.value != os.getpid() or not user.IsWindowVisible(hwnd) or user.IsIconic(hwnd):
            return True
        if not user.GetWindowRect(hwnd, C.byref(r)):
            return True
        x, y = max(0, r.left - left), max(0, r.top - top)
        right, bottom = min(w, r.right - left), min(h, r.bottom - top)
        if x >= right or y >= bottom:
            return True
        if user.GetWindowDisplayAffinity(hwnd, C.byref(old)):
            if old.value == 0x11:  # Preserve the permanent click-through HUD exclusion.
                return True
            if user.SetWindowDisplayAffinity(hwnd, 0x11):
                restore.append((hwnd, old.value))
                return True
        # Some non-layered settings windows cannot report display affinity.
        # Mask their local rectangle without blacking out a transparent HUD.
        if not user.GetWindowLongW(hwnd, -20) & 0x20:
            masks.append((x, y, right, bottom))
        return True

    try:
        user.EnumThreadWindows(thread_id, visit, 0)
        yield masks
    finally:
        for hwnd, affinity in restore:
            user.SetWindowDisplayAffinity(hwnd, affinity)


def check_frame_target(frame: ScreenFrame, primary: Bounds, *, keyboard: bool = False) -> None:
    """Reject commands based on an old app or display, including hot-plug changes."""
    if frame.capture_bounds is None:
        return
    bounds, hwnd = capture_target(primary)
    if bounds != frame.capture_bounds or hwnd != frame.capture_hwnd:
        raise RuntimeError("stale_frame: foreground window or monitor changed")
    if keyboard:
        user, _ = _api()
        if not hasattr(user, "GetForegroundWindow"):
            return
        current = user.GetForegroundWindow()
        if current and _own(user, current) and hwnd:
            # Return focus only from our own bar, never from a different application.
            user.SetForegroundWindow(hwnd)
            for delay in (0, 0.01, 0.025):
                if delay:
                    time.sleep(delay)
                current = user.GetForegroundWindow()
                if current and not _own(user, current):
                    break
        if not current or _own(user, current) or (hwnd and current != hwnd):
            raise RuntimeError("stale_frame: target does not have keyboard focus")


def check_pointer(x: int, y: int) -> bool:
    """Confirm motion before mouse down. SendInput success alone is insufficient."""
    user, _ = _api()
    if not hasattr(user, "GetCursorPos"):
        return False
    actual = W.POINT()
    for delay in (0, 0.004, 0.008):
        if delay:
            time.sleep(delay)
        if user.GetCursorPos(C.byref(actual)) and (actual.x, actual.y) == (x, y):
            break
    else:
        raise RuntimeError("stale_frame: mouse did not reach its target")
    hit = user.WindowFromPoint(actual)
    # The layered, click-through HUD can be reported as the topmost window.
    if hit and _own(user, hit) and not user.GetWindowLongW(hit, -20) & 0x20:
        raise RuntimeError("stale_frame: target covered by a MiniSkydive window")
    return True
