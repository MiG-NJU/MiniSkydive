"""Speed optimizations: DeepSeek no-thinking fast lane, history image window, burst prompts, fast reflect mode."""
from __future__ import annotations

import asyncio
import json

from skydive_agent.actions.executor import CallbackExecutor
from skydive_agent.agent.prompts import build_system_prompt
from skydive_agent.agent.runtime import SkyDiveRuntime, _FAST_OUTPUT
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, ContextConfig, LLMConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.context.memory import SharedKVCacheMemory32K
from skydive_agent.llm.client import LLMCallResult, UnifiedDualModeLLM
from skydive_agent.types import ActionResult, ScreenFrame


def _count_images(msgs) -> int:
    n = 0
    for m in msgs:
        c = m.get("content")
        if isinstance(c, list):
            n += sum(1 for p in c if isinstance(p, dict) and p.get("type") == "image_url")
    return n


def _image_urls(msgs) -> list[str]:
    urls = []
    for m in msgs:
        c = m.get("content")
        if isinstance(c, list):
            for p in c:
                if isinstance(p, dict) and p.get("type") == "image_url":
                    urls.append(p["image_url"]["url"])
    return urls


def _msg_texts(msgs) -> list[str]:
    out = []
    for m in msgs:
        c = m.get("content")
        if isinstance(c, str):
            out.append(c)
        elif isinstance(c, list):
            out.extend(str(p.get("text", "")) for p in c if isinstance(p, dict) and p.get("type") == "text")
    return out


def test_deepseek_cloud_fast_payload_disables_thinking_via_reasoning_effort():
    llm = UnifiedDualModeLLM(LLMConfig(base_url="https://api.deepseek.com", model="deepseek-flash"))
    payload = llm.build_fast_action_payload([{"role": "user", "content": "hi"}])
    assert payload["reasoning_effort"] == "none"
    assert "chat_template_kwargs" not in payload

    reflect = llm.build_low_reflect_payload([{"role": "user", "content": "hi"}])
    assert reflect["reasoning_effort"] == llm.cfg.reflect_reasoning_effort
    assert "chat_template_kwargs" not in reflect
    # Cloud API skips the image-dedup proxy probe (saves one RTT before the first fast turn).
    assert asyncio.run(llm._ensure_dedup_probe()) is False
    asyncio.run(llm.aclose())


def test_self_hosted_deepseek_dialect_keeps_template_kwargs():
    llm = UnifiedDualModeLLM(LLMConfig(base_url="http://127.0.0.1:8000/v1", model="deepseek-v4"))
    payload = llm.build_fast_action_payload([{"role": "user", "content": "hi"}])
    assert payload["chat_template_kwargs"]["enable_thinking"] is False
    assert "reasoning_effort" not in payload
    reflect = llm.build_low_reflect_payload([{"role": "user", "content": "hi"}])
    assert reflect["chat_template_kwargs"]["enable_thinking"] is True
    asyncio.run(llm.aclose())


def test_history_image_window_keeps_newest_and_marks_older_omitted():
    cfg = ContextConfig(max_history_images=2)
    mem = SharedKVCacheMemory32K("sys", cfg)
    frames = []
    for i in range(4):
        f = ScreenFrame(jpeg_bytes=f"frame-{i}".encode(), width=80, height=60, seq=i + 1)
        frames.append(f)
        mem.append_user(f"Step {i + 1} screenshot", frame=f)
        mem.append_assistant(f"click {i} {i}")

    msgs = mem.messages()
    assert _count_images(msgs) == 2
    assert _image_urls(msgs) == [frames[2].data_url(), frames[3].data_url()]
    texts = "\n".join(_msg_texts(msgs))
    assert texts.count("1 earlier screenshot(s) omitted") == 2
    # The in-memory history keeps every turn intact (only the outgoing request is trimmed).
    assert mem.stats()["attached_images"] == 4


def test_ephemeral_probe_counts_against_image_budget_and_keeps_its_own_frame():
    mem = SharedKVCacheMemory32K("sys", ContextConfig(max_history_images=2))
    for i in range(3):
        mem.append_user(f"history {i}", frame=ScreenFrame(jpeg_bytes=f"h{i}".encode(), width=80, height=60, seq=i + 1))
        mem.append_assistant("click 1 1")
    probe = ScreenFrame(jpeg_bytes=b"probe-frame", width=80, height=60, seq=99)
    msgs = mem.messages_with_ephemeral_user("live probe", frame=probe)
    urls = _image_urls(msgs)
    assert len(urls) == 2
    assert probe.data_url() in urls
    assert msgs[-1]["role"] == "user"
    assert msgs[-1]["content"][-1]["image_url"]["url"] == probe.data_url()


def test_prompts_enable_multi_action_bursts_for_speed():
    sp = build_system_prompt("macos")
    assert "1-action-per-step" not in sp
    assert "Multi-action bursts" in sp
    assert "SHORT BURST" in _FAST_OUTPUT


class _ScriptedTurnLLM:
    def __init__(self, turns: list[str]) -> None:
        self._turns = list(turns)
        self.last_usage: dict = {}
        self.last_ttft_ms = 5.0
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
            elapsed_ms=5.0,
        )

    async def aclose(self) -> None:
        return None


def _run_scripted(tmp_path, mode: str) -> _ScriptedTurnLLM:
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.reflect_mode = mode
    cfg.agent.post_action_settle_ms = 0
    cfg.agent.dry_run = False
    llm = _ScriptedTurnLLM(["click 100 100\n", 'done "ok"\n'])

    async def exec_cb(cmd, frame):
        return ActionResult(command=cmd, ok=True, simulated=True)

    rt = SkyDiveRuntime(
        cfg,
        llm=llm,
        asr=MockASR(),
        executor=CallbackExecutor(exec_cb),
        history=HistoryStore(tmp_path, session_id=f"speed-{mode}"),
    )
    res = asyncio.run(rt.submit_text("do the thing", wait=True))
    assert res["status"] == "completed"
    return llm


def test_reflect_mode_fast_skips_slow_verify_after_clean_done(tmp_path):
    llm = _run_scripted(tmp_path, "fast")
    assert llm.fast_calls == 2
    assert llm.reflect_calls == 0


def test_reflect_mode_always_still_verifies(tmp_path):
    llm = _run_scripted(tmp_path, "always")
    assert llm.fast_calls == 2
    assert llm.reflect_calls == 1
