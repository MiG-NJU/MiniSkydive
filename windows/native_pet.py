"""Private child-process transport to KeyCat Slim. No OS input monitoring."""
from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
from pathlib import Path


class NativePet:
    def __init__(self, executable):
        self.events = queue.SimpleQueue()
        self.commands = queue.Queue()
        self.lock = threading.Lock()
        self.pending_pose = None
        self.last_pose = None
        self.acks = {}
        self.ready = False
        self.closed = False
        self.started = time.monotonic()
        self.rect = None
        self.process = subprocess.Popen(
            [str(executable), "--miniskydive"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            bufsize=1,
        )
        threading.Thread(target=self._read, daemon=True, name="pet-reader").start()
        threading.Thread(target=self._write, daemon=True, name="pet-writer").start()

    @classmethod
    def launch(cls):
        default = Path(__file__).resolve().parent / "keycat" / "MiniSkydivePet.exe"
        executable = Path(os.environ.get("MINISKYDIVE_PET_EXE", str(default)))
        if os.name != "nt" or not executable.is_file():
            return None
        try:
            return cls(executable)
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
        down = pose.get("down", set())
        message = {"kind": "pose", "state": state, "point": point,
                   "left_key": ord("F") in down, "right_key": ord("J") in down,
                   "on_mouse": pose.get("on_mouse", False),
                   "mouse_down": pose.get("mouse_click", False),
                   "mouse_x": round(pose.get("mouse_nx", 0), 3),
                   "mouse_y": round(pose.get("mouse_ny", 0), 3)}
        with self.lock:
            if message != self.last_pose:
                self.pending_pose = message
                self.last_pose = message

    def passthrough(self, enabled):
        """Synchronise click-through before dispatching a real Agent mouse command."""
        if not self.ready or self.closed:
            return
        ident = time.monotonic_ns()
        ack = threading.Event()
        with self.lock:
            self.acks[ident] = ack
        try:
            self.commands.put({"kind": "passthrough", "enabled": enabled, "id": ident})
            if enabled and not ack.wait(.18):
                # A frozen renderer must not intercept the Agent's real click.
                self.close()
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
                self.ready = True
            elif kind == "exit":
                self.ready = False
            events.append(event)
        if not self.ready and time.monotonic() - self.started > 8:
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
