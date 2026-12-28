import ctypes
import os
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from windows.global_keys import chord, bind, DEFAULTS


def test_modifiers_and_validation():
    assert chord("Space+Alt+Ctrl") == (3, 32)
    assert chord(" shift + alt + d ") == (5, 68)
    for bad in ("A", "Ctrl+Alt", "Alt+F4", "Ctrl+Ctrl+B", "Ctrl+Esc", "Ctrl+F12", "Alt+X+Y"):
        with pytest.raises(ValueError):
            chord(bad)


def test_conflict_is_reported_and_duplicates_rejected():
    seen = []
    def register(i, flags, key):
        seen.append((i, flags, key))
        return key != 68
    active, conflicts = bind(DEFAULTS, register)
    assert set(active.values()) == {"voice", "bar"}
    assert conflicts == ["draw"]
    assert all(flags & 0x4000 for _, flags, _ in seen)
    with pytest.raises(ValueError):
        bind({"voice": "Ctrl+B", "bar": "B+Ctrl"}, register)


def test_global_actions_do_not_steal_modal_input():
    from windows.global_keys import Hotkeys

    keys = Hotkeys.__new__(Hotkeys)
    keys.app = Mock()
    keys.app.root.grab_current.return_value = object()
    for action in ("bar", "voice", "draw"):
        keys.dispatch(action)
    keys.app._toggle_manual_ink.assert_not_called()
    keys.app._toggle_mic.assert_not_called()
    keys.app.root.withdraw.assert_not_called()
    keys.app.root.grab_current.return_value = None
    keys.dispatch("draw")
    keys.app._toggle_manual_ink.assert_called_once_with()


def test_quit_cancels_first_tick_and_joins_hotkeys(monkeypatch):
    from windows import miniskydive_win as ui

    app = ui.MiniSkydiveWindowsClient.__new__(ui.MiniSkydiveWindowsClient)
    app._rich_ui = False
    app.root = Mock()
    app.root.after.return_value = "first-tick"
    app.root.mainloop.side_effect = app._quit_app
    app.hotkeys = Mock()
    app.stop_flag = ui.threading.Event()
    app.tts_player = Mock()
    app._wake_live_event = Mock()
    app._request_owned_backend_shutdown = Mock()
    monkeypatch.setattr(ui.threading, "Thread", Mock())
    app.run()
    app.root.after_cancel.assert_called_once_with("first-tick")
    assert app._tick_after_id is None and app.stop_flag.is_set()
    app.hotkeys.worker.join.assert_called_once_with(timeout=1)


def walk(parent):
    for child in parent.winfo_children():
        yield child
        yield from walk(child)


@pytest.fixture(scope="module")
def desktop(tmp_path_factory):
    if sys.platform != "win32" or not os.getenv("MINISKYDIVE_UI_TEST"):
        pytest.skip("requires an interactive Windows desktop")
    from windows import miniskydive_win as ui
    tmp_path = tmp_path_factory.mktemp("shortcuts")
    monkeypatch = pytest.MonkeyPatch()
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
        monkeypatch.undo()


@pytest.mark.parametrize("mode", ["dark", "light", "glass"])
def test_hotkey_editor_uses_the_settings_titlebar(desktop, mode):
    from windows.global_keys import Hotkeys
    app = desktop
    app.set_theme(mode)
    app._open_rich_settings_dialog(active_tab="shortcuts")
    app.root.update()
    keys = Hotkeys.__new__(Hotkeys)
    keys.app, keys.mapping, keys.defaults = app, DEFAULTS.copy(), DEFAULTS.copy()
    keys.editor()
    app.root.update()
    dialog = app.root.grab_current()

    def titlebar(win):
        value = ctypes.c_int()
        hr = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            ctypes.c_void_p(app._hwnd_of(win)), 20, ctypes.byref(value), ctypes.sizeof(value))
        if hr:
            pytest.skip("This version of DWM cannot query immersive dark mode")
        return bool(value.value)

    try:
        fields = [w for w in walk(dialog) if w.winfo_class() == "Entry"]
        assert len(fields) == 3 and all(w["bg"] == app.p["field"] for w in fields)
        assert titlebar(dialog) == titlebar(app._settings_win) == (mode != "light")
        assert str(dialog.transient()) == str(app._settings_win)
        assert not any(w.winfo_class() == "Label" and w["text"] == dialog.title() for w in walk(dialog))
    finally:
        dialog.destroy()
        app._close_settings()
