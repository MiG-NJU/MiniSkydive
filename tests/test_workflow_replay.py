"""Local algorithmic acceleration: workflow replay cache (zero model round-trips)."""
from __future__ import annotations

import asyncio
import io
import json
import time

from PIL import Image, ImageDraw

from skydive_agent.actions.executor import CallbackExecutor
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.agent.workflow_cache import (
    WorkflowCache,
    is_replayable_goal,
    normalize_goal,
)
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ActionResult, ScreenFrame


def _jpeg(kind: str) -> bytes:
    """Three visually distinct fake screens."""
    im = Image.new("RGB", (320, 180), (245, 245, 245))
    d = ImageDraw.Draw(im)
    if kind == "A":
        d.rectangle([20, 30, 140, 150], fill=(40, 90, 200))
        d.rectangle([180, 40, 300, 80], fill=(230, 120, 30))
    elif kind == "B":
        d.rectangle([20, 30, 140, 150], fill=(40, 90, 200))
        d.rectangle([180, 40, 300, 80], fill=(30, 180, 90))
        d.ellipse([190, 100, 290, 170], fill=(200, 40, 40))
    else:  # "C": completely different layout
        d.rectangle([0, 0, 320, 90], fill=(20, 20, 20))
        d.line([0, 180, 320, 0], fill=(250, 250, 250), width=8)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def test_normalize_goal_and_safety_guard():
    assert normalize_goal("  打开 Excel ，新建表格！ ") == "打开excel新建表格"
    assert is_replayable_goal("在表格里填写第一列数据")
    assert not is_replayable_goal("删除这个文件")
    assert not is_replayable_goal("帮我付款")
    assert not is_replayable_goal("x")
    assert not is_replayable_goal("")


def test_workflow_cache_roundtrip_and_visual_gating(tmp_path):
    cache = WorkflowCache(tmp_path / "wf.json")
    actions = [
        {"verb": "click", "args": {"x": 100, "y": 200}, "raw": "click 100 200"},
        {"verb": "type", "args": {"text": "hello"}, "raw": 'type "hello"'},
    ]
    stored = cache.record("填写表格第一列", actions, _jpeg("A"), _jpeg("B"))
    assert stored is not None
    # Persisted across instances.
    cache2 = WorkflowCache(tmp_path / "wf.json")
    hit = cache2.lookup("填写表格第一列", _jpeg("A"))
    assert hit is not None and len(hit["actions"]) == 2
    assert hit["start_similarity"] >= 0.99
    # Different goal on the same screen must NOT replay.
    assert cache2.lookup("格式化磁盘", _jpeg("A")) is None
    assert cache2.lookup("打开浏览器", _jpeg("A")) is None
    # Same goal on a visually different screen must NOT replay.
    assert cache2.lookup("填写表格第一列", _jpeg("C")) is None
    # Unsafe goals are never recorded.
    assert cache2.record("删除这个文件", actions, _jpeg("A"), _jpeg("B")) is None
    # Final-screen verification.
    assert cache2.frame_similarity(hit["final_thumb"], _jpeg("B")) >= 0.95
    assert cache2.frame_similarity(hit["final_thumb"], _jpeg("C")) < cache2.final_min_similarity
    cache2.invalidate(hit["id"])
    assert cache2.lookup("填写表格第一列", _jpeg("A")) is None


class _ScriptedLLM:
    def __init__(self, turns: list[str]) -> None:
        self._turns = list(turns)
        self.last_usage: dict = {}
        self.last_ttft_ms = 0.0
        self.fast_calls = 0
        self.reflect_calls = 0

    async def stream_fast_action(self, _messages):
        text = self._turns[self.fast_calls] if self.fast_calls < len(self._turns) else 'done "ok"\n'
        self.fast_calls += 1
        yield text

    async def reflect_low_thinking(self, _messages) -> LLMCallResult:
        self.reflect_calls += 1
        return LLMCallResult(
            content=json.dumps({
                "task_completed": True,
                "should_continue": False,
                "next_action_plan": "",
                "reason": "done",
                "confidence": 0.99,
            }),
            elapsed_ms=1.0,
        )

    async def aclose(self) -> None:
        return None


class _ScreenHarness:
    def __init__(self) -> None:
        self.kind = "A"
        self._seq = 0

    def provider(self, seq: int) -> ScreenFrame:
        self._seq += 1
        return ScreenFrame(
            jpeg_bytes=_jpeg(self.kind), width=320, height=180, seq=seq, ts=time.time()
        )


def _make_runtime(tmp_path, llm: _ScriptedLLM, harness: _ScreenHarness, exec_calls: list):
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.reflect_mode = "fast"
    cfg.agent.post_action_settle_ms = 0
    cfg.agent.post_action_fresh_timeout_ms = 50
    cfg.agent.dry_run = False
    cfg.agent.workflow_cache_enabled = True
    cfg.agent.workflow_cache_path = str(tmp_path / "workflow_cache.json")

    async def exec_cb(cmd, frame):
        exec_calls.append((cmd.verb, dict(cmd.args)))
        if cmd.verb == "type":
            harness.kind = "B"  # simulated UI update after typing
        return ActionResult(command=cmd, ok=True, simulated=True)

    return SkyDiveRuntime(
        cfg,
        llm=llm,
        asr=MockASR(),
        executor=CallbackExecutor(exec_cb),
        history=HistoryStore(tmp_path / "runs", session_id="wf-test"),
        frame_provider=harness.provider,
    )


GOAL = "在表格里填写第一列数据"


def test_repeated_task_replays_locally_with_zero_llm_calls(tmp_path):
    harness = _ScreenHarness()
    llm = _ScriptedLLM(['click 100 100\ntype "hello"\n', 'done "ok"\n'])
    calls: list = []
    rt = _make_runtime(tmp_path, llm, harness, calls)
    first = asyncio.run(rt.submit_text(GOAL, wait=True))
    assert first["status"] == "completed"
    assert "replayed" not in first
    assert llm.fast_calls == 2 and llm.reflect_calls == 0
    first_call_count = len(calls)
    assert first_call_count >= 2

    # The workflow must have been recorded.
    cache = WorkflowCache(tmp_path / "workflow_cache.json")
    assert len(cache.entries()) == 1
    assert [a["verb"] for a in cache.entries()[0]["actions"]] == ["click", "type"]

    # User repeats the same instruction from the same starting screen.
    harness.kind = "A"
    second = asyncio.run(rt.submit_text(GOAL, wait=True))
    assert second["status"] == "completed"
    assert second.get("replayed") is True
    assert second["replay_ms"] >= 0
    # Zero new model round-trips!
    assert llm.fast_calls == 2
    assert llm.reflect_calls == 0
    # Actions were executed locally again (click + type).
    assert len(calls) == first_call_count + 2
    assert [c[0] for c in calls[first_call_count:]] == ["click", "type"]
    # Hit counter persisted.
    cache_after = WorkflowCache(tmp_path / "workflow_cache.json")
    assert cache_after.entries()[0]["hits"] == 1


def test_replay_final_screen_mismatch_falls_back_to_model_and_invalidates(tmp_path):
    harness = _ScreenHarness()
    llm = _ScriptedLLM(['click 100 100\ntype "hello"\n', 'done "ok"\n'])
    calls: list = []
    rt = _make_runtime(tmp_path, llm, harness, calls)
    first = asyncio.run(rt.submit_text(GOAL, wait=True))
    assert first["status"] == "completed"
    cache = WorkflowCache(tmp_path / "workflow_cache.json")
    assert len(cache.entries()) == 1
    stale_id = cache.entries()[0]["id"]

    # Repeat from the same starting screen, but the UI ends up somewhere unexpected.
    harness.kind = "A"
    original_cb = rt._raw_executor

    async def mismatch_cb(cmd, frame):
        calls.append((cmd.verb, dict(cmd.args)))
        if cmd.verb == "type":
            harness.kind = "C"  # not the recorded final screen "B"
        return ActionResult(command=cmd, ok=True, simulated=True)

    rt._raw_executor = CallbackExecutor(mismatch_cb)
    from skydive_agent.actions.multi_cursor import CoordinatedExecutor

    rt.executor = CoordinatedExecutor(rt._raw_executor, rt.cursor_arbiter)
    llm._turns = ['click 10 10\n', 'done "ok"\n', 'done "ok"\n']
    llm.fast_calls = 0
    second = asyncio.run(rt.submit_text(GOAL, wait=True))
    # Replay attempt missed -> normal model loop finished the task.
    assert second["status"] == "completed"
    assert "replayed" not in second
    assert llm.fast_calls >= 1
    assert original_cb is not None
    # The stale entry was invalidated; only a fresh workflow from the model's own run remains.
    remaining = WorkflowCache(tmp_path / "workflow_cache.json").entries()
    assert all(e["id"] != stale_id for e in remaining)
    assert all([a["verb"] for a in e["actions"]] != ["click", "type"] for e in remaining)


def test_replay_skipped_for_destructive_goal(tmp_path):
    harness = _ScreenHarness()
    llm = _ScriptedLLM(['click 100 100\n', 'done "ok"\n'])
    calls: list = []
    rt = _make_runtime(tmp_path, llm, harness, calls)
    asyncio.run(rt.submit_text("删除这个文件", wait=True))
    cache = WorkflowCache(tmp_path / "workflow_cache.json")
    assert cache.entries() == [], "destructive goals must never be recorded"
