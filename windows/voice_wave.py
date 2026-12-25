"""Bottom voice strip and the reversible orb-to-wave transition. Tk thread only."""

from __future__ import annotations

import math
import sys
import time
from collections import deque

from PIL import Image

KEY = "#010203"


def work_area(root):
    if sys.platform == "win32":
        import ctypes
        from ctypes.wintypes import RECT

        rect = RECT()
        if ctypes.windll.user32.SystemParametersInfoW(48, 0, ctypes.byref(rect), 0):
            return rect.left, rect.top, rect.right, rect.bottom
    return 0, 0, root.winfo_screenwidth(), root.winfo_screenheight()


if __package__:
    from .light_art import ribbon_image, unfold
else:
    from light_art import ribbon_image, unfold


class Envelope:
    """Smooth the level of each ~40 ms PCM block, retaining no audio."""

    def __init__(self):
        self.levels = deque([0.0] * 18, maxlen=18)
        self.last = 0.0

    def update(self, rms, now):
        db = 20 * math.log10(max(1.0, rms) / 32768)
        target = min(1.0, max(0.0, (db + 55) / 39))
        old = self.levels[-1]
        self.levels.append(old + (target - old) * (0.78 if target > old else 0.28))
        self.last = now

    def sample(self, t):
        # Interpolate between successive input blocks to avoid steps in the curve.
        distance = (len(self.levels) - 1) * abs(2 * t - 1)
        i = min(int(distance), len(self.levels) - 2)
        mix = distance - i
        mix = mix * mix * (3 - 2 * mix)
        return self.levels[-1 - i] * (1 - mix) + self.levels[-2 - i] * mix


class VoiceWave:
    DURATION = 0.68

    def __init__(self, root, scale, on_close, on_menu, on_stop, on_hidden, preview=False):
        import tkinter as tk

        self.scale, self.preview = scale, preview
        self.on_hidden = on_hidden
        self.win = tk.Toplevel(root)
        self.win.withdraw()
        self.win.title("MiniSkydive Voice")
        self.win.overrideredirect(True)
        self.win.configure(bg=KEY)
        self.win.attributes("-topmost", True)
        self.canvas = tk.Canvas(self.win, bg=KEY, highlightthickness=0, bd=0, cursor="hand2")
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Button-1>", lambda e: on_close())
        self.canvas.bind("<Button-3>", lambda e: on_menu())
        self.win.protocol("WM_DELETE_WINDOW", on_close)
        self.summary = tk.Toplevel(root)
        self.summary.withdraw()
        self.summary.overrideredirect(True)
        self.summary.attributes("-topmost", True)
        self.summary.configure(bg=KEY)
        if sys.platform == "win32":
            self.summary.wm_attributes("-transparentcolor", KEY)
        self.label = tk.Canvas(self.summary, bg=KEY, highlightthickness=0, bd=0, cursor="hand2")
        self.label.pack(fill="both", expand=True)
        self.label.bind(
            "<Button-1>", lambda e: on_stop() if "stop" in self.label.gettags("current") else on_menu()
        )
        self.label.bind("<Button-3>", lambda e: on_menu())
        self.active = self.moving = False
        self.sync_geometry = False
        self.timer = self.surface = self.frame = None
        self.native = sys.platform == "win32"
        self.envelope = Envelope()
        self.notice = ("", False)

    def p(self, n):
        return round(n * self.scale)

    def show(self, enabled, origin):
        if self.active == enabled:
            return
        self.active = enabled
        if self.timer is not None:
            self.win.after_cancel(self.timer)
        # Reverse at the last displayed frame if the user clicks during the arc.
        offset = (1 - self.progress) * self.DURATION if self.moving else 0
        if enabled:
            self.envelope = Envelope()
        self.summary.withdraw()
        self.moving = True
        self.origin = origin
        left, _, right, bottom = work_area(self.win)
        self.width = min(self.p(560), round((right - left) * 0.56))
        self.height = self.p(76)
        self.cx = (right + left) // 2
        self.mid = self.height // 2
        self.cy = bottom - self.mid - self.p(4)
        self.start = time.monotonic() - offset
        self.tick()

    def present(self, frame, x, y):
        self.frame = frame
        self.x0, self.y0 = round(x), round(y)
        # During the arc Win32 clips a full-width Tk input surface to each frame.
        # Resync Tk only at rest. Mapping offscreen avoids a dark first frame.
        opening = not self.win.winfo_ismapped()
        if opening or (not self.native and self.moving) or self.sync_geometry:
            if self.native and opening:
                self.win.geometry(
                    f"{self.width}x{frame.height}+{self.win.winfo_screenwidth() + self.width}+0"
                )
            else:
                self.win.geometry(f"{frame.width}x{frame.height}+{self.x0}+{self.y0}")
            self.sync_geometry = False
            if opening:
                self.win.deiconify()
                self.win.lift()
            self.win.update_idletasks()
        if self.native:
            try:
                if self.surface is None:
                    if __package__:
                        from .layered import Surface
                    else:
                        from layered import Surface
                    self.surface = Surface(self.win)
                self.surface.show(frame, self.x0, self.y0)
                return
            except OSError as exc:
                print(f"[WIN-VOICE] Native transparency unavailable: {exc}", flush=True)
                self.native = False
                self.win.wm_attributes("-transparentcolor", KEY)
                self.win.geometry(f"{frame.width}x{frame.height}+{self.x0}+{self.y0}")
        # Fallback for remote desktops without per-pixel alpha.
        from PIL import ImageTk

        frame = frame.copy()
        frame.putalpha(frame.getchannel("A").point(lambda a: 255 if a > 48 else 0))
        self.photo = ImageTk.PhotoImage(frame, master=self.win)
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, image=self.photo, anchor="nw")

    def levels(self):
        return [self.envelope.sample(i / 72) for i in range(73)]

    def burst(self, t, now):
        # Move along an arc, then let the two ends of the ribbon unspool.
        t = t * t * (3 - 2 * t)
        spread = t * t * (2 - t)
        ball = self.p(58)
        width = round(ball + (self.width - ball) * spread)
        x, y = self.origin
        lift = math.sin(math.pi * t)
        cx = x + (self.cx - x) * t
        cy = y + (self.cy - y) * t - self.p(56) * lift
        direction = 1 if x > self.cx else -1
        factor = min(1, 82 / self.height)
        size = (round(width * factor), round(self.height * factor))
        img = unfold(size, t, now, self.levels(), round(ball * factor), direction)
        if factor < 1:
            img = img.resize((width, self.height), Image.Resampling.BILINEAR)
        self.present(img, max(0, cx - width / 2), max(0, cy - self.mid))

    def settle(self):
        self.moving = False
        if not self.active:
            self.win.withdraw()
            self.on_hidden()
            return
        self.sync_geometry = True
        self.summary.geometry(
            f"{self.width}x{self.p(32)}+{self.cx - self.width // 2}+{self.cy - self.mid - self.p(32)}"
        )
        self.draw_notice()

    def message(self, text, busy=False):
        if self.notice != (text, busy):
            self.notice = text, busy
            if self.active and not self.moving:
                self.draw_notice()

    def pet_notice(self, rect, text, busy):
        """Reuse the Stop control when the voice strip is folded away."""
        if self.active or self.moving:
            return
        if not rect or not text:
            self.summary.withdraw()
            self.notice = ("", False)
            return
        left, top, right, bottom = rect
        x0, y0, x1, y1 = work_area(self.win)
        self.width = min(self.p(290), x1 - x0)
        height = self.p(32)
        x = max(x0, min(x1 - self.width, (left + right - self.width) // 2))
        y = top - height - self.p(4)
        if y < y0:
            y = min(bottom + self.p(4), y1 - height)
        self.summary.geometry(f"{self.width}x{height}+{x}+{y}")
        if self.notice != (text, busy) or not self.summary.winfo_ismapped():
            self.notice = text, busy
            self.draw_notice()

    def draw_notice(self):
        c, p = self.label, self.p
        c.delete("summary")
        text, busy = self.notice
        if not text:
            self.summary.withdraw()
            return
        self.summary.deiconify()
        import tkinter.font as font

        face = ("Microsoft YaHei UI", -p(12), "bold")
        metrics = font.Font(root=self.win, font=face)
        text = " ".join(text.split())[:160]
        width = self.width - p(100 if busy else 48)
        if metrics.measure(text) > width:
            while text and metrics.measure(text + "…") > width:
                text = text[:-1]
            text += "…"
        center = self.width // 2
        half = metrics.measure(text) // 2 + (p(27) if busy else 0)
        c.create_line(
            center - half,
            p(16),
            center + half,
            p(16),
            width=p(28),
            fill="#141D32",
            capstyle="round",
            tags="summary",
        )
        c.create_text(center - half, p(16), text=text, font=face, anchor="w", fill="#EFF5FF", tags="summary")
        if busy:
            c.create_rectangle(
                center + half - p(36),
                p(5),
                center + half + p(4),
                p(27),
                outline="",
                fill="#452636",
                tags=("summary", "stop"),
            )
            c.create_text(
                center + half - p(16), p(16), text="停止", font=face, fill="#FFB0B3", tags=("summary", "stop")
            )

    def render(self, now):
        env = self.envelope
        if self.preview:
            # Offline mode has no input stream. Drive the same renderer with test levels.
            beat = max(0.0, math.sin(now * 3.6)) * (0.65 + 0.35 * math.sin(now * 17))
            env.update(6200 * beat, now)
        elif now - env.last > 0.12:
            env.update(0, now - 0.09)
        img = ribbon_image((self.width, self.height), now, self.levels())
        self.present(img, self.cx - self.width // 2, self.cy - self.mid)

    def tick(self):
        now = time.monotonic()
        self.timer = None
        if self.moving:
            self.progress = (now - self.start) / self.DURATION
            if self.progress < 1:
                self.burst(self.progress if self.active else 1 - self.progress, now)
                self.timer = self.win.after(max(1, 29 - round(1000 * (time.monotonic() - now))), self.tick)
                return
            self.settle()
        if self.active:
            self.render(now)
            self.timer = self.win.after(max(1, 34 - round(1000 * (time.monotonic() - now))), self.tick)
