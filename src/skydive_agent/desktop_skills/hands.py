"""Local MediaPipe inference. No video frames are stored, displayed or sent to the host."""
import ctypes
import math
import os
import time
import tkinter as tk
from tkinter import messagebox

from . import InputError, use_packages


def direction(points):
    # Reject hands that aren't upright, partial hands and ambiguous finger poses.
    if len(points) != 21 or any(not (0 <= p.x <= 1 and 0 <= p.y <= 1) for p in points):
        return 0
    wrist = points[0]
    span = math.hypot(points[9].x - wrist.x, points[9].y - wrist.y)
    if span < .075 or wrist.y - points[9].y < span * .60:
        return 0
    states = []
    for tip in (8, 12, 16, 20):
        reach = (points[tip-2].y - points[tip].y) / span
        if -.05 < reach < .25:
            return 0
        states.append(reach >= .25)
    return {(True, False, False, False): -1, (True, True, False, False): 1}.get(tuple(states), 0)


class Hold:
    def __init__(self):
        self.current = 0
        self.since = self.last = 0.0

    def step(self, value, now):
        if self.current != value or now - self.last > .4:
            self.current, self.since = value, now
        self.last = now
        if value and now - self.since >= .48:
            self.since = now
            return value
        return 0


def hands(query):
    if query == "停止":
        return "手势滚动已停止。"
    if query:
        raise InputError("请单独说「开启手势」。")
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    camera = None
    try:
        if os.environ.get("MINISKYDIVE_CAMERA_APPROVED") != "1" and not messagebox.askokcancel("手势滚动",
                "本次使用默认摄像头 60 秒，仅在本机处理。\n"
                "将鼠标停在要滚动的页面。竖起食指向下滚动，竖起食指与中指向上滚动，放下手停止。\n"
                "点「停止」或按 Esc 结束。", parent=root, default="cancel"):
            return "已取消，未打开摄像头。"
        root.title("MiniSkydive · 手势")
        root.geometry("+30+60")
        root.configure(bg="#112337")
        label = tk.Label(root, text="正在启动摄像头…", fg="#5eead4", bg="#112337",
                         font=("Microsoft YaHei UI", 11), padx=14, pady=10)
        label.pack(side="left")
        tk.Button(root, text="停止", command=root.quit, padx=10).pack(side="right", padx=8)
        root.protocol("WM_DELETE_WINDOW", root.quit)
        root.bind("<Escape>", lambda e: root.quit())
        root.deiconify()
        root.update_idletasks()
        use_packages("hands")
        import cv2
        import mediapipe as mp
        camera = cv2.VideoCapture(0, cv2.CAP_DSHOW)
        if not camera.isOpened():
            raise InputError("未能打开默认摄像头，请检查权限或设备占用。")
        camera.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
        camera.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
        hold = Hold()
        error = []
        with mp.solutions.hands.Hands(max_num_hands=1, model_complexity=0,
                                      min_detection_confidence=.75, min_tracking_confidence=.7) as tracker:
            deadline = time.monotonic() + 60

            def tick():
                if time.monotonic() >= deadline or ctypes.windll.user32.GetAsyncKeyState(0x1B) & 0x8000:
                    root.quit()
                    return
                try:
                    ok, frame = camera.read()
                    if not ok:
                        raise RuntimeError
                    result = tracker.process(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
                    detected = result.multi_hand_landmarks
                    current = direction(detected[0].landmark) if detected else 0
                    now = time.monotonic()
                    step = hold.step(current, now)
                    if step and now < deadline:
                        ctypes.windll.user32.mouse_event(0x0800, 0, 0, 120 * step, 0)
                    state = {0: "暂停", 1: "向上", -1: "向下"}[current]
                    label.configure(text=f"摄像头开启  ·  {state}  ·  {max(0, math.ceil(deadline-now))} 秒")
                    root.after(50, tick)
                except Exception:
                    error.append("相机读取或手势识别失败，已停止。")
                    root.quit()
            root.after(10, tick)
            root.mainloop()
        if error:
            raise InputError(error[0])
        return "手势滚动已结束，摄像头已释放。"
    finally:
        if camera is not None:
            camera.release()
        root.destroy()
