"""Click-through native subtitles, independent of the pet rendering process."""
from __future__ import annotations

import ctypes as ct
from ctypes import wintypes as wt
from dataclasses import dataclass
from functools import lru_cache
import math
from pathlib import Path
import os
import time

from PIL import Image, ImageDraw, ImageFont


@dataclass
class Reply:
    key: str
    born: float
    text: str = ""
    finished: float | None = None
    distance: float = 0
    progress: str = ""

    def alpha(self, now):
        age = min(1, max(0, (now - self.born) / .18))
        if self.finished is None:
            return age
        return min(age, max(0, (self.finished + 30.5 - now) / .5))


class Stack:
    def __init__(self):
        self.items = []
        self.serial = 0
        self.current = ""
        self.parts = []

    def update(self, kind, data, now):
        if kind == "task.updated" and data.get("state") == "active":
            key = str(data["task_id"])
            if self.current != key:
                self.finish(now)
                self.current = key
            return
        if kind in ("task.outcome", "error", "offline"):
            if not self.current or (kind == "task.outcome" and str(data["task_id"]) != self.current):
                return
            reason = ""
            if kind == "offline":
                reason = "本机服务连接已断开"
            elif kind == "error":
                reason = data or "执行异常，请检查模型设置和网络连接"
            else:
                outcome = data.get("outcome")
                reason = {"paused": "等待补充信息或授权", "max_steps": "已达到步数上限",
                          "cancelled": "用户取消", "superseded": "新任务已接替本次任务",
                          "error": "执行失败"}.get(outcome, "")
                if outcome in ("paused", "max_steps") and data.get("reason") not in (None, outcome):
                    reason = data["reason"]
            if reason:
                self.update("task.plan", {"status": "已停止 · " + reason, "steps": []}, now)
            elif self.items and self.items[-1].key == self.current:
                item = self.items[-1]
                item.progress = "" if item.text else "已完成"
            self.finish(now)
            return
        if kind == "task.plan":
            if not self.current or str(data.get("task_id", self.current)) != self.current:
                return
            steps = data.get("steps", [])
            n = max(0, data.get("completed", 0))
            progress = data.get("status") or "正在规划"
            if n < len(steps):
                progress += f" · {n+1}/{len(steps)}  {steps[n]}"
        elif kind in ("say", "say.preview"):
            if not data.strip() or data.startswith("Opening "):
                return
            progress = ""
        else:
            return
        if not self.current:
            self.serial += 1
            self.current = f"notice-{self.serial}"
        if not self.items or self.items[-1].key != self.current or self.items[-1].finished is not None:
            self.items.append(Reply(self.current, now))
            self.items = self.items[-3:]
        item = self.items[-1]
        if progress:
            item.progress = progress
        else:
            if kind == "say" and self.parts[-1:] != [data]:
                self.parts.append(data)
            item.text = "\n".join(self.parts + ([data] if kind == "say.preview" else []))
            if kind == "say" and self.current.startswith("notice-"):
                self.finish(now)

    def finish(self, now):
        if self.items and self.items[-1].finished is None:
            item = self.items[-1]
            item.finished = now
            if self.parts:
                item.text = "\n".join(self.parts)
        self.parts = []
        self.current = ""

    def expire(self, now):
        self.items = [i for i in self.items if i.finished is None or now < i.finished + 30.5]


@lru_cache(maxsize=4)
def monitor_area(rect):
    class Info(ct.Structure):
        _fields_ = [("size", wt.DWORD), ("screen", wt.RECT), ("work", wt.RECT), ("flags", wt.DWORD)]
    user = ct.WinDLL("user32")
    user.MonitorFromRect.restype = wt.HANDLE
    display = user.MonitorFromRect(ct.byref(wt.RECT(*rect)), 2)
    info = Info(ct.sizeof(Info))
    if not user.GetMonitorInfoW(wt.HANDLE(display), ct.byref(info)):
        raise ct.WinError()
    r = info.work
    return r.left, r.top, r.right, r.bottom


@lru_cache(maxsize=8)
def font(size):
    for name in ("msyh.ttc", "simhei.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(str(Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / name), size)
        except OSError:
            pass
    return ImageFont.load_default()


def lines_for(text, face, width, limit):
    lines = []
    for line in text.splitlines() or [""]:
        while line:
            lo, hi = 1, min(len(line), 160)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if face.getlength(line[:mid]) <= width:
                    lo = mid
                else:
                    hi = mid - 1
            if lo < len(line) and line[lo-1].isascii() and line[lo].isascii():
                space = line.rfind(" ", lo // 2, lo)
                if space > 0:
                    lo = space
            lines.append(line[:lo])
            line = line[lo:].lstrip()
            if len(lines) > limit:
                return lines[:limit-1] + [lines[limit-1][:-2] + "…"]
    return lines or [""]


@lru_cache(maxsize=9)
def card(text, width, height, size):
    face = font(size)
    pad = size
    line_h = round(size * 1.55)
    rows = lines_for(text, face, width - 2 * pad, max(1, (height - size) // line_h))
    w = min(width, math.ceil(max(face.getlength(line) for line in rows)) + 2 * pad + 2)
    h = line_h * len(rows) + size
    image = Image.new("RGBA", (w, h))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((0, 0, w-1, h-1), radius=round(size*.7), fill=(22, 18, 16, 215),
                           outline=(255, 234, 191, 55))
    for n, row in enumerate(rows):
        draw.text((pad, size//2 + n*line_h), row, font=face, fill="#FFF3DD")
    return image


class Bubbles(Stack):
    def __init__(self, root, scale):
        super().__init__()
        self.root = root
        self.scale = scale
        self.surface = None
        self.last = None
        self.tick_at = 0

    def hide(self):
        if self.surface and self.last:
            ct.WinDLL("user32").ShowWindow(self.surface.hwnd, 0)
        self.last = None

    def present(self, image, x, y):
        if not self.surface:
            import tkinter as tk
            if __package__:
                from .layered import Surface
            else:
                from layered import Surface
            win = tk.Toplevel(self.root)
            win.withdraw()
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            win.geometry("1x1+0+0")
            self.surface = Surface(win)
        if not self.last:
            user = ct.WinDLL("user32")
            hwnd = self.surface.hwnd
            # Transparent to pointer input, non-activating, hidden from screenshots.
            user.SetWindowLongW(hwnd, -20, user.GetWindowLongW(hwnd, -20) | 0x080800A0)
            user.SetWindowDisplayAffinity(hwnd, 0x11)
            user.ShowWindow(hwnd, 4)
        self.surface.show(image, x, y)

    def tick(self, rect, now):
        self.expire(now)
        if not rect or not self.items:
            self.hide()
            return
        dt = max(.001, now - self.tick_at)
        self.tick_at = now
        left, top, right, bottom = monitor_area(rect)
        size = max(14, round(17*self.scale))
        gap = size//2
        center = (rect[0] + rect[2])//2
        above = rect[1] - top - 2*gap
        below = bottom - rect[3] - 2*gap
        under = above < min(240*self.scale, below)
        space = max(size*3*len(self.items), below if under else above)
        width = min(right-left-2*gap, round((620 if any(len(i.text)>140 for i in self.items) else 432)*self.scale))
        layers = []
        offset = 0
        visible = []
        for i, item in enumerate(reversed(self.items)):
            heading = item.progress
            if heading and item.finished is None:
                elapsed = max(0, int(now - item.born))
                heading = f"{elapsed//60:02d}:{elapsed%60:02d}  {heading}"
            content = "\n".join(filter(None, (heading, item.text)))
            visible.append(content)
            reserve = (len(self.items)-i-1)*(size*3 + gap)
            frame = card(content, width, max(size*3, space-offset-reserve), size)
            item.distance += (offset-item.distance)*(1-math.exp(-dt*17))
            alpha = item.alpha(now)
            distance = round(item.distance - 10*(1-alpha))
            layers.append((frame, distance, round(alpha*255)))
            offset += frame.height + gap
        w = max(layer[0].width for layer in layers)
        h = max(d + f.height for f,d,_ in layers) + 12
        x = max(left+gap, min(right-gap-w, center-w//2))
        y = rect[3]+gap if under else rect[1]-gap-h
        y = max(top, min(bottom-h, y))
        state = (x, y, under, tuple(visible), tuple((d, a) for _,d,a in layers))
        if state == self.last:
            return
        image = Image.new("RGBA", (w, h))
        for frame, d, a in reversed(layers):
            if a != 255:
                frame = frame.copy()
                frame.putalpha(frame.getchannel("A").point(lambda v: v*a//255))
            image.alpha_composite(frame, ((w-frame.width)//2, d+12 if under else h-d-frame.height-12))
        self.present(image, x, y)
        self.last = state
