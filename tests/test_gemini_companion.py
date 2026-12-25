"""Drive the companion reader with mock WebSocket events. No network, mic or OS input."""
import asyncio
import base64
import io
import json
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.skydive_session import MEDIA_HEADER, SkydiveAppSession
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AgentConfig, AppConfig, LLMConfig, VADConfig
from skydive_agent.types import ScreenFrame


def jpeg(color):
    buf = io.BytesIO()
    Image.new("RGB", (160, 90), color).save(buf, "JPEG")
    return buf.getvalue()


class Companion:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.requests = asyncio.Queue()
        self.events = []

    async def accept(self):
        pass

    async def receive(self):
        return await self.incoming.get()

    async def send_text(self, payload):
        event = json.loads(payload)
        self.events.append(event)
        if event["type"] == "media.frame.request":
            self.requests.put_nowait(event["data"]["request_id"])

    def send(self, kind, **data):
        self.incoming.put_nowait({"type": "websocket.receive", "text": json.dumps({"type": kind, "data": data})})

    def frame(self, seq, color, request_id=None):
        self.incoming.put_nowait({"type": "websocket.receive", "bytes": MEDIA_HEADER.pack(1, 0.1, seq) + jpeg(color)})
        if request_id:
            self.send("media.frame.result", seq=seq, request_id=request_id, ok=True)


async def exercise(tmp_path, check, *, live=False):
    cfg = AppConfig(vad=VADConfig(backend="energy"), agent=AgentConfig(dry_run=True, device_target="linux"),
                    llm=LLMConfig(dialect="gemini_live", model="gemini-live-1"))
    cfg.context.runs_dir = str(tmp_path)
    ws = Companion()
    base = SkyDiveRuntime(cfg, llm=object(), asr=MockASR())
    session = SkydiveAppSession(ws, base)
    bridge = session._ensure_realtime_bridge()
    bridge.provider = "gemini_live"
    bridge.ensure_connected = AsyncMock(return_value=True)
    bridge._ws_send = AsyncMock(return_value=True)
    session._wire_executor.execute = AsyncMock(side_effect=AssertionError("unexpected input"))
    bridge._execute_action = session._wire_executor.execute

    ws.send("session.create", live=live, mode="drive", capabilities=["fresh_frame"])
    ws.frame(1, "black")
    reader = asyncio.create_task(session.run())
    try:
        async with asyncio.timeout(3):
            await session._frame_ready.wait()
            await check(session, ws, bridge)
    finally:
        ws.incoming.put_nowait({"type": "websocket.disconnect"})
        await asyncio.wait_for(reader, timeout=2)
        await base.aclose()
    assert not session._gemini_jobs and not session._fresh_frame_futures
    bridge._execute_action.assert_not_awaited()


def test_paused_submission_pulls_fresh_frame(tmp_path):
    async def check(session, ws, bridge):
        ws.send("input.text.append", text="choose")
        ws.frame(2, "white", await ws.requests.get())
        while not bridge._ws_send.await_count:
            await asyncio.sleep(0)
        parts = bridge._ws_send.await_args.args[0]["clientContent"]["turns"][0]["parts"]
        assert base64.b64decode(parts[0]["inlineData"]["data"]) == jpeg("white")

    asyncio.run(exercise(tmp_path, check))


@pytest.mark.parametrize("stop", ["computer.input.nack", "live.stop", "client.state", "disconnect"])
def test_pending_text_cancelled_on_stop_or_disconnect(tmp_path, stop):
    async def check(session, ws, bridge):
        ws.send("input.text.append", text="old")
        first = await ws.requests.get()
        ws.send("input.text.append", text="replacement")
        second = await ws.requests.get()
        assert first != second and first not in session._fresh_frame_futures
        if stop != "disconnect":
            ws.send(stop, drive_consent=False)
            ws.frame(2, "white", second)
            while session.latest_app_seq != 2:
                await asyncio.sleep(0)
            assert not session._gemini_jobs
        bridge._ws_send.assert_not_awaited()

    asyncio.run(exercise(tmp_path, check))


def test_old_frame_rejected_on_refresh_failure_and_dry_run_needs_no_pull(tmp_path):
    async def check(session, ws, bridge):
        assert await session._gemini_refresh_frame() is session.latest_app_frame
        session._last_app_frame_at -= 10
        ws.send("input.text.append", text="choose")
        ws.send("media.frame.result", request_id=await ws.requests.get(), ok=False)
        while session._gemini_jobs:
            await asyncio.sleep(0)
        assert ws.events[-1]["type"] == "error"
        bridge._ws_send.assert_not_awaited()
        session.client_capabilities.clear()
        assert await session._gemini_refresh_frame() is None
        session.runtime.cfg.agent.dry_run = True
        assert await session._gemini_refresh_frame() is session.latest_app_frame
        assert ws.requests.empty()

    asyncio.run(exercise(tmp_path, check, live=True))


def test_slow_preconnect_does_not_block_reader_or_start_multiple_jobs(tmp_path):
    async def check(session, ws, bridge):
        entered = asyncio.Event()

        async def blocked(*args):
            entered.set()
            await asyncio.Event().wait()

        bridge.push_frame = AsyncMock(side_effect=blocked)
        ws.send("media.frame.meta", seq=1)
        await entered.wait()
        ws.send("media.frame.meta", seq=1)
        ws.send("computer.input.nack", scope="user")
        ws.frame(2, "red")
        while session.latest_app_seq != 2:
            await asyncio.sleep(0)
        bridge.push_frame.assert_awaited_once()
        assert not session._gemini_jobs

    asyncio.run(exercise(tmp_path, check, live=True))


def test_linux_capture_frame_and_result_are_published_as_one_pair(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from linux.miniskydive_linux import _FramePublisher

    async def run():
        sent = []

        async def send(msg):
            sent.append(msg)
            await asyncio.sleep(0)

        ws = AsyncMock()
        ws.send.side_effect = send
        publisher = _FramePublisher(ws, time.monotonic())
        frame = ScreenFrame(jpeg("white"), 160, 90)
        fresh = ScreenFrame(jpeg("black"), 160, 90)
        await asyncio.gather(publisher.publish(frame, "media.frame.meta"),
                             publisher.publish(fresh, "media.frame.result", request_id="fresh", ok=True))
        for i, image in enumerate((frame, fresh)):
            binary, meta = sent[2 * i:2 * i + 2]
            assert MEDIA_HEADER.unpack_from(binary)[2] == json.loads(meta)["data"]["seq"] == i + 1
            assert binary[MEDIA_HEADER.size:] == image.jpeg_bytes
        assert publisher.latest.seq == 2

    asyncio.run(run())
