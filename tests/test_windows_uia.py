import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from windows.control_probe import describe, probe


def test_private_values_never_displayed():
    assert describe({"password": True, "name": "secret", "type": "Edit"}, "private") == "private"
    assert describe({"type": "Button", "name": "OK\nNow", "value": "secret"}, "private") == "Button · OK Now"


def test_timeout_and_no_value_access(monkeypatch):
    monkeypatch.setattr("windows.control_probe._native_password", lambda _: False)

    def slow(args, **kwargs):
        assert kwargs["timeout"] <= 5 and "-NoProfile" in args
        assert "ValuePattern" not in args[-1]
        raise subprocess.TimeoutExpired(args, 4)
    assert probe(slow, point=(-100, 125)) is None


def test_generic_and_text_controls_never_display_names():
    for kind in ("Edit", "Pane", "Text", "Document", "Custom"):
        assert describe({"type": kind, "name": "private text"}, "protected") == kind


def test_native_password_style_short_circuits_provider(monkeypatch):
    from windows import control_probe
    monkeypatch.setattr(control_probe, "_native_password", lambda point: True)
    assert probe(lambda *a, **kw: 1 / 0, point=(20, 50)) == {"password": True}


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


def test_probe_replaces_the_hint_with_live_text(desktop):
    app = desktop
    app._open_rich_settings_dialog(active_tab="permissions")
    app.root.update()
    labels = [w for w in walk(app._settings_win) if w.winfo_class() == "Label"]
    button = next(w for w in labels if w["text"] == app._t("probe_button"))
    button.event_generate("<ButtonRelease-1>", x=4, y=4)
    result = next(w for w in labels if w["text"] == app._t("probe_move"))
    assert not result["image"]  # A cached label bitmap would cover all later text.
