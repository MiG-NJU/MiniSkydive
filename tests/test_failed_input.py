"""A failed click must not leave queued input targeting the previously focused window."""

import asyncio
import json

import pytest

from skydive_agent.actions.executor import CallbackExecutor
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ActionCommand, ActionResult, ScreenFrame


@pytest.mark.parametrize("error", ["stale_frame", "display_mismatch", None])
def test_streamed_input_depends_on_click_result(tmp_path, error):
    async def run():
        sent = []
        clicked = asyncio.Event()
        # The model can repeat typing across chunks, including after the click acknowledgement.
        typing = 'type "test"\n'

        class Model:
            last_usage = {}
            last_ttft_ms = 0
            calls = 0

            async def stream_fast_action(self, messages):
                self.calls += 1
                if self.calls == 1:
                    yield "click 10 20\n" + typing
                    await clicked.wait()
                    yield typing * 3
                    yield 'press enter\nmouse_up 10 20\ndone "finished"'
                else:
                    assert error and error in str(messages[-1])
                    yield 'click 30 40\ndone "ok"\n'

            async def reflect_low_thinking(self, messages):
                return LLMCallResult(content=json.dumps({"task_completed": True, "should_continue": False}))

        async def execute(cmd, frame):
            sent.append(cmd.raw)
            if cmd.raw == "click 10 20":
                clicked.set()
                return ActionResult(cmd, ok=error is None, error=error)
            return ActionResult(cmd, simulated=True)

        runtime = SkyDiveRuntime(
            AppConfig(vad=VADConfig(backend="energy")), llm=Model(), asr=MockASR(),
            executor=CallbackExecutor(execute), history=HistoryStore(tmp_path),
        )
        result = await runtime.submit_text("focus the test field")
        assert result["steps"][0]["actions"][0]["error"] == error
        assert result["status"] == "completed"
        if error:
            assert sent == ["click 10 20", "mouse_up 10 20", "click 30 40", 'done "ok"']
            history = runtime.history.history_path.read_text(encoding="utf-8")
            assert not any(line in history for line in (typing.strip(), "press enter", 'done "finished"'))
        else:
            assert sent == ["click 10 20"] + [typing.strip()] * 4 + [
                "press enter", "mouse_up 10 20", 'done "finished"',
            ]
        await runtime.aclose()

    asyncio.run(asyncio.wait_for(run(), 5))


def test_rejected_pointer_has_no_landing_marker():
    frame = ScreenFrame(b"unchanged", 100, 100)
    click = ActionCommand("click", {"x": 10, "y": 20}, "click 10 20")
    failed = ActionResult(click, ok=False, error="display_mismatch")
    marked, point = SkyDiveRuntime._annotate_pointer_marker(frame, [failed], coord_space="pixel")
    assert marked is frame and point is None
