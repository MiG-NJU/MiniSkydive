"""Offline regression coverage for Live. No real credentials or OS actions."""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from skydive_agent.config import LLMConfig
from skydive_agent.llm.gemini_live import DEFAULT_LIVE_URL, build_setup
from skydive_agent.llm.realtime_tools import parse_tool_action
from skydive_agent.llm.realtime_bridge import RealtimeSessionBridge, build_realtime_endpoint
from skydive_agent.types import ActionResult, ScreenFrame


def call(cid="a", command="move 500 500"):
    return {"name": "desktop_action", "id": cid, "args": {"command": command}}


def test_live_setup_and_key_isolation(monkeypatch):
    for env in ("SKYDIVE_LLM_API_KEY", "SKYDIVE_DS_LLM_API_KEY", "SKYDIVE_API_TOKEN"):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "other-provider")
    monkeypatch.setenv("GEMINI_API_KEY", "google-test")
    cfg = LLMConfig(dialect="gemini_live")
    assert build_realtime_endpoint(cfg, cfg.dialect) == (DEFAULT_LIVE_URL, {"x-goog-api-key": "google-test"})
    cfg.base_url = DEFAULT_LIVE_URL + "?key=old"
    assert build_realtime_endpoint(cfg, cfg.dialect) == (DEFAULT_LIVE_URL, {"x-goog-api-key": "google-test"})
    cfg.base_url = "wss://gateway.invalid/ws"
    assert cfg.api_key() is None
    cfg.dialect, cfg.model = "deepseek", "gemini-live-1"
    assert build_realtime_endpoint(cfg, "gemini_live") == (cfg.base_url, {})
    cfg.dialect = "gemini_live"
    cfg.api_key_cleared = True
    cfg.base_url = DEFAULT_LIVE_URL + "?key=old"
    assert build_realtime_endpoint(cfg, cfg.dialect) == (DEFAULT_LIVE_URL, {})
    cfg.api_key_cleared = False
    cfg.base_url = DEFAULT_LIVE_URL
    cfg.dialect = "openai_realtime"
    assert build_realtime_endpoint(cfg, cfg.dialect)[1]["Authorization"] == "Bearer other-provider"
    cfg.dialect = "gemini_live"
    monkeypatch.delenv("GEMINI_API_KEY")
    assert cfg.api_key() is None
    assert build_setup("models/gemini-2.0-flash-live-001")["model"] == "models/gemini-live-1"
    assert build_setup("models/custom", "resume")["sessionResumption"] == {"handle": "resume"}


@pytest.mark.parametrize("command", [
    "click 20 30\npress return", "click -1 500", "move 1001 3", "click 0 0 left extra",
    "press ctrl+x ctrl+v", '{"verb":"click"}', "say click 1 2", "open_url file:///test",
    'open_app "program --flag"', "open_app custom:link", "press +++", "press a+b+c+d+e+f",
    "wait 1e10", "scroll 20 30 inf 0", "stroke 1 2 3", "clear junk", None, "",
])
def test_reject_ambiguous_or_unsupported_commands(command):
    assert parse_tool_action(call(command=command)) is None


def bridge_for_test():
    cfg = LLMConfig(dialect="gemini_live", model="gemini-live-1", api_key_value="mock")
    frame = ScreenFrame(jpeg_bytes=b"image", width=800, height=500, seq=1)
    bridge = RealtimeSessionBridge(
        cfg_getter=lambda: cfg, coord_space_getter=lambda: "pixel", max_steps_getter=lambda: 1,
        latest_frame_getter=lambda: frame, fresh_frame_capturer=AsyncMock(return_value=frame),
        action_executor=AsyncMock(side_effect=lambda cmd, _: ActionResult(command=cmd)),
        event_emitter=AsyncMock(), label_setter=AsyncMock(), on_task_open=AsyncMock(),
        on_task_close=AsyncMock(), pcm24_to_16k=lambda data: data,
    )
    bridge.provider = "gemini_live"
    bridge._ws_send = AsyncMock(return_value=True)
    return bridge


async def deliver(bridge, *events):
    async def incoming():
        for event in events:
            yield json.dumps(event).encode()
    await bridge._consume_gemini_live(incoming())


def test_duplicate_call_limit_and_interrupted_caption():
    async def run():
        bridge = bridge_for_test()
        await deliver(bridge, {"setupComplete": {}})
        bridge._mic_active = True
        await deliver(bridge, {"serverContent": {"inputTranscription": {"text": "Move the pointer"}}},
                      {"toolCall": {"functionCalls": [call(), call()]}})
        await asyncio.gather(*bridge._pending.values())
        await deliver(bridge, {"toolCall": {"functionCalls": [call("b")]}})
        await asyncio.gather(*bridge._pending.values())
        bridge._execute_action.assert_awaited_once()
        replies = [arg.args[0]["toolResponse"]["functionResponses"][0] for arg in bridge._ws_send.await_args_list]
        assert [r["id"] for r in replies] == ["a", "b"]
        assert replies[0]["parts"][0]["inlineData"]["mimeType"] == "image/jpeg"
        assert replies[1]["response"]["ok"] is False
        await deliver(bridge, {"serverContent": {"turnComplete": True}})
        bridge._close_task.assert_awaited_once_with("max_steps", "max_steps")
        await deliver(bridge, {"serverContent": {"outputTranscription": {"text": "unfinished"}}},
                      {"serverContent": {"interrupted": True}},
                      {"serverContent": {"turnComplete": True}})
        bridge._execute_action.assert_awaited_once()
    asyncio.run(run())


def test_cancel_pending_call_and_suppress_late_response():
    async def run():
        bridge = bridge_for_test()
        started = asyncio.Event()

        async def blocked(cmd, frame):
            started.set()
            await asyncio.Event().wait()

        bridge._execute_action.side_effect = blocked
        await deliver(bridge, {"setupComplete": {}})
        bridge._mic_active = True
        await deliver(bridge, {"voiceActivity": {"type": "ACTIVITY_START"}},
                      {"toolCall": {"functionCalls": [call()]}})
        await asyncio.wait_for(started.wait(), timeout=2)
        await deliver(bridge, {"toolCallCancellation": {"ids": ["b", "a"]}},
                      {"serverContent": {"interrupted": True}})
        bridge._execute_action.assert_awaited_once()
        bridge._ws_send.assert_not_awaited()
        bridge._close_task.assert_awaited_once_with("cancelled", "barge_in")
        assert not bridge._pending
    asyncio.run(run())


def test_resume_only_same_session_and_clean_up_on_config_change():
    async def run():
        bridge = bridge_for_test()
        bridge._conn_sig = bridge._config_signature("gemini_live")
        await deliver(bridge, {"setupComplete": {}},
                      {"sessionResumptionUpdate": {"resumable": True, "newHandle": "abc"}})
        assert bridge._resume_handle == "abc"
        bridge._get_cfg().model = "gemini-4-live"
        await bridge.on_config_updated()
        assert bridge._resume_handle is None and not bridge._ready.is_set()
    asyncio.run(run())


def test_video_alone_and_late_calls_do_not_drive_desktop():
    async def run():
        bridge = bridge_for_test()
        await deliver(bridge, {"setupComplete": {}}, {"toolCall": {"functionCalls": [call()]}})
        await asyncio.gather(*bridge._pending.values())
        bridge._execute_action.assert_not_awaited()
        await deliver(bridge, {"serverContent": {"turnComplete": True}})
        bridge._mic_active = True
        await deliver(bridge, {"toolCall": {"functionCalls": [call("early")]}},
                      {"voiceActivity": {"type": "ACTIVITY_START"}})
        await asyncio.gather(*bridge._pending.values())
        await deliver(bridge, {"serverContent": {"turnComplete": True}},
                      {"toolCall": {"functionCalls": [call("late")]}})
        await asyncio.gather(*bridge._pending.values())
        bridge._execute_action.assert_not_awaited()
    asyncio.run(run())


def test_runtime_switch_drops_other_provider_token(tmp_path):
    from starlette.testclient import TestClient
    from skydive_agent.agent.runtime import SkyDiveRuntime
    from skydive_agent.api.server import create_app
    from skydive_agent.audio.asr import MockASR
    from skydive_agent.config import AppConfig, VADConfig

    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.dry_run = True
    cfg.context.runs_dir = str(tmp_path)
    cfg.llm.api_key_value = "other-provider"
    rt = SkyDiveRuntime(cfg, asr=MockASR(""))
    with TestClient(create_app(runtime=rt)) as client:
        live = {"dialect": "gemini_live", "url": DEFAULT_LIVE_URL, "model": "gemini-4-live"}
        assert not client.post("/v1/config", json=live).json()["has_token"]
        assert client.post("/v1/config", json={"token": "mock"}).json()["has_token"]
        assert client.post("/v1/config", json={"model": "gemini-live-1"}).json()["has_token"]
        assert not client.post("/v1/config", json={"url": "wss://gateway.invalid/ws"}).json()["has_token"]
