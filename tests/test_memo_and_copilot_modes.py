"""End-to-end tests for Feature 1 (Silent Memo Mode) and Feature 2 (Mic-Off Screen Co-Pilot Mode)."""
from __future__ import annotations

import copy
import io
import json
import math
import struct
import time
from pathlib import Path
from typing import Any, AsyncIterator

from PIL import Image
from starlette.testclient import TestClient

from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.server import create_app
from skydive_agent.api.skydive_session import MEDIA_HEADER
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AgentConfig, AppConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.context.memo_store import MemoStore
from skydive_agent.llm.client import LLMCallResult


def _jpeg(w: int = 1280, h: int = 800, color: tuple[int, int, int] = (28, 36, 52)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=65)
    return buf.getvalue()


def _speech_burst_24k(duration_s: float = 0.45, freq: float = 240.0, amp: int = 9000) -> bytes:
    rate = 24000
    n = int(rate * duration_s)
    samples = [int(amp * math.sin(2.0 * math.pi * freq * i / rate)) for i in range(n)]
    return struct.pack(f"<{n}h", *samples)


def _silence_24k(duration_s: float = 0.55) -> bytes:
    n = int(24000 * duration_s)
    return b"\x00\x00" * n


def test_memo_store_llm_distillation_and_offline_fallback(tmp_path: Path) -> None:
    import asyncio

    memo_dir = tmp_path / "Notes"
    store = MemoStore(memo_dir)

    class _MemoLLM:
        cfg = None

        async def complete_json(self, messages: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
            return {
                "ignore": False,
                "note_summary": "计划先修复登录接口 502 超时，再运行 pytest 回归测试",
                "screen_context": "VS Code · auth.py",
                "new_todos": ["修复登录接口 502 超时", "运行 pytest 回归测试"],
                "completed_todo_ids": [],
            }

    snap = asyncio.run(
        store.ingest_utterance(
            "打开 Safari，我待会儿要先修一下登录接口 502 超时，然后再跑一下 pytest 测试",
            source="voice",
            llm=_MemoLLM(),
        )
    )
    assert snap["total_todos"] == 2
    assert snap["pending_todos"] == 2
    assert snap["todos"][0]["text"] == "修复登录接口 502 超时"
    assert snap["todos"][0]["context"] == "VS Code · auth.py"
    assert Path(snap["markdown_path"]).is_file()
    md_text = Path(snap["markdown_path"]).read_text(encoding="utf-8")
    assert "## 待办事项 (To-Do)" in md_text
    assert "- [ ] " in md_text
    assert "修复登录接口 502 超时" in md_text

    # Toggle first todo -> updates pending count & persists `[x]` in Markdown
    toggled = store.toggle_todo(snap["todos"][0]["id"])
    assert toggled["pending_todos"] == 1
    assert "- [x] " in Path(toggled["markdown_path"]).read_text(encoding="utf-8")

    # Offline fallback when LLM fails/disconnects -> still records spoken tasks with zero data loss
    class _FailingLLM:
        cfg = None

        async def complete_json(self, messages: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("offline")

    snap_fb = asyncio.run(
        store.ingest_utterance(
            "我等下要先整理周报，然后给王总发确认邮件",
            source="voice",
            llm=_FailingLLM(),
        )
    )
    todo_texts = [t["text"] for t in snap_fb["todos"]]
    assert any("整理周报" in t for t in todo_texts)
    assert any("给王总发确认邮件" in t for t in todo_texts)


def test_silent_memo_mode_never_replies_or_executes_actions_even_on_app_keywords(tmp_path: Path) -> None:
    """In `memo` mode, speaking '打开 Safari，我要先改登录接口再去查日志' must:
    1) NEVER trigger instant partial `open_app "Safari"`,
    2) NEVER emit `say` popups, `tts.speak`, or `computer.commands`,
    3) Silently emit `memo.updated` with structured To-Dos & Markdown file."""
    fast_calls: list[Any] = []

    class _MemoOnlyCheckLLM:
        last_usage: dict[str, Any] = {}
        last_ttft_ms = 2.0
        cfg = None

        async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
            fast_calls.append(messages)
            yield 'say "Should never run!"\nclick 200 200\n'

        async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
            return LLMCallResult(content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}')

        async def complete_json(self, messages: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
            last_content = str(messages[-1]["content"])
            if "判断是否有新的关键屏幕操作" in last_content:
                return {
                    "skip": False,
                    "operation_summary": "在终端运行了后端单元测试并检查日志",
                    "screen_context": "Terminal · pytest",
                }
            return {
                "ignore": False,
                "note_summary": "记录待办：先修改登录接口，再排查线上日志",
                "screen_context": "VS Code",
                "new_todos": ["修改登录接口", "排查线上日志"],
                "completed_todo_ids": [],
            }

        async def aclose(self) -> None:
            return None

    cfg = AppConfig(
        vad=VADConfig(backend="energy", speech_dbfs=-35.0, start_ms=60, hangover_ms=150, partial_min_ms=90, partial_interval_ms=90),
        agent=AgentConfig(
            dry_run=True,
            work_mode="memo",
            mic_enabled=True,
            proactive_screen_watch=True,
            memo_dir=str(tmp_path / "memos"),
            memo_watch_interval_s=4.0,
        ),
    )
    cfg.context.runs_dir = str(tmp_path / "runs")
    asr = MockASR("打开 Safari，我待会儿要先修改登录接口，再去排查线上日志")
    rt = SkyDiveRuntime(
        cfg,
        llm=_MemoOnlyCheckLLM(),
        asr=asr,
        history=HistoryStore(tmp_path / "runs", session_id="memo-silent"),
    )
    app = create_app(runtime=rt)

    with TestClient(app) as client:
        with client.websocket_connect("/v1/session") as ws:
            ws.send_json({
                "type": "session.create",
                "data": {
                    "mode": "drive",
                    "modes": ["drive", "dry-run"],
                    "work_mode": "memo",
                    "mic_on": True,
                    "screen_watch_on": True,
                },
            })
            first_events = [ws.receive_json() for _ in range(4)]
            assert first_events[0]["type"] == "session.created"
            assert any(e["type"] == "session.mode.state" and e["data"]["work_mode"] == "memo" for e in first_events)

            # Send a screen frame + spoken audio containing "打开 Safari..."
            ws.send_bytes(MEDIA_HEADER.pack(1, 0.1, 1) + _jpeg())
            speech = _speech_burst_24k(0.45)
            chunk_sz = 2400  # 50ms of 24kHz PCM16
            t_cur = 0.2
            for off in range(0, len(speech), chunk_sz):
                ws.send_bytes(MEDIA_HEADER.pack(2, t_cur, 1) + speech[off : off + chunk_sz])
                t_cur += 0.05
            silence = _silence_24k(0.45)
            for off in range(0, len(silence), chunk_sz):
                ws.send_bytes(MEDIA_HEADER.pack(2, t_cur, 2) + silence[off : off + chunk_sz])
                t_cur += 0.05

            # Also trigger a major screen change in memo mode -> logs screen operation silently
            ws.send_bytes(MEDIA_HEADER.pack(1, 1.2, 2) + _jpeg(color=(90, 40, 30)))
            ws.send_json({"type": "media.frame.meta", "data": {"seq": 2, "width": 1280, "height": 800, "change_ratio": 0.22}})

            deadline = time.time() + 3.0
            received_types: list[str] = []
            latest_memo: dict[str, Any] | None = None
            while time.time() < deadline:
                if rt.memos.snapshot()["total_todos"] >= 2 and rt.memos.snapshot()["total_entries"] >= 2:
                    break
                time.sleep(0.04)

            # Drain queued ws messages via a memo.action get ping
            ws.send_json({"type": "memo.action", "data": {"action": "get"}})
            for _ in range(30):
                ev = ws.receive_json()
                received_types.append(ev["type"])
                if ev["type"] == "memo.updated":
                    latest_memo = ev["data"]
                    if latest_memo["total_todos"] >= 2 and latest_memo["total_entries"] >= 2:
                        break

            assert fast_calls == []  # Fast action LLM NEVER invoked!
            assert "say" not in received_types  # ZERO reply popups!
            assert "tts.speak" not in received_types  # ZERO TTS interruptions!
            assert "computer.commands" not in received_types  # ZERO GUI clicks/opens!
            assert latest_memo is not None
            assert [t["text"] for t in latest_memo["todos"]] == ["修改登录接口", "排查线上日志"]
            sources = {e["source"] for e in latest_memo["entries"]}
            assert "voice" in sources and "screen" in sources

        # Verify HTTP /v1/memos endpoints reflect the exact live memos
        r_get = client.get("/v1/memos")
        assert r_get.status_code == 200
        assert r_get.json()["total_todos"] == 2


def test_copilot_mode_works_with_mic_off_catches_small_screen_typing_and_never_hibernates(tmp_path: Path) -> None:
    """In `copilot` mode with `mic_on=False` and `screen_watch_on=True`:
    1) Audio sent while `mic_on=False` does NOT trigger voice ASR,
    2) Even after 8 consecutive `noop`s (which would hibernate standard watch), Co-Pilot stays awake,
    3) A tiny 0.4% screen typing change (`change_ratio=0.004`) triggers `Trigger: screen_copilot`,
       emits `say` interaction reply AND dispatches `computer.commands` GUI click!"""
    seen_prompts: list[str] = []

    class _CoPilotLLM:
        def __init__(self) -> None:
            self.last_usage: dict[str, Any] = {}
            self.last_ttft_ms = 2.0
            self.call_idx = 0

        async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
            self.call_idx += 1
            last = messages[-1]["content"]
            txt = "\n".join(p["text"] for p in last if isinstance(p, dict) and p.get("type") == "text") if isinstance(last, list) else str(last)
            seen_prompts.append(txt)
            # First 7 visual checks return `noop`; 8th sees user's typed request on screen and acts!
            if self.call_idx <= 7:
                yield "noop\n"
            elif self.call_idx == 8:
                yield 'say "看到你在备忘录里写的请求了，马上帮你点击提交按钮"\n'
                yield "click 640 420\n"
            else:
                yield 'done "submitted"\n'

        async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
            return LLMCallResult(
                content=json.dumps({"task_completed": True, "should_continue": False, "next_action_plan": ""}),
                elapsed_ms=3.0,
            )

        async def aclose(self) -> None:
            return None

    cfg = AppConfig(
        vad=VADConfig(backend="energy"),
        agent=AgentConfig(
            dry_run=False,
            work_mode="act",
            mic_enabled=True,
            proactive_screen_watch=True,
            watch_min_interval_s=0.02,
            watch_post_action_cooldown_s=0.05,
            copilot_typing_pause_s=0.01,
        ),
    )
    cfg.context.runs_dir = str(tmp_path / "runs")
    asr = MockASR("如果麦克风没关就会误触发这句话")
    rt = SkyDiveRuntime(
        cfg,
        llm=_CoPilotLLM(),
        asr=asr,
        history=HistoryStore(tmp_path / "runs", session_id="copilot-micoff"),
    )
    app = create_app(runtime=rt)

    with TestClient(app) as client:
        with client.websocket_connect("/v1/session") as ws:
            ws.send_json({
                "type": "session.create",
                "data": {"mode": "drive", "modes": ["drive", "dry-run"]},
            })
            assert ws.receive_json()["type"] == "session.created"
            assert ws.receive_json()["type"] == "computer.label.updated"

            # Hot-switch to Co-Pilot mode with Microphone OFF (`mic_on: False`) & Screen Watch ON!
            ws.send_json({
                "type": "session.mode.update",
                "data": {
                    "work_mode": "copilot",
                    "mic_on": False,
                    "screen_watch_on": True,
                    "copilot_trigger_mode": "smart",
                },
            })

            # Inject speech audio while mic_on=False -> ASR must NOT be called!
            ws.send_bytes(MEDIA_HEADER.pack(2, 0.1, 1) + _speech_burst_24k(0.4))
            ws.send_bytes(MEDIA_HEADER.pack(2, 0.6, 2) + _silence_24k(0.4))
            assert asr.calls == 0

            # Monkeypatch physical_input_idle_seconds so test isn't affected by host keyboard activity
            import skydive_agent.api.skydive_session as sess_mod
            orig_idle = sess_mod.physical_input_idle_seconds
            sess_mod.physical_input_idle_seconds = lambda: (5.0, 5.0)
            try:
                sess = next(iter(app.state.sessions._app_sessions.values()))
                sess._min_copilot_test = True
                # Override 0.85s floor via watch_min_interval_s by advancing _last_watch_at between frames
                for seq in range(1, 8):
                    sess._last_watch_at = 0.0
                    ws.send_bytes(MEDIA_HEADER.pack(1, seq * 0.1, seq) + _jpeg(color=(20 + seq * 5, 30, 40)))
                    ws.send_json({
                        "type": "media.frame.meta",
                        "data": {"seq": seq, "width": 1280, "height": 800, "change_ratio": 0.004},
                    })
                    for _ in range(40):
                        if len(seen_prompts) >= seq and sess.runtime.is_idle:
                            break
                        time.sleep(0.01)

                assert len(seen_prompts) == 7
                assert all("Trigger: screen_copilot" in p for p in seen_prompts)

                # 8th tiny screen-typing update (0.4% area!) -> STILL awake, replies via `say` AND clicks button!
                sess._last_watch_at = 0.0
                ws.send_bytes(MEDIA_HEADER.pack(1, 1.0, 8) + _jpeg(color=(120, 60, 40)))
                ws.send_json({
                    "type": "media.frame.meta",
                    "data": {"seq": 8, "width": 1280, "height": 800, "change_ratio": 0.004},
                })

                said_texts: list[str] = []
                executed_lines: list[str] = []
                for _ in range(40):
                    ev = ws.receive_json()
                    if ev["type"] == "say":
                        said_texts.append(ev["data"]["text"])
                    elif ev["type"] == "computer.commands":
                        for c in ev["data"]["cmds"]:
                            executed_lines.append(c["line"])
                            ws.send_json({
                                "type": "computer.command.results",
                                "data": {"results": [{"cmd_id": c["cmd_id"], "ok": True, "exec_ms": 5.0}]},
                            })
                    elif ev["type"] == "task.updated" and ev["data"]["state"] == "done":
                        break

                assert any("看到你在备忘录里写的请求了" in s for s in said_texts)
                assert any(line.startswith("click 640 420") for line in executed_lines)
                assert asr.calls == 0  # Microphone stayed 100% muted the entire time!
            finally:
                sess_mod.physical_input_idle_seconds = orig_idle
