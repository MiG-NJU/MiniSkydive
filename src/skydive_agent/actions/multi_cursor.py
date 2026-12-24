"""User-configurable multiple virtual cursors with coordinated task arbitration.

macOS exposes a single system pointer, so this module implements *logical* multi-mouse
support: N independently tracked virtual cursors (each with its own label, color,
position and task binding) share the real pointer through a safe serialization arbiter.

Key guarantees:
  - At most one virtual cursor owns the real pointer at any instant.
  - A held mouse button (drag / mouse_down) pins ownership until mouse_up.
  - Coordinated plans execute in phases with a barrier between phases, so multiple
    cursor-bound sub-tasks interleave without fighting over the pointer.
  - When `cursor_count == 1` and no `cursor_id` is supplied, behavior is identical
    to the original single-cursor runtime.
"""
from __future__ import annotations

import asyncio
import heapq
import itertools
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from ..types import ActionCommand, ActionResult, ScreenFrame
from .executor import ActionExecutor

MAX_CURSORS = 8
MIN_CURSORS = 1

# Distinct high-contrast colors for virtual cursor overlays (CSS + AppKit hex).
CURSOR_PALETTE: tuple[tuple[str, int], ...] = (
    ("#0EA5E9", 0x0EA5E9),  # M1 sky blue (original AI cursor color)
    ("#F97316", 0xF97316),  # M2 orange
    ("#22C55E", 0x22C55E),  # M3 green
    ("#A855F7", 0xA855F7),  # M4 purple
    ("#F43F5E", 0xF43F5E),  # M5 rose
    ("#EAB308", 0xEAB308),  # M6 amber
    ("#14B8A6", 0x14B8A6),  # M7 teal
    ("#EC4899", 0xEC4899),  # M8 pink
)

SCHEDULERS = ("priority", "round_robin", "lock")

# Keyboard verbs are grouped with the click that precedes them so a
# "click cell -> type value -> press return" write is an atomic gesture: no other
# cursor can steal keyboard focus in the middle of it.
KEYBOARD_VERBS = frozenset({"type", "press", "hotkey"})

# Verbs that target a screen coordinate and can therefore be spread across virtual cursors.
POINTER_VERBS = frozenset({
    "move", "click", "double_click", "right_click", "triple_click",
    "drag", "scroll", "mouse_down", "mouse_up", "stroke", "circle", "ellipse",
})

CursorMoveCallback = Callable[[int, str, str, float, float, str], Awaitable[None] | None]
CursorConfigCallback = Callable[[int, str, bool], Awaitable[None] | None]


@dataclass
class VirtualCursor:
    """State of one logical virtual mouse."""

    cursor_id: int
    label: str
    color_css: str
    color_hex: int
    state: str = "idle"  # idle | active | waiting | blocked | done
    task_id: str = ""
    x: float = 0.0
    y: float = 0.0
    action_count: int = 0
    last_used_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "cursor_id": self.cursor_id,
            "label": self.label,
            "color": self.color_css,
            "color_hex": self.color_hex,
            "state": self.state,
            "task_id": self.task_id,
            "x": round(self.x, 2),
            "y": round(self.y, 2),
            "action_count": self.action_count,
            "last_used_at": round(self.last_used_at, 3) if self.last_used_at else 0.0,
        }


@dataclass(order=True)
class _QueuedAction:
    order: int
    priority: int
    cursor_id: int
    verb: str
    args: dict[str, Any]
    task_id: str
    future: asyncio.Future[ActionResult] = field(compare=False)
    executor: ActionExecutor = field(compare=False)  # type: ignore[assignment]
    frame: ScreenFrame | None = field(default=None, compare=False)
    raw: str = field(default="", compare=False)


class MultiCursorArbiter:
    """Arbitrates actions from N virtual cursors onto the single real macOS pointer."""

    def __init__(
        self,
        *,
        count: int = 1,
        scheduler: str = "priority",
        enabled: bool = True,
        on_cursor_move: CursorMoveCallback | None = None,
        on_config_changed: CursorConfigCallback | None = None,
    ) -> None:
        self.enabled = enabled
        self.scheduler = scheduler if scheduler in SCHEDULERS else "priority"
        self._seq = itertools.count()
        self._lock: asyncio.Lock | None = None
        self._draining = False
        self._queue: list[_QueuedAction] = []
        self._rr_cursor = -1  # first round-robin pick starts at cursor 0
        self._auto_cursor = -1  # round-robin auto-assignment for unlabeled actions
        self._button_held_by: int | None = None
        self._active_cursor_id: int = 0
        self._on_cursor_move = on_cursor_move
        self._on_config_changed = on_config_changed
        self._cursors: dict[int, VirtualCursor] = {}
        self._set_count(count, notify=False)

    # ---------------------------------------------------------------- config
    def _make_cursor(self, cid: int) -> VirtualCursor:
        css, hex_val = CURSOR_PALETTE[cid % len(CURSOR_PALETTE)]
        return VirtualCursor(cursor_id=cid, label=f"M{cid + 1}", color_css=css, color_hex=hex_val)

    def _set_count(self, count: int, *, notify: bool = True) -> None:
        try:
            n = max(MIN_CURSORS, min(MAX_CURSORS, int(count)))
        except (TypeError, ValueError):
            n = 1
        for cid in list(self._cursors.keys()):
            if cid >= n:
                del self._cursors[cid]
        for cid in range(n):
            if cid not in self._cursors:
                self._cursors[cid] = self._make_cursor(cid)
        self._active_cursor_id = min(self._active_cursor_id, n - 1)
        if notify and self._on_config_changed:
            self._notify(self._on_config_changed(n, self.scheduler, self.enabled))

    @staticmethod
    def _notify(awaitable: Awaitable[None] | None) -> None:
        if awaitable is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(_safe_await(awaitable))

    def configure(
        self,
        *,
        count: int | None = None,
        scheduler: str | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any]:
        if count is not None:
            self._set_count(count, notify=False)
        if scheduler is not None and scheduler in SCHEDULERS:
            self.scheduler = scheduler
        if enabled is not None:
            self.enabled = bool(enabled)
        if self._on_config_changed:
            self._notify(self._on_config_changed(len(self._cursors), self.scheduler, self.enabled))
        self.sync_all_cursors(home=True)
        return self.snapshot()

    def sync_all_cursors(self, *, home: bool = False) -> None:
        """Broadcast every cursor's position so the overlay can render all of them persistently."""
        if not self._on_cursor_move:
            return
        for cid, cur in sorted(self._cursors.items()):
            if home and cur.x == 0.0 and cur.y == 0.0:
                # Spread unused cursors across distinct home slots to avoid stacking.
                col = cid % 3
                row = cid // 3
                cur.x = 2200.0 + col * 2800.0
                cur.y = 2200.0 + row * 2800.0
            self._notify(
                self._on_cursor_move(cur.cursor_id, cur.label, cur.color_css, cur.x, cur.y, "sync")
            )

    def _preview_phase(self, actions: list[dict[str, Any]]) -> None:
        """Move all cursors in a phase simultaneously before serializing pointer injection."""
        if not self._on_cursor_move:
            return
        seen: set[int] = set()
        for a in actions:
            if not isinstance(a, dict):
                continue
            cid = self.cursor_for(a.get("cursor_id")).cursor_id
            if cid in seen:
                continue
            pos = self._extract_position(str(a.get("verb") or ""), a.get("args") or {})
            if pos is None:
                continue
            seen.add(cid)
            cur = self._cursors[cid]
            cur.x, cur.y = pos
            if cur.state in ("idle", "done"):
                cur.state = "waiting"
            self._notify(
                self._on_cursor_move(cur.cursor_id, cur.label, cur.color_css, cur.x, cur.y, "preview")
            )

    def bind_task(self, cursor_id: int, task_id: str) -> None:
        cur = self._cursors.get(cursor_id)
        if cur is not None:
            cur.task_id = task_id
            if cur.state == "idle":
                cur.state = "waiting"
        for cid, c in self._cursors.items():
            if cid != cursor_id and c.task_id == task_id:
                c.task_id = ""

    def release_task(self, cursor_id: int) -> None:
        cur = self._cursors.get(cursor_id)
        if cur is not None:
            cur.task_id = ""
            if cur.state in ("done", "waiting", "active"):
                cur.state = "idle"

    def snapshot(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "count": len(self._cursors),
            "scheduler": self.scheduler,
            "active_cursor_id": self._active_cursor_id,
            "button_held_by": self._button_held_by,
            "queued": len(self._queue),
            "cursors": [self._cursors[cid].to_dict() for cid in sorted(self._cursors)],
        }

    def cursor_for(self, cursor_id: int | None) -> VirtualCursor:
        cid = int(cursor_id or 0)
        if cid not in self._cursors:
            cid = 0
        return self._cursors[cid]

    def assign_cursor(self, cmd: ActionCommand) -> int:
        """Resolve (and stamp) the virtual cursor that owns an action.

        Explicit `@MN` / `cursor_id` bindings always win. Otherwise, when multiple
        cursors are configured, consecutive pointer actions are automatically fanned
        out round-robin across M1..MN so a single voice command can drive all cursors
        concurrently without requiring the model to emit explicit prefixes.
        """
        n = len(self._cursors)
        raw = cmd.args.get("cursor_id")
        if raw is not None:
            try:
                cid = int(raw)
            except (TypeError, ValueError):
                cid = 0
            if cid in self._cursors:
                cmd.args["cursor_id"] = cid
                return cid
        if not self.enabled or n <= 1:
            cmd.args["cursor_id"] = 0
            return 0
        if cmd.verb.lower() in POINTER_VERBS:
            self._auto_cursor = (self._auto_cursor + 1) % n
            cid = self._auto_cursor
        else:
            # Keyboard / speech / wait actions follow whichever cursor is active.
            cid = self._active_cursor_id
        cmd.args["cursor_id"] = cid
        return cid

    def _preview_queued(self) -> None:
        """Start gliding all queued cursors toward their targets at the same time."""
        if not self._on_cursor_move or len(self._cursors) <= 1 or not self._queue:
            return
        seen: set[int] = set()
        for item in self._queue[:8]:
            if item.cursor_id in seen:
                continue
            pos = self._extract_position(item.verb, item.args)
            if pos is None:
                continue
            seen.add(item.cursor_id)
            cur = self._cursors[item.cursor_id]
            cur.x, cur.y = pos
            if cur.state in ("idle", "done"):
                cur.state = "waiting"
            self._notify(
                self._on_cursor_move(
                    cur.cursor_id, cur.label, cur.color_css, cur.x, cur.y, "preview"
                )
            )

    # ------------------------------------------------------------- execution
    @staticmethod
    def _extract_position(verb: str, args: dict[str, Any]) -> tuple[float, float] | None:
        try:
            if "x" in args and "y" in args:
                return float(args["x"]), float(args["y"])
            if "x2" in args and "y2" in args:
                return float(args["x2"]), float(args["y2"])
            if "cx" in args and "cy" in args:
                return float(args["cx"]), float(args["cy"])
            if verb == "drag" and "points" in args and args["points"]:
                p = args["points"][-1]
                return float(p[0]), float(p[1])
        except (TypeError, ValueError, IndexError, KeyError):
            return None
        return None

    def _top_idx(self) -> int:
        return min(
            range(len(self._queue)),
            key=lambda i: (-self._queue[i].priority, self._queue[i].order),
        )

    def _pick_next(self) -> _QueuedAction:
        if self.scheduler == "priority":
            return self._queue.pop(self._top_idx())
        if self.scheduler == "lock":
            # Drain the active cursor's queue first to minimize pointer teleports.
            for i, item in enumerate(self._queue):
                if item.cursor_id == self._active_cursor_id:
                    return self._queue.pop(i)
            return self._queue.pop(self._top_idx())
        # round_robin: prefer the next cursor in circular order, fall back to highest priority.
        n = len(self._cursors)
        for step in range(1, n + 1):
            want = (self._rr_cursor + step) % n
            for i, item in enumerate(self._queue):
                if item.cursor_id == want:
                    self._rr_cursor = want
                    return self._queue.pop(i)
        item = self._queue.pop(self._top_idx())
        self._rr_cursor = item.cursor_id
        return item

    def _pick_rr_gesture(self) -> list["_QueuedAction"]:
        """Round-robin pick a cursor and take its whole contiguous gesture.

        A gesture is the cursor's next action plus any immediately following
        keyboard actions (type/press/hotkey), so e.g. `click -> type -> press`
        runs atomically for that cursor while cursors take turns fairly.
        """
        n = len(self._cursors)
        want_cur: int | None = None
        for step in range(1, n + 1):
            want = (self._rr_cursor + step) % n
            if any(it.cursor_id == want for it in self._queue):
                want_cur = want
                self._rr_cursor = want
                break
        if want_cur is None:
            item = self._queue.pop(self._top_idx())
            self._rr_cursor = item.cursor_id
            return [item]
        first = next(it for it in self._queue if it.cursor_id == want_cur)
        self._queue.remove(first)
        group = [first]
        while True:
            nxt = next((it for it in self._queue if it.cursor_id == want_cur), None)
            if nxt is None or nxt.verb.lower() not in KEYBOARD_VERBS:
                break
            self._queue.remove(nxt)
            group.append(nxt)
        return group

    def _enqueue(
        self,
        cursor_id: int | None,
        verb: str,
        args: dict[str, Any],
        *,
        executor: ActionExecutor,
        frame: ScreenFrame | None = None,
        priority: int = 0,
        task_id: str = "",
        raw: str = "",
    ) -> asyncio.Future[ActionResult]:
        cur = self.cursor_for(cursor_id)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[ActionResult] = loop.create_future()
        item = _QueuedAction(
            order=next(self._seq),
            priority=int(priority),
            cursor_id=cur.cursor_id,
            verb=verb,
            args=dict(args),
            task_id=task_id or cur.task_id,
            future=fut,
            executor=executor,
            frame=frame,
            raw=raw,
        )
        self._queue.append(item)
        if cur.state in ("idle", "done"):
            cur.state = "waiting"
        self._preview_queued()
        return fut

    async def submit(
        self,
        cursor_id: int | None,
        verb: str,
        args: dict[str, Any],
        *,
        executor: ActionExecutor,
        frame: ScreenFrame | None = None,
        priority: int = 0,
        task_id: str = "",
        raw: str = "",
    ) -> ActionResult:
        """Queue one cursor-bound action and await its serialized execution."""
        cur = self.cursor_for(cursor_id)
        if not self.enabled and cur.cursor_id != 0:
            return ActionResult(
                command=ActionCommand(verb=verb, args=dict(args), raw=f"{verb} {args}"),
                ok=False,
                error="multi_cursor is disabled",
            )
        fut = self._enqueue(
            cursor_id, verb, args,
            executor=executor, frame=frame, priority=priority, task_id=task_id, raw=raw,
        )
        self._drain()
        return await fut

    async def submit_batch(
        self,
        actions: list[dict[str, Any]],
        *,
        executor: ActionExecutor,
        frame: ScreenFrame | None = None,
    ) -> list[ActionResult]:
        """Enqueue a whole phase at once so the scheduler can order all actions fairly."""
        futures: list[asyncio.Future[ActionResult]] = []
        for a in actions:
            verb = str(a.get("verb") or "").strip()
            if not verb:
                continue
            futures.append(
                self._enqueue(
                    a.get("cursor_id", 0),
                    verb,
                    a.get("args") or {},
                    executor=executor,
                    frame=frame,
                    priority=int(a.get("priority", 0)),
                    task_id=str(a.get("task_id") or ""),
                )
            )
        self._drain()
        return list(await asyncio.gather(*futures)) if futures else []

    def _ensure_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def _drain(self) -> None:
        if not self._queue or self._draining:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._draining = True
        loop.create_task(self._drain_safe())

    async def _drain_safe(self) -> None:
        try:
            await self._drain_loop()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            for item in list(self._queue):
                if not item.future.done():
                    item.future.set_exception(exc)
            self._queue.clear()
            print(f"[multi_cursor] arbiter error: {exc}", file=sys.stderr)
        finally:
            self._draining = False
            if self._queue:
                self._drain()

    def _prepare_item(self, item: "_QueuedAction", cur: VirtualCursor) -> ActionCommand:
        for c in self._cursors.values():
            if c.state == "active" and c.cursor_id != cur.cursor_id:
                c.state = "waiting"
        self._active_cursor_id = cur.cursor_id
        cur.state = "active"

        pos = self._extract_position(item.verb, item.args)
        if pos is not None:
            cur.x, cur.y = pos
        cur.action_count += 1
        cur.last_used_at = time.time()
        if item.task_id:
            cur.task_id = item.task_id

        if self._on_cursor_move and pos is not None:
            self._notify(
                self._on_cursor_move(
                    cur.cursor_id, cur.label, cur.color_css, cur.x, cur.y, item.verb
                )
            )

        clean_args = {
            k: v for k, v in item.args.items()
            if k not in ("cursor_id", "task_id", "priority")
        }
        return ActionCommand(
            verb=item.verb,
            args=clean_args,
            raw=item.raw or f"{cur.label}:{item.verb} {clean_args}",
        )

    async def _drain_loop(self) -> None:
        while True:
            async with self._ensure_lock():
                if not self._queue:
                    return
                # A held button pins the owning cursor until mouse_up / drag end.
                if self._button_held_by is not None:
                    pinned = [
                        i for i, item in enumerate(self._queue)
                        if item.cursor_id == self._button_held_by
                    ]
                    if not pinned:
                        # Cannot run other cursors while a button is held; wait for the
                        # next mouse_up from the same cursor (usually already in flight).
                        return
                    items = [self._queue.pop(pinned[0])]
                elif self.scheduler == "round_robin":
                    # Take the cursor's whole click+type+press gesture atomically.
                    items = self._pick_rr_gesture()
                else:
                    items = [self._pick_next()]

                cur = self.cursor_for(items[0].cursor_id)
                prepared = [(item, self._prepare_item(item, cur)) for item in items]

            # Release the arbitration lock while the physical pointer action runs;
            # _button_held_by prevents any other cursor from taking over mid-drag.
            # All items in a gesture belong to the same cursor and run back-to-back.
            for item, cmd in prepared:
                result: ActionResult
                try:
                    if item.verb in ("mouse_down", "drag", "stroke", "circle", "ellipse"):
                        self._button_held_by = cur.cursor_id
                    result = await item.executor.execute(cmd, item.frame)
                except Exception as exc:
                    result = ActionResult(command=cmd, ok=False, error=str(exc))
                    if item.verb in ("mouse_down", "drag", "stroke", "circle", "ellipse"):
                        if self._button_held_by == cur.cursor_id:
                            self._button_held_by = None
                finally:
                    if item.verb in ("mouse_up", "drag", "stroke", "circle", "ellipse"):
                        if self._button_held_by == cur.cursor_id:
                            self._button_held_by = None
                    cur.state = "done" if not self._queue else "waiting"
                if not item.future.done():
                    item.future.set_result(result)

    # --------------------------------------------------------- coordinated plan
    async def run_plan(
        self,
        plan: dict[str, Any],
        *,
        executor: ActionExecutor,
        frame: ScreenFrame | None = None,
    ) -> dict[str, Any]:
        """Execute a multi-cursor coordinated plan phase by phase.

        Plan format::

            {
              "phases": [
                {
                  "name": "setup",
                  "barrier": true,
                  "actions": [
                    {"cursor_id": 0, "verb": "move", "args": {"x": 100, "y": 100}},
                    {"cursor_id": 1, "verb": "move", "args": {"x": 600, "y": 200}}
                  ]
                }
              ]
            }

        Actions inside one phase are interleaved by the configured scheduler;
        the phase barrier waits for all of them before the next phase begins.
        """
        phases = plan.get("phases") if isinstance(plan.get("phases"), list) else []
        if not phases and isinstance(plan.get("actions"), list):
            phases = [{"name": "default", "barrier": True, "actions": plan["actions"]}]
        results: list[dict[str, Any]] = []
        for idx, phase in enumerate(phases):
            if not isinstance(phase, dict):
                continue
            actions = phase.get("actions") or []
            name = str(phase.get("name") or f"phase_{idx + 1}")
            phase_actions = [a for a in actions if isinstance(a, dict) and str(a.get("verb") or "").strip()]
            # Visually glide all participating cursors at once, then serialize real clicks.
            self._preview_phase(phase_actions)
            phase_results = await self.submit_batch(phase_actions, executor=executor, frame=frame)
            serialized = [
                r.to_dict() if isinstance(r, ActionResult)
                else {"ok": False, "error": str(r)}
                for r in phase_results
            ]
            results.append(
                {
                    "name": name,
                    "barrier": bool(phase.get("barrier", True)),
                    "actions": serialized,
                    "ok": all(r.get("ok") for r in serialized),
                }
            )
            if phase.get("barrier", True) and not results[-1]["ok"] and phase.get("stop_on_error", False):
                break
        return {"ok": all(p["ok"] for p in results), "phases": results, "cursors": self.snapshot()}


async def _safe_await(awaitable: Awaitable[Any]) -> Any:
    try:
        return await awaitable
    except Exception:
        return None


class CoordinatedExecutor:
    """Drop-in ActionExecutor wrapper honoring `cursor_id` in `cmd.args`."""

    def __init__(self, inner: ActionExecutor, arbiter: MultiCursorArbiter) -> None:
        self.inner = inner
        self.arbiter = arbiter

    async def execute(self, cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
        # Single-cursor / disabled mode keeps the original zero-overhead execution path.
        if not self.arbiter.enabled or len(self.arbiter._cursors) <= 1:
            return await self.inner.execute(cmd, frame)
        cid = self.arbiter.assign_cursor(cmd)
        return await self.arbiter.submit(
            cid,
            cmd.verb,
            cmd.args,
            executor=self.inner,
            frame=frame,
            priority=int(cmd.args.get("priority", 0)),
            task_id=str(cmd.args.get("task_id", "")),
            raw=cmd.raw,
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)
