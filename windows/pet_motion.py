"""Agent-only animation events; no keyboard hooks, cursor polling or input injection."""
from __future__ import annotations

import math
import time
from collections import deque

MOUSE = {"move", "click", "right_click", "double_click", "drag", "scroll",
         "mouse_down", "mouse_up", "stroke", "circle", "ellipse"}
KEYBOARD = {"type", "press", "hotkey"}


def action_event(command, action_id, point):
    """Map command coordinates using the same transform as the executor.

    Keep only animation metadata, never typed text or actual key contents.
    """
    verb, args = command.verb, command.args
    event = {"id": action_id, "verb": verb}
    if verb not in MOUSE | KEYBOARD | {"wait"}:
        return None
    try:
        if verb == "drag":
            event["point"] = point(args["x1"], args["y1"])
            event["end"] = point(args["x2"], args["y2"])
        elif verb == "stroke":
            pts = args.get("points", [])
            if pts:
                event["point"] = point(*pts[0])
                event["end"] = point(*pts[-1])
        elif verb in ("circle", "ellipse"):
            event["point"] = point(args["cx"], args["cy"])
        elif verb in MOUSE:
            event["point"] = point(args["x"], args["y"])
        if verb == "click" and args.get("button") == "right":
            event["verb"] = "right_click"
        if verb == "scroll":
            event["direction"] = 1 if args.get("dy", 0) >= 0 else -1
        if verb == "type":
            event["count"] = min(24, len(str(args.get("text", ""))))
    except (KeyError, ValueError, TypeError, OverflowError):
        return None
    return event


class PetMotion:
    """Turn command start/end events into short, readable, non-blocking poses."""
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.state = "idle"
        self.queue = deque(maxlen=8)
        self.current = None
        self.target = None
        self.look = (0., 0.)
        self.mouse = (0., 0.)
        self.arms = (.75, .75)
        self.held = False
        self.since = clock()
        self.blocked = False

    def begin(self):
        self.phase("idle")
        self.blocked = False
        self.phase("thinking")

    def interrupt(self):
        # Late events can outlive a stop request, even after the idle timeout.
        self.blocked = True
        self.phase("stopped")

    def phase(self, state):
        if state == self.state:
            return
        self.state, self.since = state, self.clock()
        if state in ("idle", "stopped", "error", "done"):
            self.queue.clear()
            self.current = self.target = None
            self.held = False
            self.arms = (.75, .75)
            if state != "idle":
                self.blocked = True

    def start(self, event):
        if not event or self.blocked:
            return
        # Keep up with fast bursts instead of replaying stale mouse positions.
        if event["verb"] == "move" and self.queue and self.queue[-1]["verb"] == "move":
            self.queue.pop()
        if self.current and self.current["finished"]:
            self.current["superseded"] = True
        self.phase("working")
        self.queue.append(dict(event, finished=False))

    def end(self, action_id, ok=True):
        for event in ([self.current] if self.current else []) + list(self.queue):
            if event["id"] == action_id:
                event["finished"] = True
                if not ok:
                    event["failed"] = True
                break

    @staticmethod
    def _clamp(value):
        return max(-1., min(1., value))

    def pose(self, center, screen):
        now = self.clock()
        if self.current is None and self.queue:
            self.current = self.queue.popleft()
            self.current["started"] = now
        event = self.current
        left = right = .75
        on_mouse = self.held
        clicking = self.held
        action = "mouse_down" if self.held else None
        heat = 0.
        if event:
            verb = event["verb"]
            t = now - event["started"]
            duration = {"double_click": .44, "drag": .32, "stroke": .35,
                        "scroll": .32, "move": .18, "wait": 0,
                        "type": min(1.1, .22 + .055 * event.get("count", 1))}.get(verb, .22)
            if event.get("superseded") or self.queue:
                duration = min(duration, .10)
            if event.get("failed"):
                self.held = on_mouse = clicking = False
                action = None
                duration = 0.
            if "point" in event and not event.get("failed"):
                self.target = event["point"]
                if "end" in event:
                    fraction = min(1., t / max(.01, duration))
                    self.target = tuple(a+(b-a)*fraction for a,b in zip(event["point"], event["end"]))
            if not event.get("failed"):
                if verb in MOUSE:
                    on_mouse, action = True, verb
                    if verb == "mouse_down":
                        self.held = True
                    elif verb == "mouse_up":
                        self.held = False
                    clicking = self.held or verb in ("drag", "stroke", "circle", "ellipse")
                    if verb in ("click", "right_click"):
                        clicking = t < .15
                    elif verb == "double_click":
                        clicking = t < .12 or .22 <= t < .34
                    elif verb == "scroll":
                        clicking = int(t / .08) % 2 == 0
                elif verb in KEYBOARD:
                    heat = .35
                    phase = int(t / .09)
                    if verb == "hotkey":
                        left = right = 0.
                    elif verb == "press":
                        if t < .14:
                            left = 0.
                    elif phase % 2 == 0:
                        left = 0.
                    else:
                        right = 0.
            if event["finished"] and t >= duration or t > 30:
                self.current = None
        if self.target and self.state not in ("idle", "error", "stopped"):
            dx, dy = self.target[0]-center[0], self.target[1]-center[1]
            span = max(60., math.hypot(dx, dy))
            gaze = (self._clamp(dx/span), self._clamp(dy/span))
            mouse = (self._clamp(2*self.target[0]/max(1,screen[0])-1),
                     self._clamp(2*self.target[1]/max(1,screen[1])-1))
        else:
            gaze = mouse = (0., 0.)
        if self.state == "thinking" and event is None and not self.held:
            gaze = (self._clamp(gaze[0] + .16*math.sin((now-self.since)*2)),
                    self._clamp(gaze[1] - .12))
        self.look = tuple(a+(b-a)*.32 for a,b in zip(self.look,gaze))
        self.mouse = tuple(a+(b-a)*.4 for a,b in zip(self.mouse,mouse))
        self.arms = tuple(a+(b-a)*(.7 if b<a else .32) for a,b in zip(self.arms,(left,right)))
        if action == "scroll" and event:
            my = self._clamp(self.mouse[1] + event["direction"]*.15*math.sin((now-event["started"])*36))
        else:
            my = self.mouse[1]
        age = now-self.since
        done = self.state == "done" and age < 1.3
        if self.state in ("done", "stopped", "error") and age >= 1.3 and not self.queue and not self.current:
            self.phase("idle")
        return dict(left=self.arms[0], right=self.arms[1], look_x=self.look[0],
                    look_y=self.look[1], on_mouse=on_mouse, mouse_click=clicking,
                    mouse_action=action, direction=event.get("direction", 1) if event else 1,
                    mouse_nx=self.mouse[0], mouse_ny=my,
                    heat=heat, tail=age*8 if done else (now*4 if event and heat else 0),
                    eye=.1 if age % 4.7 > 4.55 else 1.,
                    sleeping=self.state == "idle" and age > 15,
                    down=({ord("F")} if left == 0 else set()) | ({ord("J")} if right == 0 else set()))
