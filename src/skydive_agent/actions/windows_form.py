from __future__ import annotations

import asyncio
import ctypes
import threading
import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..types import ActionCommand, ScreenFrame
from .esc_monitor import GlobalEscMonitor
from .windows_executor import (
    GA_ROOT, INPUT_MOUSE, MOUSEEVENTF_LEFTDOWN, WindowsExecutor, _get_uipi_dlls, _INPUT, _POINT, _RECT,
)

_ES_MULTILINE = 0x0004
_ES_PASSWORD = 0x0020
_ES_READONLY = 0x0800
_EM_GETPASSWORDCHAR = 0x00D2
_WM_GETTEXT = 0x000D


class FormField(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    x: int = Field(ge=0)
    y: int = Field(ge=0)
    text: str = Field(min_length=1, max_length=32)

    @field_validator("text")
    @classmethod
    def single_input(cls, value: str) -> str:
        if not value.isprintable() or len(value.encode("utf-16-le")) > 64:
            raise ValueError("Expected printable text of at most 32 UTF-16 units")
        return value


class FormRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    target: Literal["windows"]
    frame_seq: int = Field(gt=0)
    fields: list[FormField] = Field(min_length=2, max_length=4)
    dry_run: bool = False


class _GUIThreadInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32), ("flags", ctypes.c_uint32),
        ("active", ctypes.c_void_p), ("focus", ctypes.c_void_p),
        ("capture", ctypes.c_void_p), ("menu", ctypes.c_void_p),
        ("move", ctypes.c_void_p), ("caret", ctypes.c_void_p),
        ("rcCaret", _RECT),
    ]


def _focus() -> tuple[int, int] | None:
    user32 = _get_uipi_dlls()[2]
    info = _GUIThreadInfo()
    info.cbSize = ctypes.sizeof(info)
    if not hasattr(user32, "GetGUIThreadInfo") or not user32.GetGUIThreadInfo(0, ctypes.byref(info)):
        return None
    if not info.active or not info.focus or info.capture or info.menu or info.move:
        return None
    if info.active != user32.GetForegroundWindow():
        return None
    return info.active, info.focus


def _keys_held() -> bool:
    user32 = _get_uipi_dlls()[2]
    return any(user32.GetAsyncKeyState(k) & 0x8000 for k in (0x1B, 0x10, 0x11, 0x12, 0x5B, 0x5C, 1, 2, 4))


def _cursor() -> tuple[int, int]:
    point = _POINT()
    if not _get_uipi_dlls()[2].GetCursorPos(ctypes.byref(point)):
        raise RuntimeError("Cannot locate cursor")
    return point.x, point.y


def _query(hwnd: int, message: int, size: int = 0, data=None) -> int:
    result = ctypes.c_size_t()
    if not _get_uipi_dlls()[2].SendMessageTimeoutW(
        ctypes.c_void_p(hwnd), message, size, data, 0x0002, 100, ctypes.byref(result)
    ):
        raise RuntimeError("Cannot read edit control")
    return result.value


def _edit(px: int, py: int, root: int) -> tuple[int, tuple[int, int, int, int]]:
    user32 = _get_uipi_dlls()[2]
    hwnd = user32.WindowFromPoint(_POINT(px, py))
    handle = ctypes.c_void_p(hwnd)
    name = ctypes.create_unicode_buffer(32)
    rect = _RECT()
    if (
        not hwnd or user32.GetAncestor(hwnd, GA_ROOT) != root
        or not user32.GetClassNameW(handle, name, len(name)) or name.value.casefold() != "edit"
        or not user32.IsWindowVisible(handle) or not user32.IsWindowEnabled(handle)
        or not user32.GetWindowRect(handle, ctypes.byref(rect))
    ):
        raise RuntimeError("Expected a visible, enabled Edit in the active window")
    style = user32.GetWindowLongW(handle, -16)
    if not style or style & (_ES_MULTILINE | _ES_PASSWORD | _ES_READONLY) or _query(hwnd, _EM_GETPASSWORDCHAR):
        raise RuntimeError("Multiline, password or read-only field")
    return hwnd, (rect.left, rect.top, rect.right, rect.bottom)


def _text(hwnd: int) -> str:
    text = ctypes.create_unicode_buffer(34)
    _query(hwnd, _WM_GETTEXT, len(text), text)
    return text.value


class _FormExecutor(WindowsExecutor):
    def __init__(self, stop: threading.Event) -> None:
        super().__init__(coord_space="pixel")
        self.stop = stop
        self.verified = 0

    def _check(self) -> None:
        if self.stop.is_set() or _keys_held():
            raise RuntimeError("Interrupted by user")
        if _focus() != self.expected or _edit(*self.point, self.expected[0]) != self.control:
            raise RuntimeError("Window, focus or field changed")

    def _send_inputs(self, items: list[_INPUT]) -> None:
        self._check()
        if _text(self.control[0]):
            raise RuntimeError("Field already contains text")
        self._check()
        if items[0].type == INPUT_MOUSE and items[0].u.mi.dwFlags & MOUSEEVENTF_LEFTDOWN:
            cursor = _cursor()
            if (any(abs(a - b) > 1 for a, b in zip(cursor, self.point))
                    or _edit(*cursor, self.expected[0]) != self.control):
                raise RuntimeError("Cursor moved before click")
        super()._send_inputs(items)

    def fill(self, fields: list[FormField], frame: ScreenFrame, focus: tuple[int, int]) -> None:
        self.expected = focus
        points = [self._map_xy(f.x, f.y, frame) for f in fields]
        controls = [_edit(*pt, focus[0]) for pt in points]
        if len({hwnd for hwnd, _ in controls}) != len(fields) or any(_text(hwnd) for hwnd, _ in controls):
            raise RuntimeError("Expected distinct, empty fields")

        for field, point, control in zip(fields, points, controls):
            self.point, self.control = point, control
            self._exec_win32_sync(ActionCommand("click", {"x": field.x, "y": field.y}, "click"), frame)
            previous = self.expected
            self.expected = (focus[0], control[0])
            deadline = time.monotonic() + 0.25
            while _focus() == previous and previous != self.expected and time.monotonic() < deadline:
                time.sleep(0.01)
            self._check()
            self._exec_win32_sync(ActionCommand("type", {"text": field.text}, "type"), frame)
            deadline = time.monotonic() + 0.25
            while True:
                self._check()
                value = _text(control[0])
                if value == field.text:
                    break
                if not field.text.startswith(value) or time.monotonic() >= deadline:
                    raise RuntimeError("Could not verify the input")
                time.sleep(0.01)
            self.verified += 1


async def fill_form(fields: list[FormField], frame: ScreenFrame, focus: tuple[int, int]) -> None:
    stop = threading.Event()
    monitor = GlobalEscMonitor(asyncio.get_running_loop(), lambda _: stop.set())
    executor = _FormExecutor(stop)
    if not monitor.start():
        raise RuntimeError("Escape monitoring unavailable")
    try:
        await asyncio.to_thread(executor.fill, fields, frame, focus)
    except Exception as exc:
        raise RuntimeError(f"Stopped after {executor.verified} verified fields. {exc}. Check the screen before retrying.") from exc
    finally:
        stop.set()
        monitor.stop()
