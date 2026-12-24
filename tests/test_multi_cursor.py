"""Tests for user-configurable multi-virtual-cursor coordination."""
from __future__ import annotations

import asyncio
import time

from starlette.testclient import TestClient

from skydive_agent.actions.executor import DryRunExecutor
from skydive_agent.actions.multi_cursor import (
    MAX_CURSORS,
    MIN_CURSORS,
    CoordinatedExecutor,
    MultiCursorArbiter,
)
from skydive_agent.api.server import create_app
from skydive_agent.config import AppConfig
from skydive_agent.types import ActionCommand, ActionResult, ScreenFrame


def _run(*awaitables):
    async def main():
        return await asyncio.gather(*awaitables)
    return asyncio.run(main())


class RecordingExecutor:
    """Records serialized execution order and checks max concurrency."""

    def __init__(self, delay_s: float = 0.0) -> None:
        self.delay_s = delay_s
        self.calls: list[tuple[str, dict]] = []
        self.active = 0
        self.max_active = 0
        self.times: list[float] = []

    async def execute(self, cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.times.append(time.perf_counter())
        try:
            if self.delay_s:
                await asyncio.sleep(self.delay_s)
            self.calls.append((cmd.verb, dict(cmd.args)))
            return ActionResult(command=cmd, ok=True)
        finally:
            self.active -= 1


def test_configure_cursor_count_and_clamp() -> None:
    arbiter = MultiCursorArbiter(count=1)
    assert arbiter.snapshot()["count"] == 1

    snap = arbiter.configure(count=6)
    assert snap["count"] == 6
    assert [c["label"] for c in snap["cursors"]] == ["M1", "M2", "M3", "M4", "M5", "M6"]
    assert len({c["color"] for c in snap["cursors"]}) == 6

    assert arbiter.configure(count=0)["count"] == MIN_CURSORS
    assert arbiter.configure(count=99)["count"] == MAX_CURSORS


def test_serialized_execution_with_events_and_positions() -> None:
    events: list[tuple] = []

    async def on_move(cid, label, color, x, y, verb):
        events.append((cid, label, color, x, y, verb))

    arbiter = MultiCursorArbiter(count=3, on_cursor_move=on_move)
    exe = RecordingExecutor(delay_s=0.01)

    async def scenario():
        return await asyncio.gather(
            arbiter.submit(2, "click", {"x": 200, "y": 300}, executor=exe, priority=1),
            arbiter.submit(0, "move", {"x": 10, "y": 20}, executor=exe, priority=0),
            arbiter.submit(1, "click", {"x": 400, "y": 500}, executor=exe, priority=2),
        )

    results = asyncio.run(scenario())
    assert all(r.ok for r in results)
    assert exe.max_active == 1, "two virtual cursors must never inject simultaneously"
    action_events = [e for e in events if e[5] != "preview"]
    assert len(action_events) == 3
    assert [e[0] for e in action_events] == [1, 2, 0], "higher priority cursor broadcasts first"
    assert all(e[1] == f"M{e[0] + 1}" for e in action_events)
    assert {(e[0], e[3], e[4]) for e in action_events} == {(1, 400.0, 500.0), (2, 200.0, 300.0), (0, 10.0, 20.0)}
    assert {e[0] for e in events if e[5] == "preview"} == {0, 1, 2}, "all queued cursors preview concurrently"
    assert all("cursor_id" not in args for _, args in exe.calls), "internal routing keys stripped"


def test_held_mouse_button_pins_owner() -> None:
    arbiter = MultiCursorArbiter(count=2, scheduler="priority")
    exe = RecordingExecutor(delay_s=0.02)

    async def scenario():
        return await asyncio.gather(
            arbiter.submit(1, "mouse_down", {"x": 100, "y": 100}, executor=exe, priority=5),
            arbiter.submit(0, "click", {"x": 900, "y": 900}, executor=exe, priority=1),
            arbiter.submit(1, "mouse_up", {"x": 100, "y": 100}, executor=exe, priority=4),
        )

    asyncio.run(scenario())
    verbs = [v for v, _ in exe.calls]
    assert verbs == ["mouse_down", "mouse_up", "click"]
    assert exe.max_active == 1
    assert arbiter.snapshot()["button_held_by"] is None


def test_schedulers_priority_round_robin_lock() -> None:
    # priority
    exe = RecordingExecutor()
    arb = MultiCursorArbiter(count=3, scheduler="priority")
    asyncio.run(arb.submit_batch([
        {"cursor_id": 2, "verb": "move", "args": {"x": 1, "y": 1}, "priority": 0},
        {"cursor_id": 0, "verb": "move", "args": {"x": 2, "y": 2}, "priority": 9},
        {"cursor_id": 1, "verb": "move", "args": {"x": 3, "y": 3}, "priority": 5},
    ], executor=exe))
    assert [a["x"] for _, a in exe.calls] == [2, 3, 1]

    # round_robin
    exe = RecordingExecutor()
    arb = MultiCursorArbiter(count=3, scheduler="round_robin")
    asyncio.run(arb.submit_batch([
        {"cursor_id": 0, "verb": "move", "args": {"x": 0, "y": 0}},
        {"cursor_id": 0, "verb": "move", "args": {"x": 1, "y": 1}},
        {"cursor_id": 1, "verb": "move", "args": {"x": 2, "y": 2}},
        {"cursor_id": 2, "verb": "move", "args": {"x": 3, "y": 3}},
    ], executor=exe))
    assert [a["x"] for _, a in exe.calls] == [0, 2, 3, 1]

    # lock: drain active cursor's queue first
    exe = RecordingExecutor()
    arb = MultiCursorArbiter(count=2, scheduler="lock")
    asyncio.run(arb.submit_batch([
        {"cursor_id": 0, "verb": "move", "args": {"x": 0, "y": 0}},
        {"cursor_id": 1, "verb": "move", "args": {"x": 1, "y": 1}},
        {"cursor_id": 0, "verb": "move", "args": {"x": 2, "y": 2}},
    ], executor=exe))
    assert [a["x"] for _, a in exe.calls] == [0, 2, 1]


def test_coordinated_plan_barrier_between_phases() -> None:
    exe = RecordingExecutor(delay_s=0.002)
    arb = MultiCursorArbiter(count=2)
    plan = {
        "phases": [
            {
                "name": "locate",
                "barrier": True,
                "actions": [
                    {"cursor_id": 0, "verb": "move", "args": {"x": 10, "y": 10}},
                    {"cursor_id": 1, "verb": "move", "args": {"x": 500, "y": 500}},
                ],
            },
            {
                "name": "act",
                "barrier": True,
                "actions": [
                    {"cursor_id": 0, "verb": "click", "args": {"x": 10, "y": 10}},
                    {"cursor_id": 1, "verb": "click", "args": {"x": 500, "y": 500}},
                ],
            },
        ]
    }
    outcome = asyncio.run(arb.run_plan(plan, executor=exe))
    assert outcome["ok"] is True
    assert len(outcome["phases"]) == 2
    assert [v for v, _ in exe.calls] == ["move", "move", "click", "click"]
    assert {a["x"] for _, a in exe.calls[:2]} == {10, 500}
    assert {a["x"] for _, a in exe.calls[2:]} == {10, 500}
    assert exe.max_active == 1


def test_coordinated_executor_compatibility() -> None:
    inner = RecordingExecutor()
    arb = MultiCursorArbiter(count=2)
    wrapped = CoordinatedExecutor(inner, arb)
    plain = ActionCommand(verb="wait", args={"ms": 1}, raw="wait 1")
    bound = ActionCommand(verb="click", args={"x": 5, "y": 6, "cursor_id": 1}, raw="click")
    _run(wrapped.execute(plain, None), wrapped.execute(bound, None))
    assert len(inner.calls) == 2
    assert inner.max_active == 1


def test_api_multi_cursor_endpoints() -> None:
    cfg = AppConfig()
    cfg.agent.dry_run = True
    cfg.agent.cursor_count = 2
    rt = None
    from skydive_agent.agent.runtime import SkyDiveRuntime

    rt = SkyDiveRuntime(cfg)
    with TestClient(create_app(runtime=rt)) as client:
        r = client.get("/v1/cursors")
        assert r.status_code == 200
        assert r.json()["count"] == 2

        r = client.post("/v1/cursors", json={"count": 5, "scheduler": "round_robin"})
        assert r.status_code == 200
        assert r.json()["count"] == 5
        assert r.json()["scheduler"] == "round_robin"
        assert client.get("/v1/config").json()["cursor_count"] == 5

        r = client.post("/v1/cursors/2/bind", json={"task_id": "report"})
        assert r.status_code == 200
        assert r.json()["cursors"][2]["task_id"] == "report"

        r = client.post("/v1/cursors/1/action", json={"verb": "move", "args": {"x": 120, "y": 240}})
        assert r.status_code == 200
        assert r.json()["ok"] is True
        assert r.json()["result"]["verb"] == "move"

        r = client.post("/v1/cursors/coordinate", json={
            "phases": [{
                "name": "dual",
                "actions": [
                    {"cursor_id": 0, "verb": "move", "args": {"x": 10, "y": 10}},
                    {"cursor_id": 3, "verb": "move", "args": {"x": 300, "y": 400}},
                ],
            }]
        })
        assert r.status_code == 200
        assert r.json()["ok"] is True
        assert r.json()["phases"][0]["name"] == "dual"

        r = client.post("/v1/cursors", json={"count": 3})
        assert r.status_code == 200
        assert isinstance(rt.executor, CoordinatedExecutor)


def test_cursor_prefix_parser():
    from skydive_agent.actions.parser import parse_action_line

    cmd = parse_action_line("@M2 click 500 300")
    assert cmd is not None
    assert cmd.verb == "click"
    assert cmd.args["cursor_id"] == 1
    assert cmd.args["x"] == 500

    cmd = parse_action_line("cursor_id=3 move 120 240")
    assert cmd is not None
    assert cmd.args["cursor_id"] == 3
    assert cmd.verb == "move"

    cmd = parse_action_line("click 500 300")
    assert cmd is not None
    assert "cursor_id" not in cmd.args


def test_phase_preview_moves_all_cursors_simultaneously():
    events = []

    def on_move(cid, label, color, x, y, verb):
        events.append((cid, x, y, verb))

    arb = MultiCursorArbiter(count=4, on_cursor_move=on_move)
    arb._preview_phase([
        {"cursor_id": 0, "verb": "move", "args": {"x": 100, "y": 200}},
        {"cursor_id": 1, "verb": "move", "args": {"x": 300, "y": 400}},
        {"cursor_id": 2, "verb": "click", "args": {"x": 500, "y": 600}},
    ])
    assert len(events) == 3
    assert {e[0] for e in events} == {0, 1, 2}
    assert all(e[3] == "preview" for e in events)
    assert (e := next(e for e in events if e[0] == 2))[1:3] == (500, 600)

    arb2 = MultiCursorArbiter(count=4, on_cursor_move=on_move)
    events.clear()
    arb2.sync_all_cursors(home=True)
    assert len(events) == 4
    assert {e[0] for e in events} == {0, 1, 2, 3}


def test_auto_assign_fans_out_across_all_cursors():
    from skydive_agent.actions.multi_cursor import CoordinatedExecutor
    from skydive_agent.types import ActionCommand

    class Exe:
        def __init__(self):
            self.calls = []

        async def execute(self, cmd, frame):
            self.calls.append(cmd)
            return ActionResult(command=cmd, ok=True)

    events = []

    async def on_move(cid, label, color, x, y, verb):
        events.append((cid, x, y, verb))

    arb = MultiCursorArbiter(count=4, on_cursor_move=on_move)
    inner = Exe()
    coord = CoordinatedExecutor(inner, arb)

    async def main():
        for x, y in [(100, 100), (200, 200), (300, 300), (400, 400), (500, 500)]:
            await coord.execute(
                ActionCommand(verb="click", args={"x": x, "y": y}, raw="click"), None
            )

    _run(main())
    assert len(inner.calls) == 5
    assert all("cursor_id" not in c.args for c in inner.calls), "routing key stripped"
    assert [c.raw for c in inner.calls] == ["click"] * 5
    assert {e[0] for e in events if e[3] == "preview"} == {0, 1, 2, 3}
    assert [e[0] for e in events if e[3] != "preview" and e[3] != "sync"] == [0, 1, 2, 3, 0]

    # Explicit @MN pin overrides round-robin.
    cmd = ActionCommand(verb="move", args={"x": 10, "y": 20, "cursor_id": 2}, raw="@M3 move")
    assert arb.assign_cursor(cmd) == 2


def test_round_robin_gestures_keep_click_type_press_atomic():
    """Parallel batch: each cursor's click+type+press stays contiguous while cursors interleave."""
    exe = RecordingExecutor()
    arb = MultiCursorArbiter(count=3, scheduler="round_robin")
    actions = []
    for cid, (cx, val) in enumerate([(100, "a"), (300, "b"), (500, "c")]):
        actions += [
            {"cursor_id": cid, "verb": "click", "args": {"x": cx, "y": 200}},
            {"cursor_id": cid, "verb": "type", "args": {"text": val}},
            {"cursor_id": cid, "verb": "press", "args": {"keys": ["return"]}},
        ]
    asyncio.run(arb.submit_batch(actions, executor=exe))
    seq = [(v, a.get("x", a.get("text"))) for v, a in exe.calls]
    assert seq == [
        ("click", 100), ("type", "a"), ("press", None),
        ("click", 300), ("type", "b"), ("press", None),
        ("click", 500), ("type", "c"), ("press", None),
    ]
    # Second row: interleaving restarts fairly at M1 again.
    exe.calls.clear()
    asyncio.run(arb.submit_batch([
        {"cursor_id": 0, "verb": "click", "args": {"x": 100, "y": 400}},
        {"cursor_id": 1, "verb": "click", "args": {"x": 300, "y": 400}},
        {"cursor_id": 2, "verb": "click", "args": {"x": 500, "y": 400}},
    ], executor=exe))
    assert [a["x"] for _, a in exe.calls] == [100, 300, 500]


def test_parallel_batch_dispatches_concurrently_and_preserves_order():
    """Runtime helper: concurrent submission still yields per-cursor gesture order."""
    exe = RecordingExecutor(delay_s=0.005)
    arb = MultiCursorArbiter(count=3, scheduler="round_robin")
    coord = CoordinatedExecutor(exe, arb)

    async def scenario():
        cmds = []
        for cid in range(3):
            cmds.append(ActionCommand(verb="click", args={"x": 100 + cid * 50, "y": 300, "cursor_id": cid}, raw="@M click"))
            cmds.append(ActionCommand(verb="type", args={"text": f"v{cid}", "cursor_id": cid}, raw="@M type"))
        tasks = [asyncio.create_task(coord.execute(c, None)) for c in cmds]
        return await asyncio.gather(*tasks)

    results = asyncio.run(scenario())
    assert all(r.ok for r in results)
    assert exe.max_active == 1, "physical pointer stays serialized"
    assert [v for v, _ in exe.calls] == ["click", "type", "click", "type", "click", "type"]
    assert [a.get("text") for v, a in exe.calls if v == "type"] == ["v0", "v1", "v2"]


def test_asr_correction_command_vocabulary():
    from skydive_agent.audio.asr_correction import correct_asr_text

    assert correct_asr_text("单机那个 单元格") == "点击那个单元格"
    assert correct_asr_text("在 exel 里 新件 工作表") == "在 exel 里新建工作表"
    assert correct_asr_text("打开 excel 表格") == "打开 Excel 表格"
    assert correct_asr_text("单机游戏") == "单机游戏", "guarded real word untouched"
    assert correct_asr_text("工作标准") == "工作标准"
    assert correct_asr_text("") == ""
