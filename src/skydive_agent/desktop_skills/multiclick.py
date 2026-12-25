"""Queue one client-area click at each confirmed point without moving the OS cursor."""
from concurrent.futures import ThreadPoolExecutor
import ctypes
from ctypes import wintypes
import re
import threading
import time
import tkinter as tk
from tkinter import messagebox

from . import InputError


def parse_points(text, width, height):
    if not text:
        return []
    points = []
    for pair in re.split(r"[;；]", text):
        m = re.fullmatch(r"\s*(\d{1,5})\s*[,，]\s*(\d{1,5})\s*", pair)
        if not m:
            raise InputError("请用分号分隔像素坐标，例如 120,300; 640,320，也可只输入「多点点击」。")
        x, y = map(int, m.groups())
        if x >= width or y >= height or (x, y) in points or len(points) >= 8:
            raise InputError("请指定主屏内最多 8 个互不重复的点。")
        points.append((x, y))
    return points


class Windows:
    def __init__(self):
        api = self.api = ctypes.WinDLL("user32", use_last_error=True)
        api.WindowFromPoint.argtypes = [wintypes.POINT]
        api.WindowFromPoint.restype = wintypes.HWND
        api.ScreenToClient.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        api.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        api.IsWindowEnabled.argtypes = [wintypes.HWND]
        api.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]

    def resolve(self, point):
        p, bounds = wintypes.POINT(*point), wintypes.RECT()
        hwnd = self.api.WindowFromPoint(p)
        if not (hwnd and self.api.IsWindowEnabled(hwnd)
                and self.api.ScreenToClient(hwnd, ctypes.byref(p))
                and self.api.GetClientRect(hwnd, ctypes.byref(bounds))
                and 0 <= p.x < min(bounds.right, 32768) and 0 <= p.y < min(bounds.bottom, 32768)):
            raise InputError("有选点不在可用窗口的内容区，请重新选择。")
        return hwnd, p.x | (p.y << 16)

    def click(self, hwnd, pos):
        if not self.api.PostMessageW(hwnd, 0x0201, 1, pos):
            return False
        return bool(self.api.PostMessageW(hwnd, 0x0202, 0, pos))


def dispatch(api, points, expected):
    targets = [api.resolve(pt) for pt in points]
    if targets != expected:
        raise InputError("窗口位置或目标已改变，本次未发送点击。")
    groups = {}
    for hwnd, pos in targets:
        groups.setdefault(hwnd, []).append(pos)
    start = threading.Barrier(len(groups), timeout=2)

    def submit(item):
        hwnd, positions = item
        start.wait()
        # Preserve down/up pairs and ordering for the same Windows control.
        return sum(api.click(hwnd, pos) for pos in positions)

    with ThreadPoolExecutor(max_workers=len(groups)) as pool:
        return sum(pool.map(submit, groups.items()))


def multiclick(query):
    from ..actions.windows_executor import enable_windows_dpi_awareness
    enable_windows_dpi_awareness()
    root = tk.Tk()
    root.withdraw()
    try:
        w, h = root.winfo_screenwidth(), root.winfo_screenheight()
        points = parse_points(query, w, h)
        root.overrideredirect(True)
        root.geometry(f"{w}x{h}+0+0")
        root.attributes("-topmost", True)
        root.attributes("-alpha", .45)
        canvas = tk.Canvas(root, bg="#091727", highlightthickness=0, cursor="crosshair")
        canvas.pack(fill="both", expand=True)
        ready = []

        def draw():
            canvas.delete("all")
            canvas.create_text(w//2, 36, fill="white", font=("Microsoft YaHei UI", 16, "bold"),
                               text=f"多点点击   {len(points)}/8    ·    左键添加至少 2 点    右键撤销    Enter 确认    Esc 取消")
            for i, (x, y) in enumerate(points, 1):
                canvas.create_oval(x-13, y-13, x+13, y+13, outline="#46fff1", width=4)
                canvas.create_text(x+24, y-20, text=str(i), fill="white", font=("Segoe UI", 15, "bold"))

        def add(e):
            if len(points) < 8 and (e.x, e.y) not in points:
                points.append((e.x, e.y))
                draw()

        def confirm(e):
            if len(points) >= 2:
                ready.extend(points)
                root.quit()

        canvas.bind("<Button-1>", add)
        canvas.bind("<Button-3>", lambda e: (points.pop(), draw()) if points else None)
        root.bind("<Return>", confirm)
        root.bind("<Escape>", lambda e: root.quit())
        root.after(60000, root.quit)
        draw()
        root.deiconify()
        root.focus_force()
        root.mainloop()
        if not ready:
            return "已取消，未点击。"
        root.withdraw()
        root.update()
        api = Windows()
        expected = [api.resolve(pt) for pt in ready]
        if not messagebox.askyesno("确认多点点击", f"向 {len(ready)} 个标记点各发送一次左键点击？\n"
                                   "请确保目标没有移动。此操作可能无法撤销。", parent=root, default="no"):
            return "已取消，未点击。"
        root.update()
        time.sleep(.12)
        count = dispatch(api, ready, expected)
        return f"已发送 {count}/{len(ready)} 组点击消息。部分程序可能忽略窗口消息。"
    finally:
        root.destroy()
