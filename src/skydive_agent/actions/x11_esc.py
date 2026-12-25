"""Listen for Escape through XInput 2.1 on a dedicated, non-grabbing X connection."""
from __future__ import annotations

import asyncio
import ctypes as c
import os
from typing import Callable

from .linux_executor import detect_linux_session_type

_GENERIC_EVENT = 35
_XI_ALL_MASTER_DEVICES = 1
_XI_SLAVE_KEYBOARD = 4
_XI_RAW_PRESS, _XI_RAW_RELEASE = 13, 14
_XI_KEY_REPEAT = 1 << 16
_XK_ESCAPE = 0xFF1B


# Xlib.h and XInput2.h. Only the prefix of XIRawEvent is accessed.
class _EventMask(c.Structure):
    _fields_ = [("deviceid", c.c_int), ("mask_len", c.c_int), ("mask", c.POINTER(c.c_ubyte))]


class _DeviceInfo(c.Structure):
    _fields_ = [
        ("deviceid", c.c_int), ("name", c.c_char_p), ("use", c.c_int),
        ("attachment", c.c_int), ("enabled", c.c_int), ("num_classes", c.c_int),
        ("classes", c.c_void_p),
    ]


_HEADER = [
    ("type", c.c_int), ("serial", c.c_ulong), ("send_event", c.c_int),
    ("display", c.c_void_p), ("extension", c.c_int), ("evtype", c.c_int),
]


class _RawKey(c.Structure):
    _fields_ = _HEADER + [
        ("time", c.c_ulong), ("deviceid", c.c_int), ("sourceid", c.c_int),
        ("detail", c.c_int), ("flags", c.c_int),
    ]


class _Cookie(c.Structure):
    _fields_ = _HEADER + [("cookie", c.c_uint), ("data", c.POINTER(_RawKey))]


class _XEvent(c.Union):
    _fields_ = [("cookie", _Cookie), ("pad", c.c_long * 24)]


def _keyboards(xi: c.CDLL, display: c.c_void_p) -> dict[int, bytes]:
    # Query all devices on Escape only. A keyboard may have been unplugged since
    # the event was queued, so querying its old ID directly can raise BadDevice.
    xi.XIQueryDevice.restype = c.POINTER(_DeviceInfo)
    xi.XIFreeDeviceInfo.restype = None
    count = c.c_int()
    devices = xi.XIQueryDevice(display, 0, c.byref(count))  # XIAllDevices
    if not devices:
        return {}
    try:
        return {d.deviceid: d.name for d in devices[:count.value] if d.use == _XI_SLAVE_KEYBOARD and d.name}
    finally:
        xi.XIFreeDeviceInfo(devices)


class X11EscMonitor:
    def __init__(self, loop: asyncio.AbstractEventLoop, on_esc: Callable[[bool], None], double_window_s: float) -> None:
        self._loop = loop
        self._on_esc = on_esc
        self._double_ms = double_window_s * 1000
        self._last_ms: int | None = None
        self._held: set[int] = set()
        self._display = c.c_void_p()
        self._fd: int | None = None

    def start(self) -> bool:
        if self._fd is not None or self._loop.is_closed():
            return False
        if detect_linux_session_type() != "x11" or not os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY"):
            return False
        try:
            x = self._x = c.CDLL("libX11.so.6")
            xi = self._xi = c.CDLL("libXi.so.6")
            x.XOpenDisplay.restype = c.c_void_p
            x.XDefaultRootWindow.restype = c.c_ulong
            x.XKeysymToKeycode.restype = c.c_ubyte
            x.XFreeEventData.restype = None
            display = self._display = c.c_void_p(x.XOpenDisplay(None))
            if not display:
                return False
            opcode, event, error = c.c_int(), c.c_int(), c.c_int()
            if not x.XQueryExtension(display, b"XInputExtension", c.byref(opcode), c.byref(event), c.byref(error)):
                return False
            self._opcode = opcode.value
            major, minor = c.c_int(2), c.c_int(1)
            if xi.XIQueryVersion(display, c.byref(major), c.byref(minor)) or (major.value, minor.value) < (2, 1):
                return False
            self._keycode = x.XKeysymToKeycode(display, c.c_ulong(_XK_ESCAPE))
            if not self._keycode:
                return False
            bits = (c.c_ubyte * 2)()
            for kind in (_XI_RAW_PRESS, _XI_RAW_RELEASE):
                bits[kind // 8] |= 1 << (kind % 8)
            mask = _EventMask(_XI_ALL_MASTER_DEVICES, len(bits), bits)
            root = c.c_ulong(x.XDefaultRootWindow(display))
            if xi.XISelectEvents(display, root, c.byref(mask), 1):
                return False
            x.XSync(display, 0)
            fd = x.XConnectionNumber(display)
            self._loop.add_reader(fd, self._drain)
            self._held.clear()
            self._last_ms = None
            self._fd = fd
            self._loop.call_soon(self._drain)  # XSync may already have buffered events.
            return True
        except (AttributeError, OSError, NotImplementedError):
            return False
        finally:
            if self._fd is None:
                self.stop()

    def stop(self) -> None:
        if self._fd is not None:
            if not self._loop.is_closed():
                self._loop.remove_reader(self._fd)
            self._fd = None
        if self._display:
            self._x.XCloseDisplay(self._display)
            self._display = c.c_void_p()

    def _drain(self) -> None:
        x, display = self._x, self._display
        event = _XEvent()
        while self._fd is not None and x.XPending(display):
            x.XNextEvent(display, c.byref(event))
            cookie = event.cookie
            if cookie.type != _GENERIC_EVENT or cookie.extension != self._opcode or cookie.send_event:
                continue
            if cookie.evtype not in (_XI_RAW_PRESS, _XI_RAW_RELEASE) or not x.XGetEventData(display, c.byref(cookie)):
                continue
            try:
                key = cookie.data.contents
                if key.detail != self._keycode:
                    continue
                source, stamp, flags = key.sourceid, key.time, key.flags
            finally:
                x.XFreeEventData(display, c.byref(cookie))
            if cookie.evtype == _XI_RAW_RELEASE:
                self._held.discard(source)
                continue
            if source in self._held or flags & _XI_KEY_REPEAT:
                continue
            # The Linux companion can inject keys from a different process.
            # Both xdotool and the ctypes fallback use the server's XTEST keyboard.
            name = _keyboards(self._xi, display).get(source)
            if not name or name.endswith(b"XTEST keyboard"):
                continue
            self._held.add(source)
            # X server timestamps are in milliseconds and wrap at 32 bits.
            double = self._last_ms is not None and ((stamp - self._last_ms) & 0xFFFFFFFF) <= self._double_ms
            self._last_ms = stamp
            self._on_esc(double)
