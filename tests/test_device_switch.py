import asyncio
import threading
from unittest.mock import AsyncMock, Mock

from starlette.testclient import TestClient

from skydive_agent.actions.parser import parse_action_line
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api import server
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig
from skydive_agent.types import ScreenFrame


def test_switch_cancels_previous_device_work_but_not_a_settings_refresh(tmp_path, monkeypatch):
    started = threading.Event()
    cancelled = threading.Event()

    class WaitingModel:
        last_ttft_ms = 0

        async def stream_fast_action(self, messages):
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
            yield "click 10 20\n"

    monkeypatch.setattr(server, "list_android_devices", lambda *_: [])
    monkeypatch.setattr(server, "check_platform_permissions", lambda **_: {})
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.device_target = "android"
    cfg.agent.adb_serial = "A"
    cfg.agent.proactive_screen_watch = False
    cfg.context.runs_dir = str(tmp_path)
    base = SkyDiveRuntime(cfg, llm=WaitingModel(), asr=MockASR())
    app = server.create_app(runtime=base)
    with TestClient(app) as client, client.websocket_connect("/v1/session") as ws:
        ws.send_json({"type": "session.create", "data": {"mode": "dry-run"}})
        ws.send_json({"type": "input.text.append", "data": {"text": "describe device A"}})
        assert started.wait(5)
        sess, = app.state.sessions._app_sessions.values()
        frame = sess.runtime.latest_frame
        assert frame is not None
        sess._ptt_audio.extend(b"pending")
        assert client.post("/v1/device", json={"device_target": "phone", "adb_serial": "A"}).status_code == 200
        assert not cancelled.is_set() and sess.runtime.latest_frame is frame
        assert sess._ptt_audio

        assert client.post("/v1/device", json={"adb_serial": "B"}).json()["adb_serial"] == "B"
        assert cancelled.is_set()
        assert sess.runtime.is_idle and not sess._ptt_audio
        assert sess.runtime.latest_frame is None and sess.mode == "dry-run"
        assert sess.runtime.cfg.agent.adb_serial == "B"
        assert client.post("/v1/device", json={"adb_serial": "A"}).status_code == 200
        assert sess.runtime.latest_frame is None

        # A desktop frame must not survive a round trip through another target.
        client.post("/v1/device", json={"device_target": "windows"})
        sess.latest_app_frame = ScreenFrame(b"desktop", 10, 10, seq=5)
        sess._app_frames_by_seq[5] = sess.latest_app_frame
        sess._frame_ready.set()
        client.post("/v1/device", json={"device_target": "android"})
        client.post("/v1/device", json={"device_target": "windows"})
        assert sess.latest_app_frame is None and not sess._app_frames_by_seq
        assert not sess._frame_ready.is_set()


def test_new_target_needs_its_own_frame_before_input(tmp_path):
    async def check():
        cfg = AppConfig(vad=VADConfig(backend="energy"))
        cfg.agent.device_target = "android"
        cfg.context.runs_dir = str(tmp_path)
        base = SkyDiveRuntime(cfg, llm=object(), asr=MockASR())
        session = server.SkydiveAppSession(None, base)
        session._apply_mode("drive")
        session.emit = AsyncMock()
        session.clear_device_frames()
        click = parse_action_line("click 10 20")
        local = AsyncMock()
        session._wire_executor._local_executor = lambda: local
        session._capture_local_target = Mock(side_effect=OSError("offline"))
        placeholder = session._provide_latest_frame(1)
        result = await session._wire_executor.execute(click, placeholder)
        assert not result.ok and result.error == "waiting_for_device_frame"
        local.execute.assert_not_awaited()

        frame = ScreenFrame(b"new device", 100, 100, seq=2)
        session._capture_local_target = Mock(return_value=frame)
        await session._wire_executor.execute(click, session._provide_latest_frame(2))
        local.execute.assert_awaited_once_with(click, frame)

    asyncio.run(check())
