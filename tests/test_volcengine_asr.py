"""Deterministic unit & integration tests for Volcengine (Doubao Speech) SAUC v3 streaming ASR.

All tests run 100% offline with local Mock WebSocket frames (no real cloud API keys required).
"""
from __future__ import annotations

import asyncio
import gzip
import json
import struct
from typing import Any

import pytest
from starlette.testclient import TestClient

from skydive_agent.api.server import create_app
from skydive_agent.api.skydive_session import MEDIA_HEADER, SkydiveAppSession
from skydive_agent.audio.asr import DynamicASR, make_asr
from skydive_agent.audio.volcengine_asr import (
    COMPRESS_GZIP,
    DEFAULT_VOLCENGINE_ENDPOINT,
    DEFAULT_VOLCENGINE_RESOURCE_ID,
    FLAG_LAST_NO_SEQUENCE,
    FLAG_NEG_SEQUENCE,
    FLAG_POS_SEQUENCE,
    MSG_AUDIO_ONLY_REQUEST,
    MSG_ERROR_RESPONSE,
    MSG_FULL_CLIENT_REQUEST,
    MSG_FULL_SERVER_RESPONSE,
    PROTOCOL_VERSION,
    SERIAL_JSON,
    VolcengineStreamingASR,
    VolcengineTranscriptUpdate,
    build_full_client_request,
    build_volcengine_headers,
    decode_server_frame,
    encode_audio_frame,
)
from skydive_agent.config import ASRConfig, AppConfig
from skydive_agent.context.history_store import HistoryStore


def _make_server_frame(
    payload: dict[str, Any],
    *,
    seq: int = 1,
    is_last: bool = False,
    compress: bool = True,
) -> bytes:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    body = gzip.compress(raw) if compress else raw
    comp = COMPRESS_GZIP if compress else 0
    flags = FLAG_NEG_SEQUENCE if is_last else FLAG_POS_SEQUENCE
    seq_val = -abs(seq) if is_last else abs(seq)
    header = bytes((
        (PROTOCOL_VERSION << 4) | 0x1,
        (MSG_FULL_SERVER_RESPONSE << 4) | flags,
        (SERIAL_JSON << 4) | comp,
        0x00,
    ))
    return header + struct.pack(">iI", seq_val, len(body)) + body


def _make_error_frame(code: int, message: str, *, compress: bool = False) -> bytes:
    raw = json.dumps({"error": message}).encode("utf-8")
    body = gzip.compress(raw) if compress else raw
    comp = COMPRESS_GZIP if compress else 0
    header = bytes((
        (PROTOCOL_VERSION << 4) | 0x1,
        (MSG_ERROR_RESPONSE << 4) | 0x0,
        (SERIAL_JSON << 4) | comp,
        0x00,
    ))
    return header + struct.pack(">II", code, len(body)) + body


class _MockVolcWS:
    """Deterministic in-memory mock WebSocket for SAUC v3 binary frame exchanges."""

    def __init__(
        self,
        *,
        on_send_frames: list[bytes] | None = None,
        final_frames: list[bytes] | None = None,
        ack_frame: bytes | None = None,
        delay_s: float = 0.0,
        disconnect_after_send: int | None = None,
        hang_on_finish: bool = False,
    ) -> None:
        self.sent: list[bytes] = []
        self.closed = False
        self._recv_q: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._on_send_frames = list(on_send_frames or [])
        self._final_frames = list(final_frames or [])
        self._ack_frame = ack_frame
        self._delay_s = delay_s
        self._disconnect_after_send = disconnect_after_send
        self._hang_on_finish = hang_on_finish
        self._audio_send_count = 0

    async def send(self, data: bytes) -> None:
        self.sent.append(data)
        if len(data) < 4:
            return
        msg_type = (data[1] >> 4) & 0x0F
        flags = data[1] & 0x0F
        if msg_type == MSG_FULL_CLIENT_REQUEST:
            if self._ack_frame is not None:
                await self._recv_q.put(self._ack_frame)
            return
        if msg_type == MSG_AUDIO_ONLY_REQUEST:
            self._audio_send_count += 1
            if self._disconnect_after_send is not None and self._audio_send_count >= self._disconnect_after_send:
                await self._recv_q.put(None)
                return
            if flags == FLAG_LAST_NO_SEQUENCE:
                if self._hang_on_finish:
                    return
                for fr in self._final_frames:
                    await self._recv_q.put(fr)
                await self._recv_q.put(None)
            elif self._on_send_frames:
                await self._recv_q.put(self._on_send_frames.pop(0))

    async def recv(self) -> bytes:
        if self._delay_s > 0:
            await asyncio.sleep(self._delay_s)
        item = await self._recv_q.get()
        if item is None:
            raise ConnectionError("mock websocket closed")
        return item

    def __aiter__(self):
        return self

    async def __anext__(self) -> bytes:
        if self._delay_s > 0:
            await asyncio.sleep(self._delay_s)
        item = await self._recv_q.get()
        if item is None:
            raise StopAsyncIteration
        return item

    async def close(self) -> None:
        self.closed = True
        await self._recv_q.put(None)


def test_volcengine_headers_single_key_and_legacy_pair():
    cfg = ASRConfig(mode="volcengine", api_key_value="doubao-key-123", model="FunAudioLLM/SenseVoiceSmall")
    hdrs = build_volcengine_headers(cfg, connect_id="cid-1")
    assert hdrs["X-Api-Key"] == "doubao-key-123"
    assert hdrs["X-Api-Resource-Id"] == DEFAULT_VOLCENGINE_RESOURCE_ID
    assert hdrs["X-Api-Connect-Id"] == "cid-1"
    assert "X-Api-App-Key" not in hdrs

    legacy_cfg = ASRConfig(mode="volcengine", api_key_value="myAppId:myAccessToken", model="volc.bigasr.sauc.duration")
    legacy_hdrs = build_volcengine_headers(legacy_cfg, connect_id="cid-2")
    assert legacy_hdrs["X-Api-App-Key"] == "myAppId"
    assert legacy_hdrs["X-Api-Access-Key"] == "myAccessToken"
    assert legacy_hdrs["X-Api-Resource-Id"] == "volc.bigasr.sauc.duration"
    assert "X-Api-Key" not in legacy_hdrs

    with pytest.raises(ValueError, match="API key"):
        build_volcengine_headers(ASRConfig(mode="volcengine", api_key_cleared=True))


def test_sauc_v3_frame_encode_and_decode_definite_and_confidence():
    cfg = ASRConfig(mode="volcengine", language="zh-CN")
    req_frame = build_full_client_request(cfg, rate=16000, end_window_size=800, enable_nonstream=True)
    assert req_frame[0] == 0x11
    assert (req_frame[1] >> 4) == MSG_FULL_CLIENT_REQUEST
    (size,) = struct.unpack_from(">I", req_frame, 4)
    req_json = json.loads(gzip.decompress(req_frame[8 : 8 + size]).decode("utf-8"))
    assert req_json["audio"]["rate"] == 16000
    assert req_json["audio"]["language"] == "zh-CN"
    assert req_json["request"]["show_utterances"] is True
    assert req_json["request"]["enable_nonstream"] is True

    audio_mid = encode_audio_frame(b"\x01\x02" * 160, is_last=False)
    assert (audio_mid[1] >> 4) == MSG_AUDIO_ONLY_REQUEST
    assert (audio_mid[1] & 0x0F) == 0x0
    audio_last = encode_audio_frame(b"", is_last=True)
    assert (audio_last[1] & 0x0F) == FLAG_LAST_NO_SEQUENCE

    partial_bin = _make_server_frame(
        {"result": {"text": "帮我打开", "utterances": [{"text": "帮我打开", "definite": False, "confidence": 0.0}]}},
        seq=1,
        is_last=False,
    )
    partial_dec = decode_server_frame(partial_bin)
    assert partial_dec.text == "帮我打开"
    assert partial_dec.definite is False
    assert partial_dec.is_last is False
    assert partial_dec.confidence is None  # 0.0 treated as omitted, not low confidence

    final_bin = _make_server_frame(
        {"result": {"text": "帮我打开浏览器。", "utterances": [{"text": "帮我打开浏览器。", "definite": True, "confidence": 94}]}},
        seq=2,
        is_last=True,
    )
    final_dec = decode_server_frame(final_bin)
    assert final_dec.text == "帮我打开浏览器。"
    assert final_dec.definite is True
    assert final_dec.is_last is True
    assert final_dec.confidence == pytest.approx(0.94)

    err_bin = _make_error_frame(45000001, "invalid api key")
    err_dec = decode_server_frame(err_bin)
    assert err_dec.msg_type == MSG_ERROR_RESPONSE
    assert err_dec.error_code == 45000001
    assert "invalid api key" in err_dec.error_message


def test_volcengine_stream_definite_false_true_and_confidence_filter():
    updates: list[VolcengineTranscriptUpdate] = []
    seen_conn: dict[str, Any] = {}

    low_conf_noise = _make_server_frame(
        {"result": {"text": "杂音误识别", "utterances": [{"text": "杂音误识别", "definite": False, "confidence": 0.12}]}},
        seq=1,
    )
    good_partial = _make_server_frame(
        {"result": {"text": "打开浏览器", "utterances": [{"text": "打开浏览器", "definite": False, "confidence": 0.0}]}},
        seq=2,
    )
    final_definite = _make_server_frame(
        {"result": {"text": "打开浏览器搜索天气。", "utterances": [{"text": "打开浏览器搜索天气。", "definite": True, "confidence": 0.96}]}},
        seq=3,
        is_last=True,
    )
    mock_ws = _MockVolcWS(on_send_frames=[low_conf_noise, good_partial], final_frames=[final_definite])

    async def fake_connect(url: str, headers: dict[str, str]):
        seen_conn["url"] = url
        seen_conn["headers"] = headers
        return mock_ws

    async def run():
        cfg = ASRConfig(mode="volcengine", api_key_value="test-key-volc")
        asr = VolcengineStreamingASR(cfg, connect=fake_connect)

        async def on_upd(u: VolcengineTranscriptUpdate):
            updates.append(u)

        sess = asr.open_stream(rate=16000, on_update=on_upd)
        sess.start(b"\x00\x01" * 1600)  # 100ms chunk #1
        await asyncio.sleep(0.02)
        sess.feed(b"\x00\x01" * 1600)  # 100ms chunk #2
        await asyncio.sleep(0.02)
        final_upd = await sess.finish(timeout_s=1.0)
        return final_upd

    final_upd = asyncio.run(run())
    assert seen_conn["url"] == DEFAULT_VOLCENGINE_ENDPOINT
    assert seen_conn["headers"]["X-Api-Key"] == "test-key-volc"
    assert [u.text for u in updates] == ["打开浏览器", "打开浏览器搜索天气。"]
    assert updates[0].definite is False
    assert updates[1].definite is True
    assert final_upd is not None and final_upd.text == "打开浏览器搜索天气。"
    assert mock_ws.closed is True


def test_volcengine_stream_disconnect_error_and_timeout_fallback():
    # 1. Server sends ErrorResponse mid-stream
    err_ws = _MockVolcWS(on_send_frames=[_make_error_frame(45000002, "quota exceeded")])
    errors: list[Exception] = []

    async def run_err():
        cfg = ASRConfig(mode="volcengine", api_key_value="k")
        asr = VolcengineStreamingASR(cfg, connect=lambda _u, _h: asyncio.sleep(0, result=err_ws))

        async def on_err(e: Exception):
            errors.append(e)

        sess = asr.open_stream(rate=16000, on_error=on_err)
        sess.start(b"\x00\x01" * 1600)
        res = await sess.finish(timeout_s=1.0)
        return res, sess.error

    res_err, exc_err = asyncio.run(run_err())
    assert res_err is None
    assert exc_err is not None and "quota exceeded" in str(exc_err)
    assert len(errors) == 1

    # 2. Abrupt disconnect after first partial preserves last partial safely
    disc_ws = _MockVolcWS(
        on_send_frames=[
            _make_server_frame({"result": {"text": "帮我截个图", "utterances": [{"text": "帮我截个图", "definite": False}]}})
        ],
        disconnect_after_send=2,
    )

    async def run_disc():
        cfg = ASRConfig(mode="volcengine", api_key_value="k")
        asr = VolcengineStreamingASR(cfg, connect=lambda _u, _h: asyncio.sleep(0, result=disc_ws))
        sess = asr.open_stream(rate=16000)
        sess.start(b"\x00\x01" * 1600)
        await asyncio.sleep(0.02)
        sess.feed(b"\x00\x01" * 1600)
        await asyncio.sleep(0.02)
        return await sess.finish(timeout_s=1.0)

    res_disc = asyncio.run(run_disc())
    assert res_disc is not None and res_disc.text == "帮我截个图"

    # 3. Finish timeout falls back cleanly to latest partial and closes WS
    hang_ws = _MockVolcWS(
        on_send_frames=[
            _make_server_frame({"result": {"text": "超时兜底文本", "utterances": [{"text": "超时兜底文本", "definite": False}]}})
        ],
        hang_on_finish=True,
    )

    async def run_timeout():
        cfg = ASRConfig(mode="volcengine", api_key_value="k")
        asr = VolcengineStreamingASR(cfg, connect=lambda _u, _h: asyncio.sleep(0, result=hang_ws))
        sess = asr.open_stream(rate=16000)
        sess.start(b"\x00\x01" * 1600)
        await asyncio.sleep(0.02)
        return await sess.finish(timeout_s=0.08)

    res_to = asyncio.run(run_timeout())
    assert res_to is not None and res_to.text == "超时兜底文本"
    assert hang_ws.closed is True


def test_dynamic_asr_isolation_and_verify_endpoint(tmp_path):
    # Default local & http remain non-streaming (zero behavior change)
    local_dyn = make_asr(ASRConfig(mode="local"))
    assert isinstance(local_dyn, DynamicASR)
    assert local_dyn.supports_live_stream() is False

    http_dyn = make_asr(ASRConfig(mode="http"))
    assert isinstance(http_dyn, DynamicASR)
    assert http_dyn.supports_live_stream() is False

    # Volcengine mode enables live streaming
    volc_cfg = ASRConfig(mode="volcengine", api_key_value="good-key")
    ack_ws = _MockVolcWS(ack_frame=_make_server_frame({"code": 20000000, "result": {"text": ""}}, seq=1))
    volc_asr = VolcengineStreamingASR(volc_cfg, connect=lambda _u, _h: asyncio.sleep(0, result=ack_ws))
    dyn = DynamicASR(volc_cfg, volcengine_asr=volc_asr)
    assert dyn.supports_live_stream() is True

    # Test /v1/asr/verify HTTP route
    app_cfg = AppConfig()
    app_cfg.context.runs_dir = str(tmp_path)
    app_cfg.asr = volc_cfg
    from skydive_agent.agent.runtime import SkyDiveRuntime

    rt = SkyDiveRuntime(app_cfg, asr=dyn, history=HistoryStore(tmp_path, session_id="verify-test"))
    app = create_app(app_cfg, runtime=rt)
    with TestClient(app) as client:
        r_ok = client.post("/v1/asr/verify", json={"mode": "volcengine", "api_key": "good-key"})
        assert r_ok.status_code == 200
        body_ok = r_ok.json()
        assert body_ok["ok"] is True
        assert body_ok["provider"] == "volcengine"
        assert isinstance(body_ok["latency_ms"], (int, float))

        # Missing key when cleared
        rt.cfg.asr.api_key_value = ""
        rt.cfg.asr.api_key_cleared = True
        r_missing = client.post("/v1/asr/verify", json={"mode": "volcengine"})
        assert r_missing.status_code == 200
        assert r_missing.json()["ok"] is False
        assert "API key" in r_missing.json()["error"]


def test_skydive_session_maps_volcengine_definite_to_speculative_and_formal(tmp_path):
    """End-to-end session test: VAD barge-in -> definite=False partial speculative -> definite=True final task."""
    from skydive_agent.agent.runtime import SkyDiveRuntime
    from skydive_agent.audio.vad import EnergyVAD

    class _DummyWS:
        def __init__(self) -> None:
            self.sent: list[dict[str, Any]] = []

        async def send_text(self, text: str) -> None:
            self.sent.append(json.loads(text))

    partial_frame = _make_server_frame(
        {"result": {"text": "帮我打开记事本", "utterances": [{"text": "帮我打开记事本", "definite": False}]}},
        seq=1,
    )
    final_frame = _make_server_frame(
        {"result": {"text": "帮我打开记事本写一段话。", "utterances": [{"text": "帮我打开记事本写一段话。", "definite": True}]}},
        seq=2,
        is_last=True,
    )
    mock_ws = _MockVolcWS(on_send_frames=[partial_frame], final_frames=[final_frame])

    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path)
    cfg.vad.backend = "energy"
    cfg.vad.speech_dbfs = -40.0
    cfg.vad.start_ms = 60
    cfg.vad.hangover_ms = 120
    cfg.asr = ASRConfig(mode="volcengine", api_key_value="valid-key")
    cfg.agent.dry_run = True
    cfg.agent.early_action_on_partial = True

    volc_asr = VolcengineStreamingASR(cfg.asr, connect=lambda _u, _h: asyncio.sleep(0, result=mock_ws))
    dyn_asr = DynamicASR(cfg.asr, volcengine_asr=volc_asr)
    base_rt = SkyDiveRuntime(cfg, asr=dyn_asr, history=HistoryStore(tmp_path, session_id="sess-volc"))

    partial_calls: list[str] = []
    final_calls: list[tuple[str, str]] = []

    async def run():
        dummy_ws = _DummyWS()
        session = SkydiveAppSession(dummy_ws, base_rt)  # type: ignore[arg-type]
        session.runtime.vad = EnergyVAD(cfg.vad)
        session.live_on = True

        async def fake_submit_partial(text: str, **kwargs: Any) -> dict[str, Any]:
            partial_calls.append(text)
            return {"status": "early_started", "partial": text}

        async def fake_start_task(text: str, *, source: str) -> None:
            final_calls.append((text, source))

        session.runtime.submit_partial_speech = fake_submit_partial  # type: ignore[method-assign]
        session._start_task = fake_start_task  # type: ignore[method-assign]

        # Simulate active task before user speaks -> verify local VAD barge-in soft-pauses immediately
        session.runtime._state = "running"
        session.runtime.set_soft_pause(False)

        # Build loud 24kHz PCM16 frames (50ms each = 1200 samples = 2400 bytes)
        loud_24k = struct.pack("<1200h", *([10000] * 1200))
        quiet_24k = b"\x00\x00" * 1200

        def _pkt(pcm: bytes, seq: int) -> bytes:
            return MEDIA_HEADER.pack(2, float(seq) * 0.05, seq) + pcm

        # Feed 200ms loud speech -> triggers speech_start + speech_chunk streaming
        for i in range(4):
            await session.handle_binary(_pkt(loud_24k, i + 1))
            await asyncio.sleep(0.015)

        assert not session.runtime._resume_event.is_set()  # Local VAD ~90ms barge-in fired!
        # Switch runtime to idle so partial goes through submit_partial_speech if still arriving
        session.runtime._state = "idle"
        await session.handle_binary(_pkt(loud_24k, 5))
        await asyncio.sleep(0.03)

        # Feed 200ms silence -> triggers speech_end -> finishes Volcengine WS -> final task
        for i in range(4):
            await session.handle_binary(_pkt(quiet_24k, 10 + i))
            await asyncio.sleep(0.015)

        if session._asr_tasks:
            await asyncio.gather(*list(session._asr_tasks))
        if session._early_dispatch_tasks:
            await asyncio.gather(*list(session._early_dispatch_tasks))
        return dummy_ws.sent

    events = asyncio.run(run())
    transcripts = [e["data"] for e in events if e.get("type") == "live.transcript"]
    assert any(t.get("final") is False and t.get("text") == "帮我打开记事本" for t in transcripts)
    assert any(t.get("final") is True and t.get("text") == "帮我打开记事本写一段话。" for t in transcripts)
    assert final_calls == [("帮我打开记事本写一段话。", "voice")]
    assert mock_ws.closed is True
