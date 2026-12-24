"""Regression tests: benign repeated actions (scroll/press/...) must not trigger the stuck-loop path."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, AsyncIterator

from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig
from skydive_agent.llm.client import LLMCallResult


class _ScriptedLLM:
    def __init__(self, fast_outputs: list[str]) -> None:
        self.fast_outputs = fast_outputs
        self.last_usage: dict[str, Any] = {}
        self.last_ttft_ms: float | None = 5.0
        self.fast_calls = 0
        self.reflect_calls = 0
        self.reflect_prompts: list[str] = []

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        idx = min(self.fast_calls, len(self.fast_outputs) - 1)
        self.fast_calls += 1
        yield self.fast_outputs[idx]

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        self.reflect_calls += 1
        last = messages[-1].get("content")
        if isinstance(last, list):
            text = "\n".join(p.get("text", "") for p in last if isinstance(p, dict) and p.get("type") == "text")
        else:
            text = str(last or "")
        self.reflect_prompts.append(text)
        return LLMCallResult(content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}')

    async def aclose(self) -> None:
        return None


def _run(tmp_path: Path, fast_outputs: list[str]) -> tuple[dict[str, Any], _ScriptedLLM]:
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    cfg.agent.fast_burst_max_steps = 12
    llm = _ScriptedLLM(fast_outputs)
    rt = SkyDiveRuntime(cfg, llm=llm, asr=MockASR())
    rt.update_frame(b"fake-jpeg-bytes", 320, 180, label="init")
    res = asyncio.run(rt.submit_text("scroll down to read more", source="voice", wait=True))
    return res, llm


def test_three_identical_scrolls_stay_in_fast_loop_until_done(tmp_path: Path) -> None:
    res, llm = _run(
        tmp_path,
        ["scroll 500 500 0 400\n", "scroll 500 500 0 400\n", "scroll 500 500 0 400\n", 'done "scrolled"\n'],
    )
    assert res["status"] == "completed"
    assert llm.fast_calls == 4  # 3 scrolls + done, no premature slow reflection
    assert llm.reflect_calls == 1  # only the final verification after `done`


def test_two_identical_presses_stay_in_fast_loop(tmp_path: Path) -> None:
    res, llm = _run(tmp_path, ["press down\n", "press down\n", 'done "navigated"\n'])
    assert res["status"] == "completed"
    assert llm.fast_calls == 3
    assert llm.reflect_calls == 1


def test_four_identical_scrolls_trigger_reflect_with_progress_aware_note(tmp_path: Path) -> None:
    res, llm = _run(tmp_path, ["scroll 500 500 0 400\n"])
    assert res["status"] == "completed"
    assert llm.fast_calls == 4
    assert llm.reflect_calls == 1
    prompt = llm.reflect_prompts[0]
    assert "repeated the same action 4 times" in prompt
    assert "making progress" in prompt
    assert "Abandon this failing sequence" not in prompt


def test_repeated_click_still_triggers_cycle_after_two_steps(tmp_path: Path) -> None:
    res, llm = _run(tmp_path, ["click 60 60\n", "click 60 60\n", 'done "ok"\n'])
    assert res["status"] == "completed"
    assert llm.fast_calls == 2  # cycle detected after the second identical click
    assert llm.reflect_calls == 1
    assert "repeating loop" in llm.reflect_prompts[0]


def test_mixed_scroll_plus_click_is_not_treated_as_repeatable(tmp_path: Path) -> None:
    step = "scroll 500 500 0 400\nclick 60 60\n"
    res, llm = _run(tmp_path, [step])
    assert res["status"] == "completed"
    assert llm.fast_calls == 2
    assert llm.reflect_calls == 1
    assert "repeating loop" in llm.reflect_prompts[0]
