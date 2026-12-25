"""Private child-process transport to the embedded KuroCat renderer. No OS input monitoring."""
from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
from pathlib import Path


if __package__:
    from .pet_protocol import PetEventMapper, ScreenTarget, screen_target_to_gaze
else:
    from pet_protocol import PetEventMapper, ScreenTarget, screen_target_to_gaze


RENDERER = Path(__file__).resolve().parent / "kurocat" / "out" / "MiniSkydiveKuro.exe"


# Only ship trusted renderers. Settings contain a stable ID, never an executable path.
# Each child must identify itself with the same ID in its ready handshake.
PET_MODELS = {key: (label, RENDERER) for key, label in (
    ("black", "小黑猫"), ("ragdoll", "布偶猫"), ("orange-tabby", "大橘猫"),
    ("calico", "三花猫"), ("tuxedo", "奶牛猫"), ("siamese", "暹罗猫"),
    ("dafeiyu", "大肥鱼"),
)}
KEYBOARDS = {"65": "65%", "98": "98 键", "108": "108 键", "macbook": "MacBook"}


class NativePet:
    STARTUP_TIMEOUT = 15

    def __init__(self, executable, skin="black", keyboard="65"):
        self.skin = skin
        self.events = queue.SimpleQueue()
        self.commands = queue.Queue()
        self.lock = threading.Lock()
        self.pending_pose = None
        self.last_pose = None
        self.mapper = PetEventMapper()
        self.pointer_active = False
        self.acks = {}
        self.ready = False
        self.closed = False
        self.started = time.monotonic()
        self.rect = None
        self.process = subprocess.Popen(
            [str(executable), "--miniskydive", skin, keyboard],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            # Keep service tokens and provider keys out of the WebView2 process tree.
            env={k: v for k, v in os.environ.items() if k.upper() in {
                "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "TEMP", "TMP", "USERPROFILE",
                "LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
                "PROGRAMW6432", "PROCESSOR_ARCHITECTURE", "COMSPEC", "USERNAME",
            }},
            bufsize=1,
        )
        threading.Thread(target=self._read, daemon=True, name="pet-reader").start()
        threading.Thread(target=self._write, daemon=True, name="pet-writer").start()

    @classmethod
    def launch(cls, skin="black", keyboard="65"):
        if os.name != "nt" or skin not in PET_MODELS or keyboard not in KEYBOARDS:
            return None
        executable = PET_MODELS[skin][1]
        if not executable.is_file():
            return None
        try:
            return cls(executable, skin, keyboard)
        except OSError:
            return None

    def _read(self):
        try:
            for line in self.process.stdout:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("kind") == "ack":
                    with self.lock:
                        ack = self.acks.get(event.get("id"))
                    if ack:
                        ack.set()
                else:
                    self.events.put(event)
        except (OSError, ValueError):
            pass
        finally:
            self.events.put({"kind": "exit"})

    def _write(self):
        # Pose updates coalesce; safety-critical passthrough controls never do.
        try:
            while not self.closed:
                try:
                    message = self.commands.get(timeout=.015)
                except queue.Empty:
                    with self.lock:
                        message, self.pending_pose = self.pending_pose, None
                    if message is None:
                        continue
                self.process.stdin.write(json.dumps(message, separators=(",", ":")) + "\n")
                self.process.stdin.flush()
                if message["kind"] == "quit":
                    return
        except (OSError, ValueError):
            self.events.put({"kind": "exit"})

    def pose(self, state, point, pose):
        if not self.ready or self.closed:
            return
        down = pose.get("down", set())
        target = ScreenTarget(*map(round, point)) if point is not None else None
        gaze = screen_target_to_gaze(target, self.rect) if target and self.rect else None
        action = self.mapper.action(pose.get("mouse_action"))["action"]
        message = {
            "kind": "pose", "version": self.mapper.VERSION,
            "state": self.mapper.status(state)["status"], "action": action,
            "point": (target.x, target.y) if target else None, "gaze": gaze,
            "left_key": ord("F") in down, "right_key": ord("J") in down,
            "on_mouse": bool(pose.get("on_mouse")),
            "mouse_down": bool(pose.get("mouse_click")) and action != "scroll",
            "direction": 1 if pose.get("direction", 1) >= 0 else -1,
            "mouse_x": round(pose.get("mouse_nx", 0), 3),
            "mouse_y": round(pose.get("mouse_ny", 0), 3),
        }
        with self.lock:
            if message != self.last_pose:
                self.pending_pose = message
                self.last_pose = message

    def passthrough(self, enabled):
        """Synchronise click-through before dispatching a real Agent mouse command."""
        ident = time.monotonic_ns()
        ack = threading.Event()
        with self.lock:
            self.pointer_active = enabled
            # The window is created click-through. Do not unlock it mid-command.
            if not self.ready or self.closed:
                return True
            if enabled:
                self.acks[ident] = ack
            self.commands.put({"kind": "passthrough", "enabled": enabled, "id": ident})
        try:
            if enabled and not ack.wait(.35):
                self.close()
                return False
            return True
        finally:
            with self.lock:
                self.acks.pop(ident, None)

    def poll(self):
        events = []
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            kind = event.get("kind")
            rect = event.get("rect")
            if isinstance(rect, list) and len(rect) == 4 and all(isinstance(v, int) for v in rect):
                self.rect = tuple(rect)
            if kind == "ready":
                if event.get("version") != self.mapper.VERSION or event.get("skin") != self.skin or not self.rect:
                    self.close()
                    continue
                with self.lock:
                    self.ready = True
                    if not self.pointer_active:
                        self.commands.put({"kind": "passthrough", "enabled": False, "id": 0})
            elif kind == "exit":
                self.ready = False
            events.append(event)
        if not self.ready and time.monotonic() - self.started > self.STARTUP_TIMEOUT:
            self.close()
        return events

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.ready = False
        # Closing the private input pipe causes the native loop to exit.
        # terminate() also handles a stalled GPU renderer without waiting on Tk.
        if self.process.poll() is None:
            try:
                self.process.terminate()
            except OSError:
                pass
