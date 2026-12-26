"""Session metadata only. No desktop capture, input or live network required."""
import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock

from skydive_agent.api.skydive_session import SkydiveAppSession
from skydive_agent.types import ScreenFrame

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from windows import miniskydive_win as client


def test_monitor_inventory_and_paired_frame_events(monkeypatch):
    monitors = [
        dict(left=-1600, top=-300, width=1600, height=900, is_primary=False),
        dict(left=0, top=0, width=1920, height=1080, is_primary=True),
    ]
    monkeypatch.setattr(client, "_physical_monitors", lambda: monitors)
    displays = client._session_displays(1920, 1080)
    assert [m["id"] for m in displays] == [0, 1]
    assert displays[0]["origin"] == [-1600, -300]
    assert displays[1]["primary"]
    assert client._display_meta(displays, (0, 0, 1920, 1080))["display"] == 1
    assert client._display_meta(displays, (-1600, -300, 3520, 1380))["display"] == -1

    async def publish():
        ws = AsyncMock()
        frames = client._FramePublisher(ws, 0, displays=displays, fallback_bounds=(0, 0, 1920, 1080))
        left = ScreenFrame(b"jpeg", 800, 450, display_bounds=(-1600, -300, 1600, 900))
        await frames.publish(left, "media.frame.meta")
        await frames.publish(ScreenFrame(b"jpeg", 960, 540), "media.frame.result", request_id="r", ok=True)
        first, second = [json.loads(call.args[0])["data"] for call in ws.send.await_args_list[1::2]]
        assert first == {"seq": 1, "display": 0, "display_bounds": [-1600, -300, 1600, 900]}
        assert second == {"seq": 2, "display": 1, "display_bounds": [0, 0, 1920, 1080],
                          "request_id": "r", "ok": True}

    asyncio.run(publish())


def test_fallback_without_monitor_inventory(monkeypatch):
    monkeypatch.setattr(client, "_physical_monitors", lambda: [])
    displays = client._session_displays(1280, 720)
    assert len(displays) == 1 and displays[0]["primary"]
    assert client._display_meta(displays, (0, 0, 1280, 720))["display"] == 0


def test_late_metadata_cannot_change_the_current_display():
    async def run():
        session = SkydiveAppSession.__new__(SkydiveAppSession)
        session._resolved_target = lambda: "windows"
        session._realtime_active = lambda: False
        session._maybe_trigger_screen_watch = AsyncMock()
        session.display_id = 1
        session.latest_app_seq = 2
        session._app_frames_by_seq = {i: ScreenFrame(b"", 10, 10, seq=i) for i in (1, 2)}
        await session.handle_json(json.dumps({"type": "media.frame.meta", "data": {"seq": 1, "display": 0}}))
        assert session.display_id == 1
        future = asyncio.get_running_loop().create_future()
        session._fresh_frame_futures = {"r": future}
        await session.handle_json(json.dumps({"type": "media.frame.result",
                                             "data": {"request_id": "r", "ok": True, "seq": 2, "display": 0}}))
        assert future.result().seq == 2 and session.display_id == 0

    asyncio.run(run())
