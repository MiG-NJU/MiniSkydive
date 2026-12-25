"""Offline regression coverage for Live. No real credentials or OS actions."""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from skydive_agent.config import LLMConfig
from skydive_agent.llm.gemini_live import DEFAULT_LIVE_URL, build_setup, parse_tool_action
from skydive_agent.llm.realtime_bridge import RealtimeSessionBridge, build_realtime_endpoint
from skydive_agent.types import ActionCommand, ActionResult, ScreenFrame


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


@pytest.fixture
def prompt_bridge(monkeypatch):
    from types import SimpleNamespace
    from skydive_agent.llm import realtime_bridge as rt

    bridge = bridge_for_test()
    # Keep coverage of the streaming fallback for custom gateways.
    bridge._get_cfg().base_url = "wss://gateway.invalid/live"
    bridge.ensure_connected = AsyncMock(return_value=True)
    bridge._ws = AsyncMock()
    bridge._ws.ping.side_effect = lambda: advance(0)
    clock = SimpleNamespace(now=100.0)
    clock.monotonic = lambda: clock.now

    async def advance(delay):
        clock.now += delay

    monkeypatch.setattr(rt, "time", SimpleNamespace(monotonic=clock.monotonic, perf_counter=clock.monotonic))
    monkeypatch.setattr(rt.asyncio, "sleep", advance)
    monkeypatch.setattr(rt, "_GEMINI_FRAME_LEAD_S", 0.3)
    return bridge, clock


@pytest.mark.parametrize("age, wait, uploads", [
    (None, 0.3, 1), (0.1, 0.2, 1), (1.4, 0, 1), (3.1, 0.3, 2),
])
def test_gemini_prompt_skips_wait_for_settled_frame(prompt_bridge, age, wait, uploads):
    bridge, clock = prompt_bridge

    async def run():
        if age is not None:
            await bridge.push_frame(bridge._get_latest_frame())
            await bridge._video_ack
            clock.now += age
        start = clock.now
        assert await bridge.submit_text("select target")
        assert clock.now - start == pytest.approx(wait)
        inputs = [c.args[0]["realtimeInput"] for c in bridge._ws_send.await_args_list]
        assert [list(data) for data in inputs] == [["video"]] * uploads + [["text"]]

    asyncio.run(run())


def test_gemini_prompt_refreshes_changed_frame_after_rate_limit(prompt_bridge):
    bridge, clock = prompt_bridge

    async def run():
        await bridge.push_frame(bridge._get_latest_frame())
        clock.now += 0.2
        frames = iter([ScreenFrame(b"intermediate", 800, 500), ScreenFrame(b"new", 800, 500)])
        bridge._get_latest_frame = lambda: next(frames)
        assert await bridge.submit_text("select target")
        assert clock.now == pytest.approx(101.3)
        inputs = [c.args[0]["realtimeInput"] for c in bridge._ws_send.await_args_list]
        assert inputs[1]["video"]["data"] == "bmV3"
        assert inputs[2] == {"text": "select target"}

    asyncio.run(run())


def test_gemini_prompt_aborts_if_frame_send_failed(prompt_bridge):
    bridge, _ = prompt_bridge
    bridge._ws_send.return_value = False
    assert not asyncio.run(bridge.submit_text("select target"))
    bridge._ws_send.assert_awaited_once()
    assert "video" in bridge._ws_send.await_args.args[0]["realtimeInput"]
    assert bridge._last_video_jpeg is None
    bridge._close_task.assert_awaited_once_with("cancelled", "send_failed")


def test_gemini_prompt_interrupted_before_text(prompt_bridge, monkeypatch):
    bridge, clock = prompt_bridge

    async def interrupt(delay):
        clock.now += 4
        await bridge.push_frame(ScreenFrame(b"background", 800, 500))
        await deliver(bridge, {"toolCall": {"functionCalls": [call()]}},
                      {"serverContent": {"interrupted": True}})
        # Simulate the next voice request starting while the old sender wakes up.
        bridge._active_turn_opened_task = True

    async def run():
        await deliver(bridge, {"setupComplete": {}})
        monkeypatch.setattr(asyncio, "sleep", interrupt)
        assert not await bridge.submit_text("select target")
        assert bridge._active_turn_opened_task
        bridge._execute_action.assert_not_awaited()
        bridge._close_task.assert_awaited_once_with("cancelled", "barge_in")
        sent = [c.args[0] for c in bridge._ws_send.await_args_list]
        assert len(sent) == 2
        assert "video" in sent[0]["realtimeInput"]
        assert not sent[1]["toolResponse"]["functionResponses"][0]["response"]["ok"]

    asyncio.run(run())


def test_high_resolution_only_for_supported_live_models():
    for model in ("gemini-live-1", "models/gemini-4-live"):
        assert build_setup(model)["generationConfig"]["mediaResolution"] == "MEDIA_RESOLUTION_HIGH"
    assert "mediaResolution" not in build_setup("custom")["generationConfig"]


@pytest.mark.parametrize("ack", [True, False])
@pytest.mark.parametrize("size", [1024, 200_000])
def test_gemini_prompt_waits_for_pong_before_frame_lead(prompt_bridge, ack, size):
    bridge, clock = prompt_bridge
    bridge._get_latest_frame = lambda: ScreenFrame(b"x" * size, 2560, 1440)

    async def receive_pong():
        clock.now += 0.4
        if not ack:
            raise TimeoutError

    async def run():
        bridge._ws = AsyncMock()
        bridge._ws.ping.return_value = receive_pong()
        assert await bridge.submit_text("select target") is ack
        assert clock.now == pytest.approx(100.7 if ack else 100.4)
        inputs = [c.args[0]["realtimeInput"] for c in bridge._ws_send.await_args_list]
        assert [list(data) for data in inputs] == ([["video"], ["text"]] if ack else [["video"]])

    asyncio.run(run())


def test_background_ack_overlaps_typing_and_cannot_survive_disconnect(prompt_bridge):
    bridge, clock = prompt_bridge

    async def run():
        await bridge.push_frame(bridge._get_latest_frame())
        await bridge._video_ack
        clock.now += 0.25
        assert await bridge.submit_text("select target")
        assert clock.now == pytest.approx(100.3)
        bridge._ws.ping.assert_awaited_once()
        await bridge.aclose()
        assert bridge._video_ack is None and bridge._last_video_jpeg is None

    asyncio.run(run())


def test_interrupted_during_pong_never_sends_text(prompt_bridge):
    bridge, _ = prompt_bridge

    async def run():
        blocked = asyncio.Event()

        async def wait():
            blocked.set()
            await asyncio.Event().wait()

        bridge._ws.ping.side_effect = wait
        sending = asyncio.create_task(bridge.submit_text("select target"))
        await asyncio.wait_for(blocked.wait(), 1)
        await bridge.cancel_current()
        assert not await asyncio.wait_for(sending, 1)
        bridge._ws_send.assert_awaited_once()
        bridge._close_task.assert_awaited_once_with("cancelled", "user_stop")

    asyncio.run(run())


@pytest.mark.parametrize("model", ["gemini-live-1", "models/gemini-4-live"])
@pytest.mark.parametrize("previous", ["none", "changed", "pending", "stale", "ready"])
def test_google_prompt_reuses_only_identical_frames(prompt_bridge, model, previous):
    bridge, clock = prompt_bridge
    bridge._get_cfg().base_url = DEFAULT_LIVE_URL
    bridge._get_cfg().model = model

    async def run():
        if previous != "none":
            # A live microphone can already have streamed a frame.
            bridge._mic_active = True
            image = bridge._get_latest_frame()
            if previous == "changed":
                image = ScreenFrame(b"old", 800, 500)
            await bridge.push_frame(image)
            if previous != "pending":
                await bridge._video_ack
            clock.now += 4 if previous == "stale" else 0.5
        start = clock.now
        assert await bridge.submit_text("select target")
        elapsed = {"none": 0, "ready": 0, "pending": 0.3, "stale": 0.3, "changed": 0}
        assert clock.now - start == pytest.approx(elapsed[previous])
        final = bridge._ws_send.await_args.args[0]
        if previous == "changed":
            image, instruction = final["clientContent"]["turns"][0]["parts"]
            assert image["inlineData"]["data"] == "aW1hZ2U="
            assert instruction["text"].endswith("\nselect target")
            assert "replaces" in instruction["text"]
        elif previous != "none":
            assert final == {"realtimeInput": {"text": "select target"}}
            video = bridge._ws_send.await_args_list[-2].args[0]["realtimeInput"]["video"]
            assert video["data"] == "aW1hZ2U="
        else:
            assert final == {"clientContent": {
                "turns": [{"role": "user", "parts": [
                    {"inlineData": {"mimeType": "image/jpeg", "data": "aW1hZ2U="}},
                    {"text": "select target"},
                ]}],
                "turnComplete": True,
            }}
            assert bridge._last_video_jpeg is None
        await bridge.aclose()

    asyncio.run(run())


def test_inline_send_failure_does_not_replay_text(prompt_bridge):
    bridge, _ = prompt_bridge
    bridge._get_cfg().base_url = DEFAULT_LIVE_URL
    bridge._ws_send.return_value = False
    assert not asyncio.run(bridge.submit_text("select target"))
    bridge._ws_send.assert_awaited_once()
    assert "clientContent" in bridge._ws_send.await_args.args[0]
    bridge._close_task.assert_awaited_once_with("cancelled", "send_failed")


@pytest.mark.parametrize("model", ["gemini-live-1", "gemini-4-live"])
def test_text_only_screen_does_not_seed_old_positions(prompt_bridge, model):
    bridge, clock = prompt_bridge
    bridge._get_cfg().base_url = DEFAULT_LIVE_URL
    bridge._get_cfg().model = model

    async def run():
        before = ScreenFrame(b"old", 800, 500)
        await bridge.push_frame(before, 1.0)
        bridge.ensure_connected.assert_awaited_once()
        bridge._ws_send.assert_not_awaited()
        clock.now += 0.45
        assert await bridge.submit_text("choose latest target")
        bridge._ws_send.assert_awaited_once()
        parts = bridge._ws_send.await_args.args[0]["clientContent"]["turns"][0]["parts"]
        assert parts[0]["inlineData"]["data"] == "aW1hZ2U="
        assert clock.now == pytest.approx(100.45)
        bridge._mic_active = True
        await bridge.push_frame(before, 1.0)
        bridge._ws_send.assert_awaited_once()
        await deliver(bridge, {"setupComplete": {}}, {"serverContent": {"turnComplete": True}})
        bridge._mic_active = True
        await bridge.push_frame(before, 1.0)
        assert "video" in bridge._ws_send.await_args.args[0]["realtimeInput"]
        await bridge.aclose()

    asyncio.run(run())


def test_intermediate_utterance_keeps_pending_action_until_idle():
    async def run():
        bridge = bridge_for_test()
        bridge.ensure_connected = AsyncMock(return_value=True)
        started, release = asyncio.Event(), asyncio.Event()

        async def execute(cmd, _):
            started.set()
            await release.wait()
            return ActionResult(command=cmd)

        bridge._execute_action.side_effect = execute
        await deliver(bridge, {"setupComplete": {}})
        assert await bridge.submit_text("move once")
        await deliver(bridge, {"toolCall": {"functionCalls": [call()]}})
        await asyncio.wait_for(started.wait(), 1)
        await deliver(bridge, {"serverContent": {"turnComplete": True, "interactionStatus": "IN_PROGRESS"}})
        bridge._close_task.assert_not_awaited()
        assert bridge.busy and not bridge._pending["a"].done()
        release.set()
        await asyncio.gather(*bridge._pending.values())
        await deliver(bridge, {"serverContent": {"turnComplete": True, "interactionStatus": "IDLE"}})
        bridge._close_task.assert_awaited_once_with("completed", "completed")
        assert not bridge.busy
        await bridge.aclose()

    asyncio.run(run())


def test_custom_gateway_key_is_never_reinserted_in_url(monkeypatch):
    for env in ("SKYDIVE_API_TOKEN", "SKYDIVE_LLM_API_KEY", "SKYDIVE_DS_LLM_API_KEY"):
        monkeypatch.delenv(env, raising=False)
    cfg = LLMConfig(dialect="gemini_live", base_url="wss://gateway.invalid/ws?key=fixture&a=1&a=2")
    url, headers = build_realtime_endpoint(cfg, cfg.dialect)
    assert url == "wss://gateway.invalid/ws?a=1&a=2"
    assert headers == {"x-goog-api-key": "fixture"}
    cfg.api_key_cleared = True
    assert build_realtime_endpoint(cfg, cfg.dialect) == (url, {})


def test_ambiguous_batch_and_empty_answer_are_not_successful():
    async def run():
        for batch, expected in (([], "empty_response"), ([call("a"), call("b")], "ambiguous_actions")):
            bridge = bridge_for_test()
            bridge.ensure_connected = AsyncMock(return_value=True)
            await deliver(bridge, {"setupComplete": {}})
            assert await bridge.submit_text("choose one")
            await deliver(bridge, {"toolCall": {"functionCalls": batch}})
            await asyncio.gather(*bridge._pending.values())
            await deliver(bridge, {"serverContent": {"turnComplete": True}})
            bridge._execute_action.assert_not_awaited()
            bridge._close_task.assert_awaited_once_with(expected, expected)
            await bridge.aclose()

    asyncio.run(run())


def test_low_reasoning_is_explicit_and_has_matching_tool_mode():
    assert LLMConfig().gemini_live_thinking is False
    for model in ("gemini-live-1", "gemini-4-live"):
        fast = build_setup(model)
        low = build_setup(model, thinking=True)
        assert fast["tools"][0]["functionDeclarations"][0]["behavior"] == "BLOCKING"
        assert "thinkingConfig" not in fast["generationConfig"]
        assert low["tools"][0]["functionDeclarations"][0]["behavior"] == "NON_BLOCKING"
        assert low["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "LOW"}
    custom = build_setup("custom", thinking=True)
    assert "behavior" not in custom["tools"][0]["functionDeclarations"][0]
    assert "thinkingConfig" not in custom["generationConfig"]

    bridge = bridge_for_test()
    sig_fast = bridge._config_signature("gemini_live")
    bridge._get_cfg().gemini_live_thinking = True
    sig_low = bridge._config_signature("gemini_live")
    assert sig_fast != sig_low and sig_low[-1] is True
    bridge._get_cfg().base_url = "wss://gateway.invalid/ws"
    assert bridge._config_signature("gemini_live")[-1] is False


def test_accept_only_one_quoted_enter_key():
    assert parse_tool_action(call(command='press "Enter"')).args["keys"] == ["enter"]
    assert parse_tool_action(call(command='press "enter" ctrl+s')) is None
    assert parse_tool_action(call(command='press "enter"\nclick 20 20')) is None


def test_abandoned_background_reasoning_times_out_but_idle_socket_does_not():
    async def run():
        bridge = bridge_for_test()
        bridge.ensure_connected = AsyncMock(return_value=True)
        bridge._get_cfg().timeout_s = 0.05

        async def incoming():
            yield '{"setupComplete": {}}'
            await asyncio.sleep(0.1)
            assert await bridge.submit_text("select target")
            yield '{"serverContent":{"turnComplete":true,"interactionStatus":"IN_PROGRESS"}}'
            await asyncio.Event().wait()

        with pytest.raises(TimeoutError):
            await bridge._consume_gemini_live(incoming())
        assert bridge._gemini_deadline is None
        bridge._execute_action.assert_not_awaited()
        await bridge.aclose()

    asyncio.run(run())


def test_no_screenshot_no_pointer_and_no_retry_after_failed_action():
    async def run():
        bridge = bridge_for_test()
        bridge.ensure_connected = AsyncMock(return_value=True)
        bridge._get_latest_frame = lambda: None
        await deliver(bridge, {"setupComplete": {}})
        assert await bridge.submit_text("is the button visible?")
        await deliver(bridge, {"toolCall": {"functionCalls": [call("a", "click 100 200")]}})
        await asyncio.gather(*bridge._pending.values())
        await deliver(bridge, {"toolCall": {"functionCalls": [call("b", "click 100 200")]}})
        bridge._execute_action.assert_not_awaited()
        replies = [c.args[0]["toolResponse"]["functionResponses"][0] for c in
                   bridge._ws_send.await_args_list if "toolResponse" in c.args[0]]
        assert [r["id"] for r in replies] == ["a", "b"]
        assert all(not r["response"]["ok"] for r in replies)
        bridge._close_task.assert_awaited_once_with("action_failed", "action_failed")
        await bridge.aclose()

    asyncio.run(run())


def test_post_action_settle_waits_for_real_gui_actions_only(monkeypatch):
    async def run():
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)

        monkeypatch.setattr(asyncio, "sleep", fake_sleep)
        bridge = bridge_for_test()
        bridge.ensure_connected = AsyncMock(return_value=True)
        bridge._get_post_action_settle_ms = lambda: 250
        await deliver(bridge, {"setupComplete": {}})
        assert await bridge.submit_text("click then wait")
        for cid, cmd, sim in (("a", "click 200 300 left", False), ("b", "wait 400", False),
                              ("c", "clear", False), ("d", "click 200 300 left", True)):
            bridge._execute_action.return_value = ActionResult(
                command=ActionCommand("click", {}, cmd), ok=True, simulated=sim,
            )
            await deliver(bridge, {"toolCall": {"functionCalls": [call(cid, cmd)]}})
            await asyncio.gather(*bridge._pending.values())
        assert sleeps == [pytest.approx(0.25)]
        await bridge.aclose()

    asyncio.run(run())
