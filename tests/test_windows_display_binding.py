"""Windows capture / input boundary checks. No real pixels, focus or input are used."""
from __future__ import annotations

import asyncio
import ctypes
import io
import json
import os
import queue
import sys
import threading
import time
from ctypes import wintypes as W
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from skydive_agent.actions import windows_display as display
from skydive_agent.actions import windows_executor as win
from skydive_agent.actions.parser import parse_action_line
from skydive_agent.types import ScreenFrame

# The Windows companion lives outside the installed Python package.
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from windows import miniskydive_win as ui

PRIMARY = (0, 0, 2560, 1440)
LEFT = (-2560, 0, 2560, 1600)
ABOVE = (0, -1920, 1080, 1920)
VIRTUAL = (-2560, -1920, 5120, 3520)
FRAME = ScreenFrame(b"synthetic", 1280, 800, capture_bounds=LEFT, capture_hwnd=11)


class Desktop:
    """Three monitors, the app on the left and the command bar on primary."""

    def __init__(self):
        self.displays = {10: PRIMARY, 11: LEFT, 12: ABOVE}
        self.foreground = self.hit = 11
        self.cursor = (0, 0)
        self.dpi = -1
        self.events = []
        self.moves = []
        self.clip = False
        self.truncate_click = False
        self.fail_key = 0

    def SetThreadDpiAwarenessContext(self, ctx):
        self.dpi, old = ctx, self.dpi
        return old

    def GetSystemMetrics(self, i):
        return {0: 2560, 1: 1440, **dict(enumerate(VIRTUAL, 76))}[i]

    def GetForegroundWindow(self):
        return self.foreground

    def SetForegroundWindow(self, hwnd):
        self.foreground = hwnd

    def GetWindowThreadProcessId(self, hwnd, out):
        out._obj.value = os.getpid() if hwnd in (99, 95) else os.getpid() + 1

    def GetClassNameW(self, hwnd, name, _n):
        name.value = {97: "Shell_TrayWnd", 94: "Progman", 93: "TkTopLevel"}.get(hwnd, "Normal")

    def GetWindowTextW(self, hwnd, name, _n):
        name.value = "MiniSkydive Settings" if hwnd == 93 else ""

    def GetWindowLongW(self, hwnd, _i):
        return {96: 0x80, 95: 0x20}.get(hwnd, 0)

    def IsIconic(self, hwnd):
        return hwnd == 98

    def IsWindowVisible(self, hwnd):
        return hwnd != 92

    def GetWindowRect(self, hwnd, out):
        out._obj.right = out._obj.bottom = 200
        return 1

    def EnumWindows(self, visit, _):
        for hwnd in (99, 98, 97, 96, 95, 93, 92, 11, 10):
            if not visit(hwnd, 0):
                break

    def MonitorFromWindow(self, hwnd, _):
        return hwnd

    def MonitorFromPoint(self, point, _):
        return 11 if point.x < 0 else 10

    def GetMonitorInfoW(self, monitor, info):
        assert self.dpi == -4
        x, y, w, h = self.displays[monitor]
        info._obj.rcMonitor = W.RECT(x, y, x + w, y + h)
        return 1

    def GetCursorPos(self, point):
        point._obj.x, point._obj.y = self.cursor
        return 1

    def WindowFromPoint(self, _point):
        return self.hit

    def SendInput(self, count, items, _size):
        assert self.dpi == -4
        if self.truncate_click and count == 2:
            count = 1
        for item in items[:count]:
            if item.type == win.INPUT_MOUSE:
                flags = item.u.mi.dwFlags
                if flags & win.MOUSEEVENTF_MOVE:
                    assert flags & win.MOUSEEVENTF_ABSOLUTE and flags & win.MOUSEEVENTF_VIRTUALDESK
                    x, y, w, h = VIRTUAL
                    if not self.clip:
                        self.cursor = x + (item.u.mi.dx * w >> 16), y + (item.u.mi.dy * h >> 16)
                    self.moves.append(self.cursor)
                self.events.append(("mouse", flags))
            else:
                key = item.u.ki
                if key.wVk == self.fail_key and self.fail_key:
                    return 0
                self.events.append((key.wVk, key.dwFlags))
        return count


@pytest.fixture
def desktop(monkeypatch):
    user = Desktop()
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=user), raising=False)
    monkeypatch.setattr(win, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(win, "_DPI_INITIALIZED", True)
    monkeypatch.setattr(win, "check_windows_uipi_target", lambda *_: (True, ""))
    return user


def test_one_grab_uses_real_window_and_signed_rectangle(desktop, monkeypatch):
    grabbed = []

    class MSS:
        monitors = [{"width": 5120}, {"left": -2560}, {"left": 0}]

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def grab(self, region):
            assert desktop.dpi == -4
            grabbed.append(tuple(region[k] for k in ("left", "top", "width", "height")))
            w, h = region["width"], region["height"]
            return SimpleNamespace(size=(w, h), bgra=bytes(w * h * 4))

    monkeypatch.setitem(sys.modules, "mss", SimpleNamespace(MSS=MSS))
    for hwnd, expected, size in [
        (10, PRIMARY, (1280, 720)), (99, LEFT, (1280, 800)), (12, ABOVE, (720, 1280)),
    ]:
        desktop.foreground = hwnd
        frame = win.capture_windows_screen(max_edge=1280)
        assert (frame.width, frame.height) == size
        assert frame.capture_bounds == expected
        assert frame.capture_hwnd == (11 if hwnd == 99 else hwnd)
        assert desktop.dpi == -1
    assert grabbed == [PRIMARY, LEFT, ABOVE]
    desktop.foreground, desktop.cursor = 94, (-150, 50)
    with display.physical_pixels():
        assert display.capture_target(PRIMARY) == (LEFT, None)


def test_gdi_fallback_keeps_negative_origin(desktop, monkeypatch):
    monkeypatch.setitem(sys.modules, "mss", None)
    desktop.displays[11] = (-16, -8, 16, 8)
    bits = ctypes.create_string_buffer(16 * 8 * 4)
    gdi = Mock()
    gdi.CreateCompatibleDC.return_value = 2

    def create_dib(_dc, _bmi, _kind, ptr, *_):
        ptr._obj.value = ctypes.addressof(bits)
        return 3

    gdi.CreateDIBSection.side_effect = create_dib
    desktop.GetDC, desktop.ReleaseDC = Mock(return_value=1), Mock()
    monkeypatch.setattr(ctypes.windll, "gdi32", gdi, raising=False)
    assert win.capture_windows_screen().capture_bounds == (-16, -8, 16, 8)
    assert gdi.BitBlt.call_args.args[3:8] == (16, 8, 1, -16, -8)
    desktop.ReleaseDC.assert_called_once_with(0, 1)
    gdi.DeleteObject.assert_called_once_with(3)


def test_pixel_round_trip_at_all_monitor_seams():
    vx, vy, vw, vh = VIRTUAL
    for i in range(max(vw, vh)):
        x, y = vx + i % vw, vy + i % vh
        ax, ay = win.normalize_to_win32_absolute(x, y, VIRTUAL)
        assert (vx + ax * vw // 65536, vy + ay * vh // 65536) == (x, y)
    assert win.map_windows_coords(16, 338, frame=FRAME, primary_bounds=PRIMARY) == (-2528, 676)


@pytest.mark.parametrize("line,landing", [
    ("click 16 338", (-2528, 676)),
    ("right_click 1279 0", (-1, 0)),
    ("double_click 0 799", (-2560, 1599)),
    ("scroll 1279 799 0 400", (-1, 1599)),
    ("drag 0 0 1279 799", (-1, 1599)),
    ("stroke 0 0 200 400 1279 0", (-1, 0)),
    ("move 16 338", (-2528, 676)),
])
def test_absolute_input_and_feedback(desktop, line, landing):
    result = asyncio.run(win.WindowsExecutor().execute(parse_action_line(line), FRAME))
    assert result.ok and result.pointer_verified and result.to_dict()["pointer_verified"]
    assert desktop.cursor == landing
    assert all(-2560 <= x < 0 and 0 <= y <= 1599 for x, y in desktop.moves)
    assert desktop.dpi == -1


@pytest.mark.parametrize("reason", ["window", "monitor", "clipped", "bar"])
def test_stale_frame_never_clicks(desktop, reason):
    if reason == "window":
        desktop.foreground = 10
    if reason == "monitor":
        desktop.displays[11] = ABOVE
    if reason == "clipped":
        desktop.clip = True
    if reason == "bar":
        desktop.hit = 99
    result = asyncio.run(win.WindowsExecutor().execute(parse_action_line("click 1 2"), FRAME))
    assert not result.ok and not result.pointer_verified and result.error.startswith("stale_frame:")
    assert ("mouse", win.MOUSEEVENTF_LEFTDOWN) not in desktop.events
    assert desktop.dpi == -1


def test_keyboard_restores_from_bar_only_and_releases_modifiers(desktop):
    executor = win.WindowsExecutor()
    desktop.foreground = 99
    desktop.fail_key = ord("K")
    cmd = parse_action_line("press ctrl+k")
    result = asyncio.run(executor.execute(cmd, FRAME))
    assert not result.ok and desktop.foreground == 11
    assert desktop.events == [(0x11, 0), (0x11, win.KEYEVENTF_KEYUP)]
    desktop.foreground = 10
    desktop.events.clear()
    result = asyncio.run(executor.execute(cmd, FRAME))
    assert not result.ok and result.error.startswith("stale_frame:")
    assert desktop.foreground == 10 and not desktop.events


def test_release_after_partial_click_and_stale_mouse_up(desktop):
    executor = win.WindowsExecutor()
    desktop.truncate_click = True
    result = asyncio.run(executor.execute(parse_action_line("click 1 1"), FRAME))
    assert not result.ok and "1/2" in result.error
    assert desktop.events[-1] == ("mouse", win.MOUSEEVENTF_LEFTUP)
    desktop.truncate_click = False
    assert asyncio.run(executor.execute(parse_action_line("mouse_down 0 0"), FRAME)).ok
    desktop.foreground = 10
    result = asyncio.run(executor.execute(parse_action_line("mouse_up 1 1"), FRAME))
    assert not result.ok and desktop.events[-1] == ("mouse", win.MOUSEEVENTF_LEFTUP)
    assert not executor._left_held


class Socket:
    def __init__(self):
        self.sent = []

    async def send(self, value):
        self.sent.append(value if isinstance(value, bytes) else json.loads(value))


def _client():
    client = ui.MiniSkydiveWindowsClient.__new__(ui.MiniSkydiveWindowsClient)
    client.executor = win.WindowsExecutor()
    client.ui_queue = queue.Queue()
    client.screen_w, client.screen_h = PRIMARY[2:]
    client._overlay_bounds = PRIMARY
    return client


def test_wire_command_binds_model_resize_to_older_capture_and_local_overlay(desktop):
    async def run():
        client = _client()
        frames = ui._FramePublisher(Socket(), time.monotonic())
        await frames.publish(FRAME, "media.frame.meta")
        await frames.publish(
            replace(FRAME, capture_bounds=PRIMARY, capture_hwnd=10, height=720), "media.frame.meta",
        )
        item = {
            "cmd_id": "cmd1", "line": "drag 0 0 639 399", "target": {"x": 0, "y": 0},
            "frame_seq": 1, "frame_width": 640, "frame_height": 400,
        }
        result = await client._execute_wire_command(item, frames)
        assert result["ok"] and result["pointer_verified"] and result["frame_seq"] == 1
        assert desktop.cursor == (-1, 1599)
        assert list(client.ui_queue.queue) == [
            ("overlay_bounds", LEFT), ("cursor", (2559, 1599, "drag")), ("ripple", (2559, 1599)),
        ]
        assert not frames.reference(item).jpeg_bytes and not frames.latest.jpeg_bytes
        assert frames.reference({"seq": 1}).width == 1280
        assert frames.reference({}).seq == 2

    asyncio.run(run())


def test_stale_unknown_or_simulated_wire_commands_cannot_click(desktop):
    async def run():
        client = _client()
        frames = ui._FramePublisher(Socket(), time.monotonic())
        for _ in range(257):
            await frames.publish(FRAME, "media.frame.meta")
        for extra in [
            {"frame_seq": 1}, {"frame_seq": True}, {"frame_seq": 9999},
            {"frame_seq": 257, "frame_width": 0}, {"line": "not_an_action"},
        ]:
            result = await client._execute_wire_command({"line": "click 10 10", **extra}, frames)
            assert not result["ok"] and not result["pointer_verified"]
        assert client.ui_queue.empty()
        result = await client._execute_wire_command({"line": "click 1 2", "mode": "dry-run"}, frames)
        assert result["ok"] and not result["pointer_verified"]
        assert "ripple" not in [name for name, _payload in client.ui_queue.queue]
        assert not desktop.events

    asyncio.run(run())


def test_moving_overlay_preserves_bar_and_uses_signed_offset():
    client = _client()
    client._cursor_item_ids, client._ink_items = [], []
    client.overlay_win, client.root = Mock(), Mock()
    client.canvas = Mock()
    client._refresh_overlay_platform_mask = Mock()
    client._render_virtual_cursor_step = Mock()
    client.virtual_cursor_enabled = True
    client._set_overlay_bounds(LEFT)
    client.overlay_win.geometry.assert_called_once_with("2560x1600+-2560+0")
    client._move_virtual_cursor(2559, 1599)
    assert client._cursor_target == (2559, 1599)
    client._set_overlay_bounds(ABOVE)
    client.overlay_win.geometry.assert_called_with("1080x1920+0+-1920")
    client.root.geometry.assert_not_called()
    assert (client.screen_w, client.screen_h) == PRIMARY[2:]


def test_native_dpi_correction_touches_only_our_overlay(desktop):
    desktop.SetWindowPos = Mock()
    display.align_overlay(11, ABOVE)
    desktop.SetWindowPos.assert_not_called()
    display.align_overlay(95, ABOVE)
    desktop.SetWindowPos.assert_called_once_with(95, None, *ABOVE, 0x0014)
    assert desktop.dpi == -1


def test_unstable_capture_is_discarded_before_publishing(desktop, monkeypatch):
    grabs = []

    def grab(*bounds):
        grabs.append(bounds)
        desktop.foreground = 10
        return Image.new("RGB", bounds[2:])

    monkeypatch.setattr(win, "_grab_display", grab)
    socket = Socket()
    publisher = ui._FramePublisher(socket, time.monotonic())

    async def run():
        frame = await publisher.capture(1280, 60)
        await publisher.publish(frame, "media.frame.result", ok=True, request_id="a")

    asyncio.run(run())
    assert grabs == [LEFT, PRIMARY]
    assert len(socket.sent) == 2
    assert publisher.latest.capture_bounds == PRIMARY and publisher.latest.source_seq == 1
    assert desktop.dpi == -1


def test_exclusion_is_temporary_on_capture_failure_and_falls_back_to_mask(desktop, monkeypatch):
    desktop.foreground = 10
    desktop.displays[10] = (0, 0, 256, 256)
    affinity = {99: 0, 95: 0x11, 11: 0}
    changes = []

    def enum(thread, visit, _):
        assert thread == 123
        for hwnd in affinity:
            visit(hwnd, 0)

    def get(hwnd, out):
        out._obj.value = affinity[hwnd]
        return True

    def set_affinity(hwnd, value):
        changes.append((hwnd, value))
        affinity[hwnd] = value
        return True

    def fail(*_):
        assert affinity == {99: 0x11, 95: 0x11, 11: 0}
        raise RuntimeError("synthetic failure")

    desktop.EnumThreadWindows = enum
    desktop.GetWindowDisplayAffinity, desktop.SetWindowDisplayAffinity = get, set_affinity
    monkeypatch.setattr(win, "_grab_display", fail)
    with pytest.raises(RuntimeError, match="synthetic"):
        win.capture_windows_screen(ui_thread_id=123)
    assert changes == [(99, 0x11), (99, 0)]
    assert affinity == {99: 0, 95: 0x11, 11: 0}

    desktop.GetWindowDisplayAffinity = lambda hwnd, out: hwnd != 99 and get(hwnd, out)
    monkeypatch.setattr(win, "_grab_display", lambda *_: Image.new("RGB", (256, 256), "white"))
    frame = win.capture_windows_screen(ui_thread_id=123)
    with Image.open(io.BytesIO(frame.jpeg_bytes)) as image:
        assert image.getpixel((30, 30))[0] < 40
        assert image.getpixel((230, 230))[0] > 240


def test_mic_manual_choice_survives_cold_launch_and_reconnect(desktop, monkeypatch, tmp_path):
    import websockets

    settings = tmp_path / "settings.json"
    monkeypatch.setattr(ui, "_win_settings_path", lambda: settings)
    monkeypatch.setattr(ui._HeadlessTkStub.Tk, "after", lambda *_: None)
    monkeypatch.setattr(ui.MiniSkydiveWindowsClient, "_refresh_overlay_platform_mask", lambda *_: None)
    monkeypatch.setattr(ui, "_ensure_loopback_no_proxy", lambda: None)
    monkeypatch.setitem(sys.modules, "sounddevice", None)

    def launch():
        client = ui.MiniSkydiveWindowsClient("ws://unused.invalid", tk_module=ui._HeadlessTkStub)
        client._hydrate_saved_settings_to_backend = client._sync_runtime_config_from_backend = lambda: None
        return client

    ui._save_win_settings({"theme": "light"})
    initial = launch()
    assert initial.live_on and initial.mic_btn.get() == "🎙 Mic ON"
    initial._toggle_mic()
    assert ui._load_saved_win_settings() == {"theme": "light", "live_on": False}
    initial._apply_live_state(True)
    assert ui._load_saved_win_settings()["live_on"] is False
    client = launch()
    assert not client.live_on and client.mic_btn.get() == "🔇 Mic OFF"
    sockets = []

    class Reconnect(Socket):
        async def __aenter__(self):
            sockets.append(self)
            return self

        async def __aexit__(self, *_):
            pass

        async def __aiter__(self):
            yield json.dumps({"type": "computer.label.updated", "data": {"label": "Idle"}})
            if len(sockets) == 2:
                client.stop_flag.set()

    sleep = asyncio.sleep

    async def fast_backoff(seconds):
        await sleep(0 if seconds == 1.5 else seconds)

    monkeypatch.setattr(websockets, "connect", lambda *a, **kw: Reconnect())
    monkeypatch.setattr(ui.asyncio, "sleep", fast_backoff)
    asyncio.run(asyncio.wait_for(client._network_main(), 3))
    assert len(sockets) == 2
    for socket in sockets:
        assert socket.sent[0]["data"]["live"] is False
        assert socket.sent[1]["type"] == "live.stop"
    client._record_task = Mock()
    client.ui_queue.put(("task", {"state": "done", "outcome": "paused"}))
    client._ui_tick()
    assert client._record_task.call_args.kwargs["state"] == "paused"
    client._toggle_mic()
    assert launch().live_on and ui._load_saved_win_settings()["theme"] == "light"


def test_paused_socket_always_recaptures_and_echoes_exact_sequence(monkeypatch):
    import websockets

    client = _client()
    client.stop_flag = threading.Event()
    client.live_on, client.max_edge, client.jpeg_quality = False, 640, 64
    client.ws_url = "ws://unused.invalid/"
    client._hydrate_saved_settings_to_backend = lambda: None
    client._sync_runtime_config_from_backend = lambda: None
    monkeypatch.setattr(ui, "_ensure_loopback_no_proxy", lambda: None)
    monkeypatch.setitem(sys.modules, "sounddevice", None)
    images = []

    def capture(**kwargs):
        assert kwargs == {"max_edge": 640, "jpeg_quality": 64, "seq": 0, "ui_thread_id": None}
        buf = io.BytesIO()
        Image.new("RGB", (64, 40), (len(images) * 40, 0, 0)).save(buf, format="JPEG")
        images.append(buf.getvalue())
        return replace(FRAME, jpeg_bytes=images[-1], width=64, height=40)

    monkeypatch.setattr(ui, "capture_windows_screen", capture)

    class PausedSocket(Socket):
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def __aiter__(self):
            # Wait beyond one passive capture interval. Even an initial idle
            # frame must not be sent when a session connects while paused.
            await asyncio.sleep(0.32)
            assert not images and not any(isinstance(data, bytes) for data in self.sent)
            for req_id in ("a", "b"):
                yield json.dumps({"type": "media.frame.request", "data": {"request_id": req_id}})
            client.stop_flag.set()

    ws = PausedSocket()
    monkeypatch.setattr(websockets, "connect", lambda *a, **kw: ws)
    asyncio.run(asyncio.wait_for(client._network_main(), 3))
    assert "bound_frame" in ws.sent[0]["data"]["capabilities"]
    assert len(images) == 2
    binaries = [msg for msg in ws.sent if isinstance(msg, bytes)]
    assert [ui.MEDIA_HEADER.unpack_from(buf)[2] for buf in binaries] == [1, 2]
    assert [buf[ui.MEDIA_HEADER.size:] for buf in binaries] == images
    results = [d["data"] for d in ws.sent if isinstance(d, dict) and d["type"] == "media.frame.result"]
    assert results == [
        {"request_id": "a", "ok": True, "seq": 1}, {"request_id": "b", "ok": True, "seq": 2},
    ]


def test_previous_foreground_beats_floating_window_on_other_monitor(desktop, monkeypatch):
    # EnumWindows reports 11 (a topmost dialog) before 10 (the actual target).
    monkeypatch.setattr(display, "_last_target", None)
    monkeypatch.setattr(display, "_last_seen", None)
    desktop.foreground = 10
    display.remember_foreground()
    desktop.foreground = 99  # MiniSkydive entry has taken focus
    display.remember_foreground()
    with display.physical_pixels():
        assert display.capture_target(PRIMARY) == (PRIMARY, 10)
        desktop.IsIconic = lambda hwnd: hwnd in (10, 98)
        assert display.capture_target(PRIMARY) == (LEFT, 11)
        desktop.foreground = 12
        display.remember_foreground()
        assert display.capture_target(PRIMARY) == (ABOVE, 12)


@pytest.mark.parametrize("change,ok", [("same", True), ("elsewhere", True), ("button", False), ("app", False)])
def test_inference_delay_checks_target_without_uploading_another_frame(desktop, monkeypatch, change, ok):
    def picture(corner):
        im = Image.new("RGB", (1280, 800), "white")
        if corner:
            im.paste("black", box=corner)
        buf = io.BytesIO()
        im.save(buf, "JPEG")
        return replace(FRAME, jpeg_bytes=buf.getvalue())

    async def run():
        client = _client()
        ws = Socket()
        frames = ui._FramePublisher(ws, time.monotonic(), ui_thread_id=1)
        await frames.publish(picture(None), "media.frame.result", request_id="req", ok=True)
        seq, _, fingerprint = frames.observation
        assert fingerprint.nbytes < 40_000
        frames.observation = (seq, time.monotonic() - 3, fingerprint)
        new = picture({"button": (510, 300, 765, 510), "elsewhere": (0, 0, 450, 740)}.get(change))
        if change == "app":
            new = replace(new, capture_hwnd=10)

        async def grab(*args):
            return new

        monkeypatch.setattr(frames, "capture", grab)
        item = {"cmd_id": "one", "line": "click 640 400", "frame_seq": 1}
        result = await client._execute_wire_command(item, frames)
        assert result["ok"] is ok and len(ws.sent) == 2
        if not ok:
            assert result["error"].startswith("stale_frame:") and not desktop.events

    asyncio.run(run())

@pytest.mark.parametrize("box", [(950, 570, 970, 630), None])
def test_label_capture_preserves_local_detail_only(monkeypatch, box):
    async def run():
        ws = Socket()
        frames = ui._FramePublisher(ws, time.monotonic(), ui_thread_id=1)
        calls = []

        async def grab(edge, quality):
            calls.append((edge, quality))
            buf = io.BytesIO()
            Image.new("RGB", (1920, 1200), "white").save(buf, "JPEG")
            return replace(FRAME, jpeg_bytes=buf.getvalue(), width=1920, height=1200)

        async def recognize(img, label, require_video):
            assert (img.width, img.height) == (1920, 1200)
            assert require_video and label == "日出时分"
            return box

        monkeypatch.setattr(frames, "capture", grab)
        monkeypatch.setattr(ui, "locate_visible_text", recognize)
        await frames.capture_requested(
            {"request_id": "first", "find_label": "日出时分", "require_video": True}, 1280, 60,
        )
        assert calls == [(1920, 80)] and len(ws.sent) == 2
        with Image.open(io.BytesIO(ws.sent[0][ui.MEDIA_HEADER.size:])) as image:
            assert image.size == (1280, 800)
        assert ws.sent[1]["data"] == {
            "request_id": "first", "ok": True, "seq": 1,
            "label_center": [960 / 1919, 600 / 1199] if box else None,
        }
        assert frames.latest.width == 1280 and not frames.latest.jpeg_bytes

    asyncio.run(run())


def test_client_progress_is_scoped_and_never_resends_a_slow_launch():
    from skydive_agent.types import ActionResult

    async def run():
        client, ws = _client(), Socket()
        calls = []

        async def execute(command, image):
            calls.append((command.verb, image))
            if len(calls) == 1:
                await asyncio.sleep(.9)
                return ActionResult(command, ok=False, error="app_launch_pending")
            return ActionResult(command, ok=False, error="Several", app_choices=("Sun 3", "Sun 4"))

        client.executor = SimpleNamespace(execute=execute, release_mouse=lambda: None)
        item = {"cmd_id": "slow", "line": 'open_app "Sun"'}
        first = await client._execute_with_progress(item, None, ws)
        assert first["error"] == "app_launch_pending"
        assert ws.sent == [{"type": "computer.command.progress", "data": {"cmd_id": "slow"}}]
        assert "权限提示" in client.ui_queue.get_nowait()[1]
        second = await client._execute_with_progress(dict(item, cmd_id="next"), None, ws)
        assert second["app_choices"] == ["Sun 3", "Sun 4"]
        assert len(ws.sent) == 1 and calls == [("open_app", None), ("open_app", None)]

    asyncio.run(run())
