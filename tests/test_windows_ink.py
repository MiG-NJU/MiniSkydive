import ctypes
import os
import sys
from ctypes import wintypes
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from windows import manual_ink, ui_theme
from windows.manual_ink import Stroke, desktop_bounds, draw


def test_negative_origin_and_fallback():
    assert desktop_bounds({76: -1280, 77: -80, 78: 3200, 79: 1160}.get) == (-1280, -80, 3200, 1160)


@pytest.mark.parametrize("tool,method", [("pen", "line"), ("marker", "line"), ("arrow", "line"),
                                         ("box", "rectangle"), ("circle", "oval")])
def test_shapes_keep_their_origin(tool, method):
    c = Mock()
    stroke = Stroke(tool, "#1177cc", 4, [8, 9])
    stroke.extend(13, 20)
    stroke.extend(32, 48)
    draw(c, stroke)
    args, opts = getattr(c, "create_" + method).call_args
    assert args[:2] == (8, 9) and args[-2:] == (32, 48)
    assert len(args) == (6 if tool in ("pen", "marker") else 4)
    if tool == "marker":
        assert opts["width"] > 4 and opts["stipple"]
    if tool == "arrow":
        assert opts["arrow"] == "last"


def test_toolbar_icons_have_visible_ink():
    for name in ("pen", "marker", "arrow", "box", "circle"):
        assert ui_theme.render_icon(name, 20, "#ffffff").getbbox(), name


def walk(parent):
    for child in parent.winfo_children():
        yield child
        yield from walk(child)


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    if sys.platform != "win32" or not os.getenv("MINISKYDIVE_UI_TEST"):
        pytest.skip("requires an interactive Windows desktop")
    from windows import miniskydive_win as ui
    monkeypatch.setattr(ui, "_win_settings_path", lambda: tmp_path / "settings.json")
    opener = Mock()
    opener.open.side_effect = OSError("offline")
    monkeypatch.setattr(ui, "_NO_PROXY_OPENER", opener)
    app = ui.MiniSkydiveWindowsClient("ws://test.invalid/v1/session")
    try:
        app.root.update()
        yield app
    finally:
        app.stop_flag.set()
        app.root.destroy()


def test_toolbar_receives_clicks_after_shield_activation(desktop, monkeypatch):
    app = desktop
    user = ctypes.WinDLL("user32")
    user.WindowFromPoint.argtypes = [wintypes.POINT]
    user.WindowFromPoint.restype = wintypes.HWND

    def target(win):
        x = win.winfo_rootx() + win.winfo_width() // 2
        y = win.winfo_rooty() + win.winfo_height() // 2
        return user.GetAncestor(user.WindowFromPoint(wintypes.POINT(x, y)), 2)

    monkeypatch.setattr(manual_ink, "desktop_bounds", lambda _: (0, 0, app.screen_w, 420))
    app._toggle_drawer("ink")
    app.root.update()
    button = next(w for w in walk(app._drawer_win)
                  if w.winfo_class() == "Label" and w["text"] == app._t("ink_start"))
    button.event_generate("<ButtonRelease-1>", x=4, y=4)
    app.root.update()
    board = app._ink_board
    for _ in range(2):
        board.shield.focus_force()
        app.root.update()
        assert target(board.shield) == app._hwnd_of(board.shield)
        assert target(board.toolbar) == app._hwnd_of(board.toolbar)
        for option, _ in board.choices:
            assert target(option) == app._hwnd_of(board.toolbar)
        arrow = board.choices[2][0]
        arrow.event_generate("<ButtonRelease-1>", x=5, y=5)
        assert board.tool.get() == "arrow"
        for event, x in (("<ButtonPress-1>", 35), ("<B1-Motion>", 80), ("<ButtonRelease-1>", 84)):
            board.shield.event_generate(event, x=x, y=220)
        assert board.canvas.coords(board.history[-1])[-2:] == [84, 220]
        actions = {w["text"]: w for w in walk(board.toolbar) if w.winfo_class() == "Label"}
        undo = actions[app._t("ink_undo")]
        assert target(undo) == app._hwnd_of(board.toolbar)
        undo.event_generate("<ButtonRelease-1>", x=3, y=3)
        assert not board.history
        actions[app._t("ink_pass")].event_generate("<ButtonRelease-1>", x=3, y=3)
        app.root.update()
        assert not board.shield.winfo_ismapped()
        board.show()
    board.close()
    assert not board.history
