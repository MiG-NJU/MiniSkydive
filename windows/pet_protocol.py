"""Stable, privacy-conscious event contract between MiniSkydive and its pet runtime.

This module deliberately does not depend on KuroCat or a particular renderer.  It
turns Agent events into a small JSONL-friendly protocol so the renderer can be
replaced without coupling it to the Agent implementation.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import time
from typing import Any


class PetStatus(str, Enum):
    IDLE = "idle"
    LISTENING = "listening"
    THINKING = "thinking"
    WORKING = "working"
    WAITING = "waiting"
    DONE = "done"
    ERROR = "error"
    PAUSED = "paused"
    OFFLINE = "offline"


class PetAction(str, Enum):
    CLICK = "click"
    DOUBLE_CLICK = "double_click"
    RIGHT_CLICK = "right_click"
    MOVE = "move"
    DRAG = "drag"
    TYPE = "type"
    PRESS = "press"
    SCROLL = "scroll"
    PASTE = "paste"


@dataclass(frozen=True)
class ScreenTarget:
    """A physical desktop coordinate, not a Tk/renderer-local coordinate."""

    x: int
    y: int
    monitor_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"x": int(self.x), "y": int(self.y), "space": "physical_screen"}
        if self.monitor_id:
            result["monitor_id"] = self.monitor_id
        return result


class PetEventMapper:
    """Map MiniSkydive task/action events to renderer-neutral pet events.

    Deliberately excludes typed text, clipboard contents, screenshots, audio,
    and arbitrary Agent payloads. A renderer only needs status, action and
    physical target coordinates to animate the pet.
    """

    VERSION = 1

    def _event(self, kind: str, **payload: Any) -> dict[str, Any]:
        return {
            "version": self.VERSION,
            "kind": kind,
            "timestamp_ms": time.time_ns() // 1_000_000,
            **payload,
        }

    def status(
        self,
        status: PetStatus | str,
        *,
        session_id: str = "default",
    ) -> dict[str, Any]:
        value = status.value if isinstance(status, PetStatus) else str(status).lower()
        allowed = {item.value for item in PetStatus}
        if value not in allowed:
            value = PetStatus.IDLE.value
        return self._event("status", status=value, session_id=str(session_id))

    def action(
        self,
        action: PetAction | str,
        *,
        target: ScreenTarget | None = None,
        session_id: str = "default",
    ) -> dict[str, Any]:
        value = action.value if isinstance(action, PetAction) else str(action).lower()
        allowed = {item.value for item in PetAction}
        if value not in allowed:
            value = "unknown"
        event = self._event("action", action=value, session_id=str(session_id))
        if target is not None:
            event["target"] = target.to_dict()
        # Never forward key names, typed characters, clipboard data or tool args.
        return event

    def gaze(
        self,
        target: ScreenTarget | None,
        *,
        session_id: str = "default",
    ) -> dict[str, Any]:
        event = self._event("gaze", session_id=str(session_id))
        event["target"] = target.to_dict() if target is not None else None
        return event

    def feedback(
        self,
        outcome: str,
        *,
        session_id: str = "default",
    ) -> dict[str, Any]:
        value = str(outcome).lower()
        if value not in {"success", "failure", "cancelled", "needs_confirmation"}:
            value = "info"
        return self._event("feedback", outcome=value, session_id=str(session_id))


def screen_target_to_gaze(
    target: ScreenTarget,
    window_rect: tuple[int, int, int, int],
) -> tuple[float, float]:
    """Convert physical screen coordinates to clamped renderer gaze coordinates.

    window_rect is (left, top, right, bottom) in the same physical coordinate
    space. Negative monitor origins are valid and intentionally preserved.
    """
    left, top, right, bottom = (int(v) for v in window_rect)
    width = max(1, right - left)
    height = max(1, bottom - top)
    nx = ((target.x - left) / width) * 2.0 - 1.0
    ny = ((target.y - top) / height) * 2.0 - 1.0
    return (max(-1.0, min(1.0, nx)), max(-1.0, min(1.0, ny)))
