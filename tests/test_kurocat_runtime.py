"""Run on the Windows builder with the compiled WebView2/Tauri child."""
import ctypes
from ctypes import wintypes
import os
import time

import pytest

from windows.native_pet import KEYBOARDS, PET_MODELS, NativePet, RENDERER


def window_dpi(pid):
    """Find the visible Tauri window even when the test runner is DPI-unaware."""
    user32 = ctypes.windll.user32
    windows = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def collect(hwnd, _):
        owner = wintypes.DWORD()
        handle = wintypes.HWND(hwnd)
        user32.GetWindowThreadProcessId(handle, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(handle):
            windows.append(handle)
        return True

    user32.EnumWindows(collect, 0)
    assert windows, "Renderer has no visible window"
    dpi = user32.GetDpiForWindow(windows[0])
    assert dpi > 0
    return dpi


@pytest.mark.skipif(os.name != "nt" or (not RENDERER.exists() and not os.getenv("REQUIRE_KUROCAT")), reason="requires Windows renderer")
@pytest.mark.parametrize("skin", PET_MODELS)
@pytest.mark.parametrize("keyboard", KEYBOARDS)
def test_real_pet_lifecycle(skin, keyboard):
    child = NativePet.launch(skin, keyboard)
    assert child is not None
    try:
        deadline = time.monotonic() + 16
        while not child.ready and not child.closed and time.monotonic() < deadline:
            child.poll()
            time.sleep(.025)
        assert child.ready, f"First frame failed, child rc={child.process.poll()}"
        l, t, r, b = child.rect
        dpi = window_dpi(child.process.pid)
        print(skin, keyboard, r - l, b - t, "DPI", dpi)
        assert (r - l, b - t) == tuple(round(n * dpi / 96) for n in (256, 268))
        child.pose("thinking", None, {})
        time.sleep(.12)
        child.pose("working", (-50, 100), {"down": {70}, "on_mouse": True})
        time.sleep(.12)
        assert child.passthrough(True)
        assert child.passthrough(False)
        child.pose("done", None, {})
        time.sleep(.12)
        assert child.process.poll() is None
        child.process.stdin.close()  # simulate a parent that disappears
        assert child.process.wait(timeout=8) == 0
    finally:
        child.close()
