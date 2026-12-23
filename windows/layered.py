"""Present a Pillow RGBA frame on a Tk toplevel with a native per-pixel alpha channel."""

from __future__ import annotations

import ctypes as ct
from ctypes import wintypes as wt

# Each call uses a private WinDLL, so restype changes never affect other Win32 code.
gdi = ct.WinDLL("gdi32", use_last_error=True)
user = ct.WinDLL("user32", use_last_error=True)
gdi.CreateCompatibleDC.restype = wt.HDC
gdi.CreateDIBSection.restype = wt.HBITMAP
gdi.SelectObject.restype = wt.HANDLE
user.GetParent.restype = wt.HWND


class _BitmapHeader(ct.Structure):
    _fields_ = [
        ("size", wt.DWORD),
        ("width", wt.LONG),
        ("height", wt.LONG),
        ("planes", wt.WORD),
        ("depth", wt.WORD),
        ("rest", wt.DWORD * 6),
    ]


class Surface:
    """Reuse a top-down 32 bit DIB and release its DC on Tk window destruction."""

    def __init__(self, win):
        self.win = win
        win.update_idletasks()
        self.hwnd = wt.HWND(user.GetParent(wt.HWND(win.winfo_id())) or win.winfo_id())
        style = user.GetWindowLongW(self.hwnd, -20)
        user.SetWindowLongW(self.hwnd, -20, style | 0x80000)  # WS_EX_LAYERED
        self.dc = wt.HDC(gdi.CreateCompatibleDC(None))
        self.size = None
        self.bitmap = None
        self.bits = ct.c_void_p()
        self.old = None
        win.bind("<Destroy>", self._destroy, add="+")

    def release(self):
        if self.bitmap:
            gdi.SelectObject(self.dc, self.old)
            gdi.DeleteObject(self.bitmap)
            self.bitmap = self.size = None

    def _destroy(self, event):
        if event.widget == self.win and self.dc:
            self.release()
            gdi.DeleteDC(self.dc)
            self.dc = None

    def show(self, image, x, y):
        if self.size != image.size:
            self.release()
            header = _BitmapHeader(ct.sizeof(_BitmapHeader), image.width, -image.height, 1, 32)
            self.bitmap = wt.HBITMAP(
                gdi.CreateDIBSection(self.dc, ct.byref(header), 0, ct.byref(self.bits), None, 0)
            )
            if not self.bitmap:
                raise ct.WinError(ct.get_last_error())
            self.old = wt.HANDLE(gdi.SelectObject(self.dc, self.bitmap))
            self.size = image.size
        # Win32's AC_SRC_ALPHA expects premultiplied BGRA.
        data = image.convert("RGBa").tobytes("raw", "BGRa")
        ct.memmove(self.bits, data, len(data))
        blend = (ct.c_ubyte * 4)(0, 0, 255, 1)
        ok = user.UpdateLayeredWindow(
            self.hwnd,
            None,
            ct.byref(wt.POINT(x, y)),
            ct.byref(wt.SIZE(*image.size)),
            self.dc,
            ct.byref(wt.POINT(0, 0)),
            0,
            ct.byref(blend),
            2,
        )
        if not ok:
            raise ct.WinError(ct.get_last_error())
