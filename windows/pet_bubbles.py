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
            if kind != "task.outcome" or str(data["task_id"]) == self.current:
                self.finish(now)
            return
        if kind == "task.plan":
            if not self.current or data.get("code") or data.get("completed") == len(data["steps"]):
                return
            label = data["steps"][data["completed"]]
            progress = f"{data['completed']+1}/{len(data['steps'])}  {label}"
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
            if item.text:
                item.progress = ""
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
        for i, item in enumerate(reversed(self.items)):
            content = "\n".join(filter(None, (item.text, item.progress)))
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
        state = (x, y, under, tuple((id(f), d, a) for f,d,a in layers))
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
