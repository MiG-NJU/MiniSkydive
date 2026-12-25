"""Offline checks for task lifetime, microphone lifetime and long GUI histories."""
import asyncio
import json
import queue
from unittest.mock import AsyncMock, Mock, patch

import httpx

from skydive_agent.actions.executor import DryRunExecutor
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.skydive_session import SkydiveAppSession
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, ContextConfig, LLMConfig, VADConfig, load_config
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.context.memory import SharedKVCacheMemory32K
from skydive_agent.llm.client import LLMCallResult, UnifiedDualModeLLM
from skydive_agent.llm.realtime_bridge import RealtimeSessionBridge
from skydive_agent.types import ScreenFrame


def test_legacy_and_custom_budget(tmp_path):
    from pathlib import Path

    config = tmp_path / "config.toml"
    current = (Path(__file__).resolve().parents[1] / "config.toml").read_text(encoding="utf-8")
    assert "max_steps_per_task = 0" in current
    # The preview template shipped with the original 36-step line.
    previous = "\n".join("max_steps_per_task = 36" if line.startswith("max_steps_per_task =")
                         else line for line in current.splitlines())
    config.write_bytes(previous.replace("\n", "\r\n").encode())
    assert load_config(config).agent.max_steps_per_task == 0
    assert config.read_text(encoding="utf-8") == previous
    config.write_text("[agent]\nmax_steps_per_task = 36\n")
    assert load_config(config).agent.max_steps_per_task == 36


def test_continues_beyond_36_and_honors_explicit_cap(tmp_path):
    class Planner:
        last_usage = {}
        last_ttft_ms = 1.0
        actions = 0

        async def stream_fast_action(self, messages):
            self.actions += 1
            assert "Step: 1/0" not in str(messages)
            yield f"click {self.actions} 10\n" if self.actions < 41 else 'done "confirmed"\n'

        async def reflect_low_thinking(self, messages):
            done = self.actions >= 41
            return LLMCallResult(content=json.dumps({
                "task_completed": done, "should_continue": not done,
                "next_action_plan": "" if done else "Continue", "reason": "test", "confidence": .99,
            }), elapsed_ms=1)

        async def aclose(self):
            pass

    async def run(cap):
        cfg = AppConfig(vad=VADConfig(backend="energy"))
        if cap:
            cfg.agent.max_steps_per_task = cap
        cfg.agent.reflect_mode = "always"
        rt = SkyDiveRuntime(cfg, llm=Planner(), asr=MockASR(), executor=DryRunExecutor(),
                            history=HistoryStore(tmp_path, session_id=f"long-{cap}"))
        try:
            result = await asyncio.wait_for(rt.submit_text("inspect a long list", wait=True), 10)
            assert result["status"] == ("max_steps" if cap else "completed"), result.get("error")
            assert result["total_steps"] == (cap or 41)
        finally:
            await rt.aclose()

    asyncio.run(run(0))
    asyncio.run(run(3))


def test_realtime_zero_cap_does_not_end_turn():
    async def run():
        bridge = object.__new__(RealtimeSessionBridge)
        bridge.provider = "gemini_live"
        bridge._step_count = 36
        bridge._get_max_steps = lambda: 0
        bridge._turn_cancelled = bridge._turn_saw_terminal = False
        bridge._turn_acted_gui = bridge._active_turn_opened_task = True
        bridge._get_latest_frame = lambda: None
        bridge._capture_fresh = AsyncMock(return_value=None)
        bridge._set_label = AsyncMock(name="set_label")
        bridge._ws_send = AsyncMock()
        bridge._close_task = AsyncMock()
        bridge._reset_turn_state = Mock()
        await bridge._on_turn_finished()
        bridge._close_task.assert_not_awaited()
        assert "Step 37 executed" in str(bridge._ws_send.await_args)
        bridge._get_max_steps = lambda: 38
        await bridge._on_turn_finished()
        bridge._close_task.assert_awaited_once_with("max_steps", "max_steps")
    asyncio.run(run())


def test_older_screens_retire_before_text():
    cfg = ContextConfig(max_tokens=16000, reserve_output_tokens=1024, pin_prefix_tokens=0,
                        keep_initial_frame=False, image_token_estimate=900)
    mem = SharedKVCacheMemory32K("system", cfg)
    for seq in range(1, 40):
        frame = ScreenFrame(jpeg_bytes=b"screen", width=1280, height=960, seq=seq)
        changed = mem.append_user(f"milestone-{seq}", frame=frame)
        if changed:
            break
        mem.append_assistant("verified")
    assert changed and mem.needs_prefill
    assert mem.stats()["evicted_turns"] == 0
    assert "milestone-1" in mem._turns[0].text
    assert "[archived img seq=1 in history.txt]" in mem._turns[0].text
    assert [f.seq for t in mem._turns for f in t.all_frames()] == list(range(seq-3, seq+1))


def test_two_minutes_without_user_input_closes_mic():
    from windows.miniskydive_win import MiniSkydiveWindowsClient
    c = object.__new__(MiniSkydiveWindowsClient)
    c._mic_deadline = c._live_state_event = c.net_loop = None
    c.panel, c.ui_queue, c._post_net = Mock(), queue.Queue(), Mock(return_value=True)
    with patch("windows.miniskydive_win.time.monotonic", return_value=0) as clock:
        c._apply_live_state(True, status_hint="Listening")
        clock.return_value = 99
        c._voice_event("live.transcript", {"role":"user", "text":"continue"})
        c._check_mic_idle(120)
        assert c.live_on
        clock.return_value = 200
        assert c._send_text("second instruction")
        clock.return_value = 310
        c._voice_event("live.transcript", {"role":"assistant", "text":"working"})
        c._voice_event("live.transcript", {"role":"user", "text":""})
        c._check_mic_idle(319.99)
        assert c.live_on
        c._check_mic_idle(320)
        assert not c._mic_enabled and not c._want_standby
        c._post_net.assert_called_with("json", {"type":"live.stop", "data":{"reason":"idle_timeout"}})
        c._receive_live_state({"on":True, "awakened":True})
        assert not c.live_on
        clock.return_value = 500
        c._apply_live_state(False, standby=True, status_hint="Paused")
        c._check_mic_idle(620)
        assert not c._mic_enabled


def test_idle_timeout_does_not_cancel_task(tmp_path):
    async def run():
        cfg = AppConfig(vad=VADConfig(backend="energy"))
        cfg.context.runs_dir = str(tmp_path)
        cfg.context.persistent_desktop_memory = False
        base = SkyDiveRuntime(cfg, asr=MockASR(), llm=object(), executor=DryRunExecutor())
        s = SkydiveAppSession(AsyncMock(), base)
        s.live_on = True
        s.runtime._state = "watching"
        s.runtime.stop_current = AsyncMock()
        s._realtime = Mock(cancel_current=AsyncMock())
        await s.handle_json(json.dumps({"type":"live.stop","data":{"reason":"idle_timeout"}}))
        assert not s.live_on and not s.wake_standby
        s.runtime.stop_current.assert_not_awaited()
        s._realtime.cancel_current.assert_not_awaited()
        await s.handle_json(json.dumps({"type":"live.stop","data":{}}))
        s.runtime.stop_current.assert_awaited_once()
        s._realtime.cancel_current.assert_awaited_once()
    asyncio.run(run())


def test_connect_retry_never_replays_a_streamed_action():
    async def run():
        calls = []
        class BrokenStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"choices":[{"delta":{"content":"click 1 1\\n"}}]}\n\n'
                raise httpx.ConnectError("disconnected")

        def handler(req):
            if req.method != "POST":
                return httpx.Response(404)
            calls.append(req)
            if len(calls) == 1:
                raise httpx.ConnectError("unavailable")
            return httpx.Response(200, stream=BrokenStream())

        cfg = LLMConfig(base_url="https://example.invalid/v1", model="fake", api_key_value="test")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            llm = UnifiedDualModeLLM(cfg, http_client=client)
            chunks = []
            try:
                async for token in llm.stream_fast_action([{"role":"user","content":"test"}]):
                    chunks.append(token)
            except httpx.ConnectError:
                pass
            else:
                raise AssertionError("Broken stream must fail")
            assert chunks == ["click 1 1\n"] and len(calls) == 2
    asyncio.run(run())
