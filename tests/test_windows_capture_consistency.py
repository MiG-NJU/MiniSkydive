"""Screen captures and input coordinates must refer to the same Windows monitor."""
import asyncio
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from skydive_agent.actions import windows_executor as win
from skydive_agent.api import skydive_session as session
from skydive_agent.types import ScreenFrame


def test_capture_uses_primary_bounds_when_secondary_is_first(monkeypatch):
    primary = (0, 0, 8, 6)
    calls = []

    class FakeMSS:
        monitors = [
            {"left": -8, "top": 0, "width": 16, "height": 6},
            {"left": -8, "top": 0, "width": 8, "height": 6},
            {"left": 0, "top": 0, "width": 8, "height": 6},
        ]

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def grab(self, monitor):
            calls.append(monitor)
            return SimpleNamespace(size=(8, 6), bgra=bytes([0, 0, 255, 0]) * 48)

    monkeypatch.setenv("MINISKYDIVE_ALLOW_MSS_SIM", "1")
    monkeypatch.setattr(win, "enable_windows_dpi_awareness", lambda: None)
    monkeypatch.setattr(win, "get_windows_primary_bounds", lambda: primary)
    monkeypatch.setitem(sys.modules, "mss", SimpleNamespace(mss=FakeMSS))
    frame = win.capture_windows_screen(max_edge=0)
    assert calls == [{"left": 0, "top": 0, "width": 8, "height": 6}]
    assert win.map_windows_coords(7, 5, frame=frame, primary_bounds=primary) == (7, 5)


def test_loopback_windows_pulls_current_frame_instead_of_old_app_frame(monkeypatch):
    app = object.__new__(session.SkydiveAppSession)
    agent = SimpleNamespace(watch_max_edge=1280, jpeg_quality=65, dry_run=False)
    app.runtime = SimpleNamespace(cfg=SimpleNamespace(agent=agent))
    app.ws = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"))
    app.latest_app_frame = ScreenFrame(
        jpeg_bytes=b"old", width=8, height=6, seq=1, ts=time.time()-31,
    )
    monkeypatch.setattr(session.sys, "platform", "win32")
    monkeypatch.setattr(app, "_resolved_target", lambda: "windows")
    calls = []

    def capture(**kwargs):
        calls.append(kwargs)
        return ScreenFrame(jpeg_bytes=b"new", width=8, height=6, seq=kwargs["seq"])

    app._capture_local_target = capture
    app.emit = AsyncMock()
    assert app._provide_latest_frame(2).jpeg_bytes == b"new"
    frame = asyncio.run(app._capture_fresh_frame(3))
    assert frame.jpeg_bytes == b"new" and frame.ts > app.latest_app_frame.ts
    assert [c["seq"] for c in calls] == [2, 3]


def test_monitor_topologies():
    main = dict(left=0, top=0, width=2560, height=1440)
    other = dict(left=2560, top=-240, width=1920, height=1080)
    for displays in [[main], [other, main], [dict(main, is_primary=True), other],
                     [other, dict(main, is_primary=True), dict(other, left=-1920)]]:
        assert win.primary_capture_region([{}, *displays], (0, 0, 2560, 1440)) == main
