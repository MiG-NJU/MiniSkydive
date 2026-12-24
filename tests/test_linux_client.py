from __future__ import annotations


# === test_linux_realtime_virtual_cursor.py ===
"""Comprehensive tests for:
1) Linux executor, Linux Floating Companion UI, and device target routing
2) OpenAI Realtime WebSocket API (`/v1/realtime`) full-duplex voice, vision & multi-step GUI loop
3) Google Gemini Live WebSocket API (`BidiGenerateContent`) full-duplex audio, video & multi-step GUI loop
4) Virtual Agent Cursor (`cursor.move`) capability negotiation, toggle, and desktop glide/expiry
"""
import asyncio
import base64
import io
import json
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from linux.miniskydive_linux import MiniSkydiveLinuxClient, _HeadlessLinuxTkStub
from skydive_agent.actions.executor import make_platform_executor, normalize_device_target
from skydive_agent.actions.linux_executor import LinuxExecutor, coords_to_linux_screen, normalize_linux_keys
from skydive_agent.actions.parser import parse_action_line
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.server import create_app
from skydive_agent.api.skydive_session import MEDIA_HEADER
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, LLMConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult, UnifiedDualModeLLM
from skydive_agent.llm.realtime_bridge import build_realtime_endpoint, resolve_realtime_provider, resolve_ws_proxy
from skydive_agent.types import ScreenFrame
from windows.miniskydive_win import MiniSkydiveWindowsClient, _HeadlessTkStub


def _make_jpeg(w: int = 800, h: int = 500, color: tuple[int, int, int] = (24, 36, 52)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=60)
    return buf.getvalue()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# ---------------------------------------------------------------------------
# 1. Linux Executor + Linux Companion UI tests
# ---------------------------------------------------------------------------
def test_linux_target_executor_verbs_and_companion_ui(monkeypatch):
    assert normalize_device_target("linux") == "linux"
    assert normalize_device_target("auto", platform_override="linux") == "linux"
    ex = make_platform_executor(target="linux", dry_run=False, coord_space="pixel")
    assert isinstance(ex, LinuxExecutor)

    # Key normalization (`cmd+c` -> `ctrl+c`, `enter` -> `Return`)
    assert normalize_linux_keys(["cmd", "c"]) == ["ctrl", "c"]
    assert normalize_linux_keys(["shift", "enter"]) == ["shift", "Return"]

    # Pixel & normalized coordinate mapping
    frame = ScreenFrame(jpeg_bytes=b"x", width=1000, height=500, seq=1)
    assert coords_to_linux_screen(500, 250, frame=frame, bounds=(0, 0, 2000, 1000), coord_space="pixel") == (1000, 500)

    recorded_cmds: list[tuple[list[str], bytes | None]] = []

    def _fake_runner(argv: list[str], stdin_bytes: bytes | None) -> subprocess.CompletedProcess[bytes]:
        recorded_cmds.append((argv, stdin_bytes))
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    lex = LinuxExecutor(
        coord_space="pixel",
        bounds_provider=lambda: (0, 0, 1920, 1080),
        runner=_fake_runner,
    )

    async def _run_all() -> None:
        for line in (
            "click 500 250 left",
            "double_click 200 100",
            "right_click 300 150",
            "drag 100 100 400 300",
            "scroll 500 250 0 -3",
            'type "Hello Linux 中文"',
            "press cmd+l",
            'open_app "浏览器"',
            'open_url "https://example.com"',
            "stroke 100 100 200 150 300 120",
        ):
            cmd = parse_action_line(line)
            assert cmd is not None
            res = await lex.execute(cmd, frame)
            assert res.ok is True, f"LinuxExecutor failed on {line}: {res.error}"

    asyncio.run(_run_all())

    flat_argvs = [" ".join(a) for a, _ in recorded_cmds]
    assert any("xdotool mousemove 960 540 click 1" in s for s in flat_argvs)
    assert any("click --repeat 2" in s for s in flat_argvs)
    assert any("click 3" in s for s in flat_argvs)
    assert any("click --repeat 3 --delay 55 4" in s for s in flat_argvs)  # X11 wheel up (3 ticks)
    assert any("xclip -selection clipboard" in s for s in flat_argvs)
    assert any("xdotool key --clearmodifiers ctrl+l" in s for s in flat_argvs)
    assert any("google-chrome" in s for s in flat_argvs)
    assert any("xdg-open https://example.com" in s for s in flat_argvs)

    # Linux Companion UI state sync + Virtual Agent Cursor glide & auto-hide
    lc = MiniSkydiveLinuxClient(
        "ws://127.0.0.1:8790/v1/session",
        tk_module=_HeadlessLinuxTkStub,
        owns_backend=False,
        virtual_cursor=True,
    )
    lc.ui_queue.put(("cursor", (640, 360, "click")))
    lc._ui_tick()
    assert lc._cursor_visible is True
    assert lc.cursor_lbl.get() == "↖ AI ●"

    # Expire cursor -> withdraws cleanly
    lc._cursor_expiry = time.monotonic() - 0.1
    lc._ui_tick()
    assert lc._cursor_visible is False
    assert lc.cursor_win.config_kwargs.get("visible") is False

    # Server `live.state(on=False)` syncs Linux bar to Mic OFF / PAUSED
    lc.ui_queue.put(("live_state", {"on": False, "status_hint": "Paused"}))
    lc._ui_tick()
    assert lc.live_on is False
    assert lc.mic_btn.get() == "○ Mic OFF"
    assert lc.state_lbl.get() == "PAUSED"
    lc._quit_app()


# ---------------------------------------------------------------------------
# 2. HTTP OpenAI & Gemini Official Endpoint Compatibility + Dialect Detection
# ---------------------------------------------------------------------------
def test_realtime_provider_detection_and_official_http_payload_cleanliness(monkeypatch):
    import urllib.request

    assert resolve_realtime_provider(LLMConfig(dialect="deepseek", model="deepseek-v4")) is None
    assert resolve_realtime_provider(LLMConfig(dialect="openai_realtime", model="gpt-realtime-2.1-mini")) == "openai_realtime"
    assert resolve_realtime_provider(LLMConfig(dialect="deepseek", model="gpt-4o-realtime-preview")) == "openai_realtime"
    assert resolve_realtime_provider(LLMConfig(dialect="gemini_live", model="gemini-2.0-flash-exp")) == "gemini_live"
    assert resolve_realtime_provider(LLMConfig(dialect="deepseek", model="gemini-4-live")) == "gemini_live"

    # Leftover local default URL `http://127.0.0.1:8000/v1` + `your-vision-model` must auto-upgrade on Windows!
    oai_def_url, _ = build_realtime_endpoint(
        LLMConfig(dialect="openai_realtime", base_url="http://127.0.0.1:8000/v1", model="your-vision-model", api_key_value="sk-w"),
        "openai_realtime",
    )
    assert oai_def_url == "wss://api.openai.com/v1/realtime?model=gpt-realtime-2.1-mini"

    # Clash / v2rayN Windows System Proxy returns BOTH `socks` and `https`/`http` -> MUST pick HTTP CONNECT (`http://...`)
    # instead of `socks5h://` so Windows never crashes without `python-socks`!
    monkeypatch.setattr(
        urllib.request,
        "getproxies",
        lambda: {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890", "socks": "http://127.0.0.1:7890"},
    )
    monkeypatch.setattr(urllib.request, "proxy_bypass", lambda _h: False)
    assert resolve_ws_proxy("wss://api.openai.com/v1/realtime") == "http://127.0.0.1:7890"
    assert resolve_ws_proxy("ws://127.0.0.1:8790/v1/session") is None

    oai_url, oai_hdr = build_realtime_endpoint(
        LLMConfig(dialect="openai_realtime", base_url="https://api.openai.com/v1", model="gpt-4o-realtime-preview", api_key_value="sk-test123"),
        "openai_realtime",
    )
    assert oai_url == oai_def_url  # Retired preview preset migrates to the GA default.
    assert "openai-beta" not in {name.lower() for name in oai_hdr}
    assert oai_hdr["Authorization"] == "Bearer sk-test123"

    gem_url, gem_hdr = build_realtime_endpoint(
        LLMConfig(dialect="gemini_live", base_url="", model="gemini-4-live", api_key_value="AIzaSyTest"),
        "gemini_live",
    )
    assert "BidiGenerateContent" in gem_url and "key=" not in gem_url and "AIzaSyTest" not in gem_url
    assert gem_hdr["x-goog-api-key"] == "AIzaSyTest"

    # Official HTTP OpenAI / Gemini endpoints must NOT receive vLLM-only `chat_template_kwargs`
    c_oai = UnifiedDualModeLLM(LLMConfig(dialect="openai", base_url="https://api.openai.com/v1", model="gpt-4.1"))
    assert "chat_template_kwargs" not in c_oai.build_fast_action_payload([{"role": "user", "content": "hi"}])
    asyncio.run(c_oai.aclose())

    c_ds = UnifiedDualModeLLM(LLMConfig(dialect="deepseek", base_url="http://127.0.0.1:8000/v1", model="ds"))
    assert "chat_template_kwargs" in c_ds.build_fast_action_payload([{"role": "user", "content": "hi"}])
    assert "x-opencode-session" not in c_ds._headers()
    asyncio.run(c_ds.aclose())

    # OpenCode Go (`opencode.ai` or `oc_sk_...` key) auto-injects `x-opencode-session` and omits `chat_template_kwargs`
    c_oc = UnifiedDualModeLLM(
        LLMConfig(base_url="https://opencode.ai/inference/go/v1", model="kimi-k2.5", api_key_value="oc_sk_demo123"),
        session_id="sess42",
    )
    oc_h = c_oc._headers()
    assert oc_h["x-opencode-session"] == "ses_sess42"
    assert oc_h["Authorization"] == "Bearer oc_sk_demo123"
    assert "chat_template_kwargs" not in c_oc.build_fast_action_payload([{"role": "user", "content": "hi"}])
    asyncio.run(c_oc.aclose())


# ---------------------------------------------------------------------------
# 3. OpenAI Realtime WebSocket API End-to-End (Voice + Vision + 2-Step GUI)
# ---------------------------------------------------------------------------
def test_openai_realtime_websocket_bridge_voice_and_multistep_gui(tmp_path):
    import websockets

    received: list[dict[str, Any]] = []
    handshakes: list[tuple[str, str, bool]] = []
    ready = threading.Event()
    stop = threading.Event()
    initial = _make_jpeg()
    fresh = _make_jpeg(color=(80, 120, 160))
    pcm24k = np.arange(2400, dtype="<i2").tobytes()
    goal = "Click center button"
    transcript = "语音测试你好"
    greeting = "你好，OpenAI Realtime 已连接"
    # Even a valid action on its own line is inert in assistant text.
    final_reply = "click 30 40 left\n已完成点击确认"
    call = {
        "type": "function_call", "name": "desktop_action", "call_id": "call_click",
        "arguments": json.dumps({"command": "click 500 500 left"}),
    }

    async def _mock_openai_realtime_handler(ws: Any) -> None:
        request = getattr(ws, "request", None)
        headers = request.headers if request is not None else ws.request_headers
        path = request.path if request is not None else ws.path
        handshakes.append((path, headers.get("Authorization"), "OpenAI-Beta" in headers))

        async def send(event: str, **fields: Any) -> None:
            await ws.send(json.dumps({"type": event, **fields}))

        async def respond(response_id: str, metadata: dict, text: str = "") -> None:
            await send("response.created", response={"id": response_id, "status": "in_progress"})
            if text:
                for delta in text.splitlines(keepends=True):
                    await send("response.output_text.delta", response_id=response_id, delta=delta)
                output = [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}]
            else:
                output = [call]
            await send("response.done", response={"id": response_id, "metadata": metadata, "status": "completed", "output": output})

        await send("session.created", session={"id": "session_1", "type": "realtime"})
        turn = 0
        async for raw in ws:
            event = json.loads(raw)
            received.append(event)
            if event["type"] == "session.update":
                await send("session.updated", session=event["session"])
            elif event["type"] == "input_audio_buffer.append":
                await send("input_audio_buffer.speech_started", item_id="voice", audio_start_ms=0)
                await send("input_audio_buffer.speech_stopped", item_id="voice", audio_end_ms=100)
                await send("conversation.item.input_audio_transcription.completed", item_id="voice", transcript=transcript)
                await send("input_audio_buffer.committed", item_id="voice")
            elif event["type"] == "response.create":
                turn += 1
                metadata = event["response"]["metadata"]
                if turn == 1:
                    # An interrupted request may arrive after the new voice command.
                    await respond("late_call", {"request_id": "superseded"})
                    await respond("voice_reply", metadata, greeting)
                elif turn == 2:
                    await respond("click_request", metadata)
                else:
                    await respond("confirmation", metadata, final_reply)
                    await ws.wait_closed()
                    return

    async def serve() -> None:
        nonlocal port
        async with websockets.serve(_mock_openai_realtime_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            ready.set()
            while not stop.is_set():
                await asyncio.sleep(0.05)

    port = 0
    thread = threading.Thread(target=lambda: asyncio.run(serve()), daemon=True)
    thread.start()
    try:
        assert ready.wait(timeout=5)
        cfg = AppConfig()
        cfg.context.runs_dir = str(tmp_path)
        cfg.llm.dialect = "openai_realtime"
        cfg.llm.base_url = f"ws://127.0.0.1:{port}/v1/realtime"
        cfg.llm.model = "gpt-realtime-2.1-mini"
        cfg.llm.api_key_value = "mock-realtime-token"
        rt = SkyDiveRuntime(cfg, asr=MockASR("unused"), history=HistoryStore(tmp_path, session_id="rt-oai"))
        app = create_app(runtime=rt)

        async def bounded_app(scope, receive, send):
            async with asyncio.timeout(15 if scope["type"] == "websocket" else None):
                await app(scope, receive, send)

        with TestClient(bounded_app) as client, client.websocket_connect("/v1/session") as ws:
            ws.send_json({
                "type": "session.create",
                "data": {
                    "mode": "drive",
                    "capabilities": ["fresh_frame", "virtual_cursor"],
                    "displays": [{"id": 1, "width_pt": 800, "height_pt": 500, "scale": 1.0, "origin": [0, 0]}],
                },
            })
            ws.receive_json()
            ws.receive_json()
            ws.send_bytes(MEDIA_HEADER.pack(1, 0.05, 1) + initial)
            ws.send_bytes(MEDIA_HEADER.pack(2, 0.10, 1) + pcm24k)

            commands: list[str] = []
            cursor_moves: list[dict[str, Any]] = []
            transcripts: list[str] = []
            for phase, expected_reply in (("voice", greeting), ("desktop", final_reply)):
                if phase == "desktop":
                    ws.send_json({"type": "input.text.append", "data": {"text": goal}})
                captions: list[str] = []
                for _ in range(45):
                    event = ws.receive_json()
                    kind, data = event["type"], event["data"]
                    if kind == "live.transcript" and data.get("role") == "user" and data.get("final"):
                        transcripts.append(data["text"])
                    elif kind == "say":
                        captions.append(data["text"])
                    elif kind == "cursor.move":
                        cursor_moves.append(data)
                    elif kind == "computer.commands":
                        assert phase == "desktop"
                        [cmd] = data["cmds"]
                        commands.append(cmd["line"])
                        assert commands == ["click 400 250"]
                        results = [{"cmd_id": cmd["cmd_id"], "ok": True, "exec_ms": 9.5}]
                        ws.send_json({"type": "computer.command.results", "data": {"results": results}})
                    elif kind == "media.frame.request":
                        assert commands == ["click 400 250"]
                        ws.send_bytes(MEDIA_HEADER.pack(1, 0.4, 2) + fresh)
                        ws.send_json({"type": "media.frame.result", "data": {"request_id": data["request_id"], "ok": True, "seq": 2}})
                    elif kind == "error":
                        raise AssertionError(data)
                    elif kind == "task.outcome":
                        assert data["outcome"] == "completed"
                        break
                else:
                    raise AssertionError(f"Realtime did not finish {phase} task")
                assert "".join(captions) == expected_reply

            assert transcripts == [transcript]
            assert commands == ["click 400 250"]
            assert cursor_moves
            assert abs(cursor_moves[0]["nx"] - 0.5) < 0.01
            assert abs(cursor_moves[0]["ny"] - 0.5) < 0.01

            assert handshakes == [(f"/v1/realtime?model={cfg.llm.model}", "Bearer mock-realtime-token", False)]
            assert received[0]["type"] == "session.update"
            session = received[0]["session"]
            assert session["type"] == "realtime" and session["output_modalities"] == ["text"]
            beta_fields = {"modalities", "input_audio_format", "input_audio_transcription", "turn_detection", "temperature"}
            assert beta_fields.isdisjoint(session)
            audio = session["audio"]["input"]
            assert audio["format"] == {"type": "audio/pcm", "rate": 24000}
            assert audio["turn_detection"]["type"] == "server_vad"
            assert audio["transcription"]["model"] == "gpt-transcribe"
            [tool] = [tool for tool in session["tools"] if tool["name"] == "desktop_action"]
            assert tool["type"] == "function" and tool["parameters"]["required"] == ["command"]
            [chunk] = [event for event in received if event["type"] == "input_audio_buffer.append"]
            assert base64.b64decode(chunk["audio"]) == pcm24k

            voice, first, followup = [i for i, event in enumerate(received) if event["type"] == "response.create"]
            assert audio["turn_detection"]["create_response"] is False
            assert len({received[i]["response"]["metadata"]["request_id"] for i in (voice, first, followup)}) == 3
            for index in (voice, first, followup):
                assert "modalities" not in received[index].get("response", {})
            parts = [
                part for event in received[:first] if event["type"] == "conversation.item.create"
                for part in event["item"]["content"]
            ]
            assert any(part["type"] == "input_text" and goal in part["text"] for part in parts)
            initial_url = "data:image/jpeg;base64," + base64.b64encode(initial).decode("ascii")
            assert any(part["type"] == "input_image" and part["image_url"] == initial_url for part in parts)
            result_event, image_event = received[first + 1:followup]
            assert result_event["type"] == image_event["type"] == "conversation.item.create"
            result = result_event["item"]
            assert result["type"] == "function_call_output" and result["call_id"] == call["call_id"]
            assert json.loads(result["output"])["ok"] is True
            assert image_event["item"]["role"] == "user"
            [image] = image_event["item"]["content"]
            assert image["type"] == "input_image" and image["image_url"].startswith("data:image/jpeg;base64,")
            assert base64.b64decode(image["image_url"].split(",", 1)[1]) == fresh
    finally:
        stop.set()
        thread.join(timeout=2)


# ---------------------------------------------------------------------------
# 4. Google Gemini Live (`BidiGenerateContent`) End-to-End (Audio/Video/GUI)
# ---------------------------------------------------------------------------
def test_gemini_live_websocket_bridge_bidi_audio_video_and_gui(tmp_path):
    import websockets

    gem_port = _free_port()
    gem_received: list[dict[str, Any]] = []
    ready_evt = threading.Event()
    stop_evt = threading.Event()
    initial_jpeg = _make_jpeg(800, 500)
    fresh_jpeg = _make_jpeg(800, 500, (90, 60, 40))
    goal = "Click center button"
    call = {"id": "click1", "name": "desktop_action", "args": {"command": "click 500 500 left"}}
    spoken_command = "click 30 40 left\n"
    reply = "Gemini Live 已完成点击"

    async def _mock_gemini_live_handler(ws: Any) -> None:
        async for raw in ws:
            ev = json.loads(raw)
            gem_received.append(ev)
            realtime = ev.get("realtimeInput", {})
            if "setup" in ev:
                await ws.send(json.dumps({"setupComplete": {}}))
                await ws.send(json.dumps({"sessionResumptionUpdate": {"newHandle": "mock-handle", "resumable": True}}))
            elif "text" in realtime:
                await ws.send(json.dumps({"toolCall": {"functionCalls": [call]}}))
            elif "toolResponse" in ev:
                # Neither model text nor speech transcriptions are executable actions.
                await ws.send(json.dumps({"serverContent": {"modelTurn": {"parts": [{"text": "click 10 20 left\n"}]}}}))
                await ws.send(json.dumps({"serverContent": {"outputTranscription": {"text": spoken_command}}}))
                await ws.send(json.dumps({"serverContent": {"outputTranscription": {"text": reply, "finished": True}}}))
                await ws.send(json.dumps({"serverContent": {"turnComplete": True}}))
                await ws.wait_closed()
                return

    def _run_gem_server() -> None:
        async def _serve() -> None:
            async with websockets.serve(_mock_gemini_live_handler, "127.0.0.1", gem_port):
                ready_evt.set()
                while not stop_evt.is_set():
                    await asyncio.sleep(0.05)

        asyncio.run(_serve())

    t_srv = threading.Thread(target=_run_gem_server, daemon=True)
    t_srv.start()
    assert ready_evt.wait(timeout=5)

    try:
        cfg = AppConfig()
        cfg.context.runs_dir = str(tmp_path)
        cfg.llm.dialect = "gemini_live"
        cfg.llm.base_url = f"ws://127.0.0.1:{gem_port}/ws/BidiGenerateContent"
        cfg.llm.model = "gemini-4-live"
        cfg.llm.api_key_value = "AIzaLocalMockKey"

        rt = SkyDiveRuntime(cfg, asr=MockASR("unused"), history=HistoryStore(tmp_path, session_id="rt-gem"))
        app = create_app(runtime=rt)

        # Bound blocking receives if either side stops advancing the protocol.
        async def _bounded_app(scope, receive, send):
            async with asyncio.timeout(15 if scope["type"] == "websocket" else None):
                await app(scope, receive, send)

        with TestClient(_bounded_app) as client:
            with client.websocket_connect("/v1/session") as ws:
                ws.send_json(
                    {
                        "type": "session.create",
                        "data": {
                            "mode": "drive",
                            "capabilities": ["fresh_frame", "virtual_cursor"],
                            "displays": [{"id": 1, "width_pt": 800, "height_pt": 500, "scale": 1.0, "origin": [0, 0]}],
                        },
                    }
                )
                _ = ws.receive_json()
                _ = ws.receive_json()

                # Push screen frame + meta AND 24kHz audio chunk -> verify 16kHz audio + JPEG video forwarded to Gemini Live!
                ws.send_bytes(MEDIA_HEADER.pack(1, 0.05, 1) + initial_jpeg)
                ws.send_json({"type": "media.frame.meta", "data": {"seq": 1, "display": 1, "width": 800, "height": 500, "change_ratio": 0.4}})
                ws.send_bytes(MEDIA_HEADER.pack(2, 0.10, 1) + np.zeros(2400, dtype=np.int16).tobytes())

                ws.send_json({"type": "input.text.append", "data": {"text": goal}})

                cmds_seen: list[str] = []
                captions: list[str] = []
                for _ in range(45):
                    ev = ws.receive_json()
                    if ev["type"] == "computer.commands":
                        for c in ev["data"]["cmds"]:
                            cmds_seen.append(c["line"])
                            ws.send_json({"type": "computer.command.results", "data": {"results": [{"cmd_id": c["cmd_id"], "ok": True}]}})
                    elif ev["type"] == "media.frame.request":
                        assert cmds_seen == ["click 400 250"]
                        ws.send_bytes(MEDIA_HEADER.pack(1, 0.3, 2) + fresh_jpeg)
                        ws.send_json({"type": "media.frame.result", "data": {"request_id": ev["data"]["request_id"], "ok": True, "seq": 2}})
                    elif ev["type"] == "say":
                        captions.append(ev["data"]["text"])
                    elif ev["type"] == "error":
                        raise AssertionError(ev["data"])
                    elif ev["type"] == "task.outcome":
                        assert ev["data"]["outcome"] == "completed"
                        break
                else:
                    raise AssertionError("Gemini did not finish the task")

                assert cmds_seen == ["click 400 250"]
                assert captions == [spoken_command + reply]

                setup = gem_received[0]["setup"]
                assert setup["model"] == f"models/{cfg.llm.model}"
                assert setup["generationConfig"]["responseModalities"] == ["AUDIO"]
                assert "inputAudioTranscription" in setup and "outputAudioTranscription" in setup
                assert any(
                    fn["name"] == call["name"] and fn["behavior"] == "BLOCKING"
                    for tool in setup["tools"]
                    for fn in tool.get("functionDeclarations", [])
                )
                assert not any("clientContent" in ev for ev in gem_received)
                inputs = [ev["realtimeInput"] for ev in gem_received if "realtimeInput" in ev]
                assert [item["text"] for item in inputs if "text" in item] == [goal]
                [audio] = [item["audio"] for item in inputs if "audio" in item]
                assert audio["mimeType"] == "audio/pcm;rate=16000"
                # 2400 samples at 24 kHz become 1600 PCM16 samples at 16 kHz.
                assert abs(len(base64.b64decode(audio["data"])) - 3200) <= 4
                videos = [item["video"] for item in inputs if "video" in item]
                assert all(video["mimeType"] == "image/jpeg" for video in videos)
                assert base64.b64decode(videos[0]["data"]) == initial_jpeg
                [tool_response] = [ev["toolResponse"] for ev in gem_received if "toolResponse" in ev]
                [result] = tool_response["functionResponses"]
                assert result["id"] == call["id"] and result["name"] == call["name"]
                assert result["response"]["ok"] is True
                assert result["response"]["screenUpdated"] is True
                [part] = result["parts"]
                assert part["inlineData"]["mimeType"] == "image/jpeg"
                assert base64.b64decode(part["inlineData"]["data"]) == fresh_jpeg
    finally:
        stop_evt.set()
        t_srv.join(timeout=2.0)


# ---------------------------------------------------------------------------
# 5. Virtual Agent Cursor Runtime Toggle & Windows Canvas Glide/Cleanup
# ---------------------------------------------------------------------------
class _OneClickLLM:
    def __init__(self) -> None:
        self.last_usage: dict[str, int] = {}
        self.last_ttft_ms = 8.0

    async def stream_fast_action(self, _messages):
        yield "click 500 500 left\n"
        yield 'done "ok"\n'

    async def reflect_low_thinking(self, _messages) -> LLMCallResult:
        return LLMCallResult(
            content=json.dumps({"task_completed": True, "should_continue": False, "next_action_plan": "", "reason": "ok", "confidence": 0.99}),
            elapsed_ms=5.0,
        )

    async def aclose(self) -> None:
        return None


def test_virtual_cursor_toggle_and_windows_overlay_cleanup(tmp_path):
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path)
    rt = SkyDiveRuntime(cfg, llm=_OneClickLLM(), asr=MockASR("hi"), history=HistoryStore(tmp_path, session_id="vcur"))
    app = create_app(runtime=rt)

    with TestClient(app) as client:
        assert client.get("/v1/config").json()["virtual_cursor"] is True

        with client.websocket_connect("/v1/session") as ws:
            ws.send_json(
                {
                    "type": "session.create",
                    "data": {
                        "mode": "drive",
                        "capabilities": ["virtual_cursor"],
                        "displays": [{"id": 1, "width_pt": 800, "height_pt": 500, "scale": 1.0, "origin": [0, 0]}],
                    },
                }
            )
            _ = ws.receive_json()
            _ = ws.receive_json()
            ws.send_bytes(MEDIA_HEADER.pack(1, 0.05, 1) + _make_jpeg(800, 500))

            # Enabled -> emits `cursor.move`
            ws.send_json({"type": "input.text.append", "data": {"text": "Click 1"}})
            saw_cursor_on = False
            for _ in range(30):
                ev = ws.receive_json()
                if ev["type"] == "cursor.move":
                    saw_cursor_on = True
                elif ev["type"] == "computer.commands":
                    for c in ev["data"]["cmds"]:
                        ws.send_json({"type": "computer.command.results", "data": {"results": [{"cmd_id": c["cmd_id"], "ok": True}]}})
                elif ev["type"] == "task.updated" and ev["data"]["state"] == "done":
                    break
            assert saw_cursor_on is True

            # Toggle OFF via `/v1/config` -> zero `cursor.move` events emitted
            r_off = client.post("/v1/config", json={"virtual_cursor": False})
            assert r_off.status_code == 200 and r_off.json()["virtual_cursor"] is False

            ws.send_json({"type": "input.text.append", "data": {"text": "Click 2"}})
            saw_cursor_off = False
            for _ in range(30):
                ev = ws.receive_json()
                if ev["type"] == "cursor.move":
                    saw_cursor_off = True
                elif ev["type"] == "computer.commands":
                    for c in ev["data"]["cmds"]:
                        ws.send_json({"type": "computer.command.results", "data": {"results": [{"cmd_id": c["cmd_id"], "ok": True}]}})
                elif ev["type"] == "task.updated" and ev["data"]["state"] == "done":
                    break
            assert saw_cursor_off is False

    # Windows client Virtual Agent Cursor smooth multi-frame glide + automatic TTL cleanup
    wc = MiniSkydiveWindowsClient("ws://127.0.0.1:8790/v1/session", tk_module=_HeadlessTkStub, virtual_cursor=True)
    start_pos = wc._cursor_pos
    wc.ui_queue.put(("cursor", (320, 200, "click")))
    wc._ui_tick()
    assert len(wc._cursor_item_ids) == 5
    mid_pos = wc._cursor_pos
    # First tick interpolates smoothly between initial position and (320, 200) rather than teleporting
    assert mid_pos != start_pos and mid_pos != (320.0, 200.0)
    for _ in range(15):
        wc._ui_tick()
    assert wc._cursor_pos == (320.0, 200.0)
    wc._cursor_expiry = time.monotonic() - 0.1
    wc._ui_tick()
    assert wc._cursor_item_ids == []
    wc._quit_app()


# === test_linux_capture_config.py ===
"""Issue #20 Req 1 follow-up: Linux client follows backend `/v1/config` capture settings."""
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from linux.miniskydive_linux import MiniSkydiveLinuxClient


class _FakeResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *_exc: Any) -> bool:
        return False


class _FakeOpener:
    def __init__(self, payload: dict[str, Any] | None = None, exc: Exception | None = None) -> None:
        self._payload = payload or {}
        self._exc = exc
        self.urls: list[str] = []

    def open(self, url: Any, timeout: float = 0.0) -> Any:
        self.urls.append(str(getattr(url, "full_url", url)))
        if self._exc is not None:
            raise self._exc
        return _FakeResponse(self._payload)


def _bare_client() -> MiniSkydiveLinuxClient:
    client = MiniSkydiveLinuxClient.__new__(MiniSkydiveLinuxClient)
    client.ws_url = "ws://127.0.0.1:8790/v1/session"
    client.max_edge = 1280
    client.jpeg_quality = 58
    return client


def test_linux_sync_capture_config_from_backend(monkeypatch: Any) -> None:
    opener = _FakeOpener({"capture": {"max_edge": 1920, "jpeg_quality": 82}})
    monkeypatch.setattr("linux.miniskydive_linux._NO_PROXY_OPENER", opener)
    client = _bare_client()

    client._sync_runtime_config_from_backend()

    assert client.max_edge == 1920
    assert client.jpeg_quality == 82
    assert opener.urls == ["http://127.0.0.1:8790/v1/config"]


def test_linux_sync_capture_config_clamps_and_tolerates_offline(monkeypatch: Any) -> None:
    client = _bare_client()

    monkeypatch.setattr(
        "linux.miniskydive_linux._NO_PROXY_OPENER",
        _FakeOpener({"capture": {"max_edge": 99999, "jpeg_quality": 10}}),
    )
    client._sync_runtime_config_from_backend()
    assert client.max_edge == 3840
    assert client.jpeg_quality == 30

    monkeypatch.setattr("linux.miniskydive_linux._NO_PROXY_OPENER", _FakeOpener(exc=OSError("offline")))
    client._sync_runtime_config_from_backend()
    assert client.max_edge == 3840
    assert client.jpeg_quality == 30


def test_linux_sync_capture_config_ignores_missing_section(monkeypatch: Any) -> None:
    monkeypatch.setattr("linux.miniskydive_linux._NO_PROXY_OPENER", _FakeOpener({"llm": {}}))
    client = _bare_client()

    client._sync_runtime_config_from_backend()

    assert client.max_edge == 1280
    assert client.jpeg_quality == 58


def test_linux_sync_runtime_config_applies_virtual_cursor(monkeypatch: Any) -> None:
    client = _bare_client()
    client.virtual_cursor_enabled = True
    monkeypatch.setattr("linux.miniskydive_linux._NO_PROXY_OPENER", _FakeOpener({"virtual_cursor": False}))

    client._sync_runtime_config_from_backend()

    assert client.virtual_cursor_enabled is False
