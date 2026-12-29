"""A failed click must not leave queued input targeting the previously focused window."""

import asyncio
import json

from skydive_agent.actions.executor import CallbackExecutor
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ActionCommand, ActionResult, ScreenFrame


def test_failed_click_suppresses_dependent_input_until_next_screen(tmp_path):
    async def run():
        sent = []
        rejected = asyncio.Event()

        class Model:
            last_usage = {}
            last_ttft_ms = 0
            calls = 0

            async def stream_fast_action(self, messages):
                self.calls += 1
                if self.calls == 1:
                    yield 'click 10 20\ntype "queued"\n'
                    await rejected.wait()
                    yield 'press enter\nmouse_up 10 20\ndone "skipped"'
                else:
                    yield 'click 30 40\ndone "ok"\n'

            async def reflect_low_thinking(self, messages):
                return LLMCallResult(content=json.dumps({
                    "task_completed": self.calls > 1, "should_continue": self.calls == 1,
                    "next_action_plan": "try the new position" if self.calls == 1 else "",
                }))

        async def execute(cmd, frame):
            sent.append(cmd.raw)
            if cmd.raw == "click 10 20":
                rejected.set()
                return ActionResult(cmd, ok=False, error="stale_frame")
            return ActionResult(cmd, simulated=True)

        runtime = SkyDiveRuntime(
            AppConfig(vad=VADConfig(backend="energy")), llm=Model(), asr=MockASR(),
            executor=CallbackExecutor(execute), history=HistoryStore(tmp_path),
        )
        result = await runtime.submit_text("focus the test field")
        assert sent == ["click 10 20", "mouse_up 10 20", "click 30 40", 'done "ok"']
        assert result["steps"][0]["actions"][0]["error"] == "stale_frame"
        assert result["status"] == "completed"
        history = runtime.history.history_path.read_text(encoding="utf-8")
        assert not any(line in history for line in ('type "queued"', 'press enter', 'done "skipped"'))
        await runtime.aclose()

    asyncio.run(asyncio.wait_for(run(), 5))


def test_rejected_pointer_has_no_landing_marker():
    frame = ScreenFrame(b"unchanged", 100, 100)
    click = ActionCommand("click", {"x": 10, "y": 20}, "click 10 20")
    failed = ActionResult(click, ok=False, error="display_mismatch")
    marked, point = SkyDiveRuntime._annotate_pointer_marker(frame, [failed], coord_space="pixel")
    assert marked is frame and point is None
