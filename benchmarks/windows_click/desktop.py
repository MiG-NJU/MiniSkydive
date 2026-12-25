"""Visible, isolated Chromium page. The only desktop inputs are left clicks."""

import asyncio
import ctypes as ct
import io
import math
from ctypes import wintypes as wt
from pathlib import Path

from PIL import Image, ImageChops, ImageGrab

from skydive_agent.actions.windows_executor import (
    MOUSEEVENTF_LEFTDOWN,
    WindowsExecutor,
    get_windows_primary_bounds,
)
from skydive_agent.types import ActionCommand, ScreenFrame

PAGE = Path(__file__).resolve().parents[2] / "skydive-arena/click-accuracy/index.html"


class Invalid(Exception):
    pass


class Halt(Invalid):
    pass


def locate(image, marks, ratio):
    r, g, b = image.convert("RGB").split()
    mask = ImageChops.multiply(ImageChops.subtract(r, g), ImageChops.subtract(b, g))
    mask = mask.point(lambda v: 255 if v > 150 else 0)
    w, h = mask.size
    found = []
    for x, y in [(1, 1), (3, 1), (2, 2), (1, 3), (3, 3)]:
        left, top = max(0, (x - 1) * w // 3), max(0, (y - 1) * h // 3)
        box = mask.crop(
            (
                left,
                top,
                min(w, (x - 1) * w // 3 + w // 3),
                min(h, (y - 1) * h // 3 + h // 3),
            )
        ).getbbox()
        if not box:
            raise Halt("calibration_missing")
        a, c, d, e = box
        if abs(d - a - 17 * ratio) > 3 or abs(e - c - 17 * ratio) > 3:
            raise Halt("calibration_obstructed")
        found.append((left + (a + d) / 2, top + (c + e) / 2))
    offsets = [(a - x * ratio, b - y * ratio) for (a, b), (x, y) in zip(found, marks)]
    ox, oy = [round(sum(v) / 4) for v in zip(*[offsets[i] for i in (0, 1, 3, 4)])]
    if any(math.hypot(x - ox, y - oy) > 2 for x, y in offsets):
        raise Halt("calibration_residual")
    return ox, oy


class Desktop:
    def __init__(self, page):
        self.page = page
        self.user = ct.windll.user32
        self.user.WindowFromPoint.argtypes = [wt.POINT]
        self.executor = MeasuredExecutor(self)
        self.closed = False

    def check(self):
        if self.closed or self.user.GetAsyncKeyState(27) & 0x8001:
            raise Halt("stopped")
        if (
            self.user.GetForegroundWindow() != self.hwnd
            or self.user.GetWindowRect(self.hwnd, ct.byref(rect := wt.RECT())) == 0
            or bytes(rect) != self.rect
        ):
            raise Halt("window_changed")

    async def verify(self):
        self.check()
        if (
            not await self.page.evaluate(
                "document.hasFocus() && !document.hidden && !window.lostFocus"
            )
            or (await self.page.evaluate("arena.env()")) != self.env
        ):
            raise Halt("focus_or_zoom_changed")

    async def start(self):
        await self.page.goto(PAGE.as_uri() + "#run")
        await self.page.bring_to_front()
        await self.page.wait_for_function("document.hasFocus()", timeout=5000)
        await self.page.evaluate(
            "window.addEventListener('blur',()=>window.lostFocus=true)"
        )
        # Wait for Chromium to finish maximizing before capturing window geometry.
        await asyncio.sleep(0.5)
        self.hwnd = self.user.GetForegroundWindow()
        rect = wt.RECT()
        self.user.GetWindowRect(self.hwnd, ct.byref(rect))
        self.rect = bytes(rect)
        self.user.GetAsyncKeyState(27)
        self.env = await self.page.evaluate("arena.env()")
        w, h, self.ratio = self.env
        if w < 720 or h < 540:
            raise Halt("viewport_too_small")
        marks = await self.page.evaluate("arena.calibrate()")
        await asyncio.sleep(0.45)
        bounds = (rect.left, rect.top, rect.right, rect.bottom)
        region = ImageGrab.grab().crop(bounds)
        try:
            dx, dy = locate(region, marks, self.ratio)
        except Halt:
            # A slow compositor can still be painting the calibration page.
            await self.verify()
            await asyncio.sleep(0.6)
            dx, dy = locate(ImageGrab.grab().crop(bounds), marks, self.ratio)
        self.origin = (dx + rect.left, dy + rect.top)
        await self.verify()
        x, y = self.origin
        self.size = round(w * self.ratio), round(h * self.ratio)
        _, _, sw, sh = get_windows_primary_bounds()
        if x < 0 or y < 0 or x + self.size[0] > sw + 1 or y + self.size[1] > sh + 1:
            raise Halt("outside_primary")
        dpi = self.user.GetDpiForWindow(self.hwnd)
        return {
            "screen": [sw, sh],
            "viewport": self.size,
            "origin": self.origin,
            "dpr": self.ratio,
            "dpi": dpi,
            "zoom": round(self.ratio * 96 / dpi, 3),
            "browser": self.page.context.browser.version,
        }

    async def show(self, case):
        await self.verify()
        info = await self.page.evaluate("c=>arena.show(c)", case)
        for key in ("box", "stage"):
            info[key] = [round(t * self.ratio, 3) for t in info[key]]
        return info

    async def image(self):
        await self.verify()
        # Only the Arena content is ever supplied to the model, not the user's desktop.
        data = await self.page.screenshot(animations="disabled")
        image = Image.open(io.BytesIO(data)).convert("RGB")
        if any(abs(a - b) > 1 for a, b in zip(self.size, image.size)):
            raise Halt("scale_changed")
        return image

    async def click(self, p):
        await self.verify()
        x, y = [round(a + b) for a, b in zip(self.origin, p)]
        if not all(1 <= a < b - 1 for a, b in zip(p, self.size)):
            return {"hit": False, "passed": False, "blocked": True}
        self.executor.press = None
        cmd = ActionCommand("click", {"x": x, "y": y}, f"click {x} {y}")
        before = len((await self.page.evaluate("arena.read()"))["events"])
        task = asyncio.create_task(self.executor.execute(cmd, None))
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise
        if not result.ok:
            raise Halt("input_failed")
        await asyncio.sleep(0.08)
        await self.verify()
        data = await self.page.evaluate("arena.read()")
        events = data["events"][before:]
        downs = [e for e in events if e["type"] == "pointerdown"]
        if len(downs) > 1:
            raise Halt("extra_input")
        press = self.executor.press
        browser_point = (
            [round(downs[0][axis] * self.ratio, 3) for axis in ("x", "y")]
            if downs
            else None
        )
        return {
            "request": p,
            "system": press,
            "browser_point": browser_point,
            "point": [a - b for a, b in zip(press, self.origin)] if press else None,
            "events": events,
            "hit": bool(downs and downs[0]["hit"]),
            "passed": data["passed"],
        }


class MeasuredExecutor(WindowsExecutor):
    def __init__(self, desktop):
        super().__init__(coord_space="pixel")
        self.desktop = desktop

    def _send_inputs(self, items):
        d = self.desktop
        d.check()
        if items[0].u.mi.dwFlags & MOUSEEVENTF_LEFTDOWN:
            pt = wt.POINT()
            if not d.user.GetPhysicalCursorPos(ct.byref(pt)):
                raise Halt("no_cursor")
            self.press = [pt.x, pt.y]
            if not all(0 <= a - b < c for a, b, c in zip(self.press, d.origin, d.size)):
                raise Halt("outside_viewport")
            if d.user.GetAncestor(d.user.WindowFromPoint(pt), 2) != d.hwnd:
                raise Halt("obstructed")
        super()._send_inputs(items)


def frame(image, agent, seq=1):
    w, h = image.size
    edge = agent.watch_max_edge
    if edge > 0 and max(w, h) > edge:
        ratio = edge / max(w, h)
        image = image.resize(
            (round(w * ratio), round(h * ratio)), Image.Resampling.BILINEAR
        )
    buf = io.BytesIO()
    image.save(buf, "JPEG", quality=agent.jpeg_quality, optimize=True)
    return ScreenFrame(buf.getvalue(), *image.size, seq=seq)
