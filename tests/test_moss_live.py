"""Unit tests for the MOSS-Live 1.1 realtime provider (fake WebSocket, no networking)."""
from __future__ import annotations

import asyncio
import base64
import json
import time
from typing import Any

import numpy as np

from skydive_agent.api.skydive_session import resample_pcm16
from skydive_agent.config import LLMConfig
from skydive_agent.llm.client import UnifiedDualModeLLM
from skydive_agent.llm.realtime_bridge import (
    RealtimeSessionBridge,
    build_realtime_endpoint,
    resolve_realtime_provider,
)
from skydive_agent.types import ActionCommand, ActionResult


# ---------------------------------------------------------------------------
# 1. Provider detection + endpoint/header construction
# ---------------------------------------------------------------------------
def test_moss_live_provider_detection_and_endpoint():
    # Dialect names
    for dialect in ("moss_live", "moss-live", "MOSS"):
        assert resolve_realtime_provider(LLMConfig(dialect=dialect, model="moss-live-1.1")) == "moss_live"

    # Auto-detection by model or mosi.cn URL (also when the URL contains `/realtime`)
    assert resolve_realtime_provider(LLMConfig(dialect="deepseek", model="moss-live-1.1")) == "moss_live"
    assert (
        resolve_realtime_provider(
            LLMConfig(dialect="deepseek", base_url="wss://api.mosi.cn/v1/realtime?model=moss-live-1.1", model="")
        )
        == "moss_live"
    )
    assert (
        resolve_realtime_provider(
            LLMConfig(dialect="deepseek", base_url="https://api.mosi.cn/v1", model="some-model")
        )
        == "moss_live"
    )

    # Existing providers must be unchanged
    assert resolve_realtime_provider(LLMConfig(dialect="deepseek", model="deepseek-v4")) is None
    assert resolve_realtime_provider(LLMConfig(dialect="openai_realtime", model="gpt-4o-realtime-preview")) == "openai_realtime"
    assert resolve_realtime_provider(LLMConfig(dialect="deepseek", model="gpt-4o-realtime-preview")) == "openai_realtime"
    assert resolve_realtime_provider(LLMConfig(dialect="deepseek", base_url="wss://api.openai.com/v1/realtime")) == "openai_realtime"
    assert resolve_realtime_provider(LLMConfig(dialect="gemini_live", model="gemini-2.0-flash-exp")) == "gemini_live"
    assert resolve_realtime_provider(LLMConfig(dialect="deepseek", model="gemini-4-live")) == "gemini_live"

    # Default endpoint: leftover local base_url / leftover model -> MOSS defaults
    url, headers = build_realtime_endpoint(
        LLMConfig(dialect="moss_live", base_url="http://127.0.0.1:8000/v1", model="your-vision-model", api_key_value="mk-test123"),
        "moss_live",
    )
    assert url == "wss://api.mosi.cn/v1/realtime?model=moss-live-1.1"
    assert headers == {"Authorization": "Bearer mk-test123"}
    assert "OpenAI-Beta" not in headers

    # Empty base_url + empty model
    url, headers = build_realtime_endpoint(
        LLMConfig(dialect="moss_live", base_url="", model="", api_key_value="mk-test123"),
        "moss_live",
    )
    assert url == "wss://api.mosi.cn/v1/realtime?model=moss-live-1.1"
    assert headers == {"Authorization": "Bearer mk-test123"}

    # http(s) base_url -> ws(s) with /v1/realtime appended
    url, _ = build_realtime_endpoint(
        LLMConfig(dialect="moss_live", base_url="https://api.mosi.cn/v1", model="moss-live-1.1", api_key_value="mk-x"),
        "moss_live",
    )
    assert url == "wss://api.mosi.cn/v1/realtime?model=moss-live-1.1"
    url, _ = build_realtime_endpoint(
        LLMConfig(dialect="moss_live", base_url="https://api.mosi.cn", model="moss-live-1.1", api_key_value="mk-x"),
        "moss_live",
    )
    assert url == "wss://api.mosi.cn/v1/realtime?model=moss-live-1.1"

    # ws(s) base_url retained verbatim (and extra query params preserved, model not duplicated)
    url, headers = build_realtime_endpoint(
        LLMConfig(
            dialect="moss_live",
            base_url="ws://127.0.0.1:9999/v1/realtime?user=customer_001",
            model="moss-live-1.1",
            api_key_value="mk-local",
        ),
        "moss_live",
    )
    assert url == "ws://127.0.0.1:9999/v1/realtime?user=customer_001&model=moss-live-1.1"
    assert headers == {"Authorization": "Bearer mk-local"}

    # wss:// host without path gets the default path
    url, _ = build_realtime_endpoint(
        LLMConfig(dialect="moss_live", base_url="wss://api.mosi.cn", model="moss-live-1.1", api_key_value="mk-x"),
        "moss_live",
    )
    assert url == "wss://api.mosi.cn/v1/realtime?model=moss-live-1.1"

    # No API key -> no Authorization header (and never OpenAI-Beta)
    url, headers = build_realtime_endpoint(
        LLMConfig(dialect="moss_live", base_url="", model="moss-live-1.1", api_key_value=""),
        "moss_live",
    )
    assert url == "wss://api.mosi.cn/v1/realtime?model=moss-live-1.1"
    assert headers == {}


def test_moss_live_http_client_payload_omits_vllm_template_kwargs():
    client = UnifiedDualModeLLM(LLMConfig(dialect="moss_live", base_url="https://api.mosi.cn/v1", model="moss-live-1.1"))
    fast = client.build_fast_action_payload([{"role": "user", "content": "hi"}])
    low = client.build_low_reflect_payload([{"role": "user", "content": "hi"}])
    assert "chat_template_kwargs" not in fast
    assert "chat_template_kwargs" not in low
    asyncio.run(client.aclose())


# ---------------------------------------------------------------------------
# 2. Fake WebSocket bridge: handshake, PCM uplink, transcripts, 48k audio out
# ---------------------------------------------------------------------------
class _FakeWS:
    """In-memory websocket stand-in: records outbound frames and yields scripted inbound ones."""

    def __init__(self, on_text: Any = None) -> None:
        self.sent: list[tuple[str, Any]] = []
        self.inbox: asyncio.Queue[Any] = asyncio.Queue()
        self.closed = False
        self._on_text = on_text
        self.text_sent: list[dict[str, Any]] = []

    async def send(self, raw: str) -> None:
        self.sent.append(("text", raw))
        msg = json.loads(raw)
        self.text_sent.append(msg)
        if self._on_text is not None:
            await self._on_text(self, msg)

    async def send_bytes(self, data: bytes) -> None:
        self.sent.append(("bytes", bytes(data)))

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.inbox.put_nowait(None)

    def push_incoming(self, item: Any) -> None:
        self.inbox.put_nowait(item)

    def __aiter__(self) -> _FakeWS:
        return self

    async def __anext__(self) -> Any:
        item = await self.inbox.get()
        if item is None:
            raise StopAsyncIteration
        return item


class _FakeConnectCM:
    def __init__(self, ws: _FakeWS) -> None:
        self.ws = ws

    async def __aenter__(self) -> _FakeWS:
        return self.ws

    async def __aexit__(self, *exc: Any) -> bool:
        return False


async def _wait_until(pred: Any, timeout: float = 3.0) -> None:
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        if pred():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("Timed out waiting for condition")


def test_moss_live_bridge_fake_websocket_handshake_audio_and_events(monkeypatch):
    import websockets

    emitted: list[tuple[str, dict[str, Any]]] = []
    commands: list[ActionCommand] = []
    labels: list[tuple[str, str | None]] = []
    tasks_opened: list[str] = []
    tasks_closed: list[tuple[str, str]] = []
    connect_calls: list[dict[str, Any]] = []

    downlink_audio = np.arange(960, dtype=np.int16).tobytes()  # 20 ms @ 48 kHz mono PCM S16LE
    uplink_24k = np.zeros(2400, dtype=np.int16).tobytes()  # 100 ms @ 24 kHz (4800 bytes)
    run_ids = {"run_id": "run_1", "turn_id": "turn_1"}

    async def _emit(kind: str, **data: Any) -> None:
        emitted.append((kind, data))

    async def _set_label(label: str, detail: str | None = None) -> None:
        labels.append((label, detail))

    async def _open_task(title: str) -> None:
        tasks_opened.append(title)

    async def _close_task(outcome: str, reason: str) -> None:
        tasks_closed.append((outcome, reason))

    async def _exec(cmd: ActionCommand, frame: Any) -> ActionResult:
        commands.append(cmd)
        return ActionResult(command=cmd, ok=True, elapsed_ms=1.0)

    async def _no_frame(_seq: int) -> Any:
        return None

    async def _on_text(ws: _FakeWS, msg: dict[str, Any]) -> None:
        action = msg.get("action")
        if action == "attach_session":
            # Server replies only after the client has sent attach_session (test pushes it manually).
            return
        if action == "mic_state":
            ws.push_incoming(json.dumps({"action": "input.speech.started", "data": {"turn": "1"}}))
            ws.push_incoming(json.dumps({"action": "input.speech.stopped", "data": {"turn": "1"}}))
            ws.push_incoming(json.dumps({"action": "input.transcript.updated", "data": {"text": "打开设置", "turn": "1"}}))
            ws.push_incoming(json.dumps({"action": "input.transcript.done", "data": {"text": "打开设置", "turn": "1"}}))
            ws.push_incoming(json.dumps({"action": "input.completed", "data": {"turn": "1", "outcome": "response", "run_id": "run_1"}}))
            ws.push_incoming(json.dumps({"action": "response.created", "data": {"run_id": "run_1", "turn_id": "turn_1", "kind": "speech"}}))
            ws.push_incoming(json.dumps({"action": "response.audio.started", "data": {"run_id": "run_1", "turn_id": "turn_1", "kind": "speech"}}))
            ws.push_incoming(json.dumps({"action": "output.transcript.updated", "data": {"text": 'say "已为你打开设置"', **run_ids}}))
            ws.push_incoming(
                json.dumps(
                    {
                        "action": "output.transcript.done",
                        "data": {"text": 'say "已为你打开设置"\ndone "opened"', **run_ids},
                    }
                )
            )
            ws.push_incoming(
                json.dumps(
                    {
                        "action": "response.audio.context",
                        "data": {**run_ids, "chunk_id": "chunk_1"},
                    }
                )
            )
            ws.push_incoming(downlink_audio)
            ws.push_incoming(json.dumps({"action": "response.audio.done", "data": run_ids}))
            ws.push_incoming(json.dumps({"action": "response.ended", "data": {**run_ids, "status": "completed"}}))
            return
        if action == "response.create":
            ws.push_incoming(json.dumps({"action": "response.created", "data": {"run_id": "run_2", "turn_id": "turn_2", "kind": "speech"}}))
            ws.push_incoming(json.dumps({"action": "response.ended", "data": {"run_id": "run_2", "turn_id": "turn_2", "status": "completed"}}))

    async def _scenario() -> None:
        fake_ws = _FakeWS(_on_text)

        def _fake_connect(url: str, *, max_size: Any = None, additional_headers: Any = None, extra_headers: Any = None, proxy: Any = None, **kw: Any) -> _FakeConnectCM:
            connect_calls.append(
                {
                    "url": url,
                    "headers": additional_headers,
                    "proxy": proxy,
                    "kwargs": kw,
                }
            )
            return _FakeConnectCM(fake_ws)

        monkeypatch.setattr(websockets, "connect", _fake_connect)

        cfg = LLMConfig(
            dialect="moss_live",
            base_url="wss://api.mosi.cn/v1/realtime",
            model="moss-live-1.1",
            api_key_value="mk-unit-test",
        )
        bridge = RealtimeSessionBridge(
            cfg_getter=lambda: cfg,
            coord_space_getter=lambda: "normalized",
            max_steps_getter=lambda: 4,
            latest_frame_getter=lambda: None,
            fresh_frame_capturer=_no_frame,
            action_executor=_exec,
            event_emitter=_emit,
            label_setter=_set_label,
            on_task_open=_open_task,
            on_task_close=_close_task,
            pcm24_to_16k=lambda pcm: resample_pcm16(pcm, 24000, 16000),
        )

        # Handshake: attach_session is sent first; bridge is NOT ready until session_attached arrives.
        connect_task = asyncio.create_task(bridge.ensure_connected())
        await _wait_until(lambda: any(m.get("action") == "attach_session" for m in fake_ws.text_sent))
        assert fake_ws.text_sent[0] == {"action": "attach_session", "session_id": None}
        assert not bridge._ready.is_set()
        assert not any(m.get("action") == "mic_state" for m in fake_ws.text_sent)

        # Audio pushed before session_attached must not reach the wire.
        await bridge.push_audio_24k(uplink_24k)
        await asyncio.sleep(0.02)
        assert not [v for k, v in fake_ws.sent if k == "bytes"]

        # Now attach completes; mic_state is sent and downlink events flow.
        fake_ws.push_incoming(json.dumps({"action": "session_attached", "data": {"session_id": "sess_mock_001"}}))
        assert await connect_task is True
        assert bridge._ready.is_set()
        await _wait_until(lambda: any(m.get("action") == "mic_state" for m in fake_ws.text_sent))
        mic_msg = next(m for m in fake_ws.text_sent if m.get("action") == "mic_state")
        assert mic_msg == {"action": "mic_state", "enabled": True}

        # Wait for the whole scripted turn (transcripts, audio, commands, task close).
        await _wait_until(lambda: any(k == "live.audio" for k, _ in emitted))
        await _wait_until(lambda: len(commands) >= 2 and len(tasks_closed) >= 1)

        # 24 kHz mic PCM -> raw 16 kHz PCM binary frames (2400 samples @24k -> 1600 @16k = 3200 bytes)
        await bridge.push_audio_24k(uplink_24k)
        await _wait_until(lambda: any(len(v) == 3200 for k, v in fake_ws.sent if k == "bytes"))

        # Transcript events (partial/final user + partial/final assistant)
        transcripts = [(d["role"], d["text"], d.get("final")) for k, d in emitted if k == "live.transcript"]
        assert ("user", "打开设置", False) in transcripts
        assert ("user", "打开设置", True) in transcripts
        assert ("assistant", 'say "已为你打开设置"', False) in transcripts
        assert ("assistant", 'say "已为你打开设置"\ndone "opened"', True) in transcripts

        # User speech activity events
        activities = [(d.get("who"), d.get("active")) for k, d in emitted if k == "live.activity"]
        assert ("user", True) in activities
        assert ("user", False) in activities

        # 48 kHz binary downlink -> `live.audio` event with base64 PCM + format metadata + context ids
        audio_events = [d for k, d in emitted if k == "live.audio"]
        assert len(audio_events) == 1
        audio = audio_events[0]
        assert base64.b64decode(audio["pcm16_base64"]) == downlink_audio
        assert audio["sample_rate"] == 48000
        assert audio["format"] == "pcm_s16le"
        assert audio["channels"] == 1
        assert (audio["run_id"], audio["turn_id"], audio["chunk_id"]) == ("run_1", "turn_1", "chunk_1")

        # Playback receipts echo run_id/turn_id/chunk_id from response.audio.context
        chunk_acks = [m for m in fake_ws.text_sent if m.get("action") == "playback.chunk.completed"]
        assert chunk_acks == [
            {"action": "playback.chunk.completed", "run_id": "run_1", "turn_id": "turn_1", "chunk_id": "chunk_1"}
        ]
        assert {"action": "playback.completed", "run_id": "run_1", "turn_id": "turn_1"} in fake_ws.text_sent

        # Assistant output fed into the existing action loop (say/done parsed & executed)
        assert [c.verb for c in commands[:2]] == ["say", "done"]
        assert commands[0].args.get("text") == "已为你打开设置"
        assert tasks_opened and tasks_opened[0] == "打开设置"
        assert ("completed", "completed") in tasks_closed

        # Text submit path uses conversation.item.create + response.create (never Gemini clientContent)
        assert await bridge.submit_text("帮我点击确定") is True
        assert not any("clientContent" in m for m in fake_ws.text_sent)
        item_msgs = [m for m in fake_ws.text_sent if m.get("action") == "conversation.item.create"]
        assert item_msgs
        assert item_msgs[0]["item"]["type"] == "message"
        assert item_msgs[0]["item"]["role"] == "user"
        assert "帮我点击确定" in str(item_msgs[0]["item"]["content"])
        resp_msgs = [m for m in fake_ws.text_sent if m.get("action") == "response.create"]
        assert resp_msgs and isinstance(resp_msgs[0].get("response"), dict)
        assert "instructions" in resp_msgs[0]["response"]
        await _wait_until(lambda: len(tasks_opened) >= 2 and len(tasks_closed) >= 2)

        # Endpoint + headers actually used for the WebSocket handshake
        assert connect_calls
        call = connect_calls[0]
        assert call["url"] == "wss://api.mosi.cn/v1/realtime?model=moss-live-1.1"
        assert call["headers"] == {"Authorization": "Bearer mk-unit-test"}
        assert "OpenAI-Beta" not in (call["headers"] or {})

        await bridge.aclose()

    asyncio.run(_scenario())
