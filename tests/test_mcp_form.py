import asyncio

import pytest

from skydive_agent import mcp_server
from skydive_agent.actions import windows_executor as win
from skydive_agent.types import ScreenFrame


def fill_args(count=2):
    return {
        "target": "windows",
        "frame_seq": 1,
        "fields": [{"x": 50, "y": y, "text": text} for y, text in
                   zip((10, 30, 50, 70), ("Ada", "广州", "42", "🐈"))][:count],
    }


def call(server, tool, args):
    response = asyncio.run(server.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": tool, "arguments": args},
    }))
    return response["result"]


def test_form_dry_run_validates_the_entire_request_without_capture(monkeypatch):
    server = mcp_server.SkydiveMCPServer(dry_run=True)
    monkeypatch.setattr(server, "_capture", lambda **_: pytest.fail("unexpected capture"))
    assert any(t["name"] == "computer_fill_form" for t in mcp_server.TOOLS)
    result = call(server, "computer_fill_form", fill_args())
    assert not result["isError"]
    assert "dry run" in result["content"][0]["text"].lower()
    for invalid in ("", "x\npress enter", "x\t", "x" * 33, 12, None):
        args = fill_args()
        args["fields"][1]["text"] = invalid
        assert call(server, "computer_fill_form", args)["isError"]
    for patch in ({"frame_seq": True}, {"target": "phone"}, {"fields": []},
                  {"commands": "press enter"}, {"fields": fill_args()["fields"] * 3}):
        assert call(server, "computer_fill_form", fill_args() | patch)["isError"]


@pytest.fixture
def desktop(monkeypatch):
    from skydive_agent.actions import windows_form as form

    class Desktop:
        focus = (100, 1)
        pixels = b"stable"
        values = {20: "", 60: "", 101: "", 141: ""}
        events = []
        held = False
        offset = 0
        after_input = staticmethod(lambda: None)

        def capture(self, **kw):
            return ScreenFrame(self.pixels, 100, 100, seq=kw["seq"],
                               display_bounds=(-200, 0, 200, 200), display_id="a")

        def move(self, x, y):
            assert x == -99
            self.point = y

        def send(self, events):
            if events[0].type == win.INPUT_MOUSE:
                self.focus = (100, self.point)
                self.events.append("click")
            else:
                value = b"".join(int(e.u.ki.wScan).to_bytes(2, "little") for e in events[::2])
                self.values[self.focus[1]] = value.decode("utf-16-le")
                self.events.append("type")
            self.after_input()

    d = Desktop()
    monkeypatch.setattr(mcp_server, "capture_platform_screen", d.capture)
    monkeypatch.setattr(form, "_focus", lambda: d.focus)
    monkeypatch.setattr(form, "_edit", lambda x, y, root: (y, (x + d.offset, y, x + 100, y + 18)))
    monkeypatch.setattr(form, "_text", d.values.__getitem__)
    monkeypatch.setattr(form, "_keys_held", lambda: d.held)
    monkeypatch.setattr(form, "_cursor", lambda: (-99, d.point))
    monkeypatch.setattr(form.GlobalEscMonitor, "start", lambda self: True)
    monkeypatch.setattr(win, "enable_windows_dpi_awareness", lambda: None)
    monkeypatch.setattr(win, "list_windows_displays", lambda: [
        dict(id="a", left=-200, top=0, width=200, height=200)])
    monkeypatch.setattr(win, "get_windows_virtual_bounds", lambda: (-200, 0, 200, 200))
    monkeypatch.setattr(win, "check_windows_uipi_target", lambda *args: (True, ""))
    monkeypatch.setattr(win.WindowsExecutor, "_move_abs", lambda self, x, y: d.move(x, y))
    monkeypatch.setattr(win.WindowsExecutor, "_send_inputs", lambda self, events: d.send(events))
    monkeypatch.setenv("SKYDIVE_TARGET", "windows")
    monkeypatch.delenv("SKYDIVE_MCP_DRY_RUN", raising=False)
    d.server = mcp_server.SkydiveMCPServer()
    assert not call(d.server, "computer_screenshot", {})["isError"]
    return d


def test_one_form_call_returns_verified_fields_and_one_final_screenshot(desktop):
    result = call(desktop.server, "computer_fill_form", fill_args(4))
    assert not result["isError"], result
    assert "4" in result["content"][0]["text"]
    assert result["content"][1]["type"] == "image"
    assert list(desktop.values.values()) == ["Ada", "广州", "42", "🐈"]
    assert desktop.events == ["click", "type"] * 4


@pytest.mark.parametrize("cause", ["seq", "bounds", "pixels", "focus", "duplicate", "filled", "uipi", "cursor"])
def test_preflight_rejects_unsafe_or_stale_targets(desktop, monkeypatch, cause):
    args = fill_args()
    if cause == "seq":
        args["frame_seq"] = 2
    if cause == "bounds":
        args["fields"][1]["x"] = 100
    if cause == "pixels":
        desktop.pixels = b"dialog"
    if cause == "focus":
        desktop.focus = (500, 2)
    if cause == "duplicate":
        args["fields"][1]["y"] = 10
    if cause == "filled":
        desktop.values[60] = "existing"
    if cause == "uipi":
        monkeypatch.setattr(win, "check_windows_uipi_target", lambda *args: (False, "denied"))
    if cause == "cursor":
        monkeypatch.setattr(mcp_server.windows_form, "_cursor", lambda: (-60, 20))
    assert call(desktop.server, "computer_fill_form", args)["isError"]
    assert not desktop.events


@pytest.mark.parametrize("reason", ["focus", "escape", "moved", "wrong_text", "dialog"])
def test_change_stops_before_next_input(desktop, reason):
    def change():
        if reason == "focus":
            desktop.focus = (100, 999)
        if reason == "escape":
            desktop.held = True
        if reason == "moved":
            desktop.offset += 10
        if reason == "wrong_text" and "type" in desktop.events:
            desktop.values[20] = "partial"
        if reason == "dialog":
            desktop.focus = (500, 20)

    desktop.after_input = change
    result = call(desktop.server, "computer_fill_form", fill_args())
    assert result["isError"]
    assert desktop.events == (["click", "type"] if reason == "wrong_text" else ["click"])
    assert desktop.values[60] == ""
