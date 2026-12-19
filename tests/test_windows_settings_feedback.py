import importlib.util
import json
from pathlib import Path

import pytest


@pytest.fixture
def settings_dialog(monkeypatch):
    path = Path(__file__).resolve().parents[1] / "windows" / "miniskydive_win.py"
    spec = importlib.util.spec_from_file_location("miniskydive_win_settings", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    entries, buttons, labels, variables, windows = [], [], [], [], []

    class Window(module._HeadlessTkStub._Widget):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.closed = False
            windows.append(self)

        def destroy(self):
            self.closed = True

    class Entry(module._HeadlessTkStub._Widget):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            entries.append(self)

        def insert(self, _index, value):
            self._text = value

    class Button(module._HeadlessTkStub._Widget):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            buttons.append(kwargs)

    class Label(module._HeadlessTkStub._Widget):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.options = kwargs
            labels.append(self)

        def configure(self, **kwargs):
            self.options.update(kwargs)

    class StringVar(module._HeadlessTkStub.StringVar):
        def __init__(self, value=""):
            super().__init__(value)
            variables.append(self)

    class Tk(module._HeadlessTkStub):
        pass

    Tk.Toplevel, Tk.Entry, Tk.Button, Tk.Label, Tk.StringVar = Window, Entry, Button, Label, StringVar
    client = module.MiniSkydiveWindowsClient.__new__(module.MiniSkydiveWindowsClient)
    client.tk, client.root, client.ws_url = Tk, None, "ws://127.0.0.1:8790/v1/session"
    monkeypatch.setattr(module, "_load_saved_win_settings", lambda: {
        "url": "https://saved.example/v1", "model": "saved", "asr_mode": "http",
        "device_target": "android", "token": "synthetic-existing-token",
    })
    return module, client, entries, buttons, labels, variables, windows


def test_offline_settings_keep_saved_values_and_never_populate_token(settings_dialog, monkeypatch):
    module, client, entries, _, _, variables, _ = settings_dialog

    def disconnected(*_args, **_kwargs):
        raise ConnectionRefusedError("synthetic backend offline")

    monkeypatch.setattr(module._NO_PROXY_OPENER, "open", disconnected)
    client._open_settings_dialog()
    assert [e.get() for e in entries] == ["https://saved.example/v1", "saved", "", ""]
    assert [v.get() for v in variables] == ["http", "android"]


def test_available_config_wins_even_when_device_endpoint_is_down(settings_dialog, monkeypatch):
    from io import BytesIO
    module, client, entries, _, _, variables, _ = settings_dialog

    def partial_backend(url, **_kwargs):
        if url.endswith("/config"):
            return BytesIO(json.dumps({"llm": {"base_url": "https://live.example/v1", "model": "live"}}).encode())
        raise ConnectionRefusedError("synthetic device endpoint offline")

    monkeypatch.setattr(module._NO_PROXY_OPENER, "open", partial_backend)
    client._open_settings_dialog()
    assert [e.get() for e in entries[:2]] == ["https://live.example/v1", "live"]
    assert variables[-1].get() == "android"

@pytest.mark.parametrize("outcome", ["local_failure", "offline", "device_rejected", "ok"])
def test_save_keeps_edits_until_applied(settings_dialog, monkeypatch, outcome):
    from io import BytesIO
    from urllib.error import HTTPError, URLError
    module, client, entries, buttons, labels, _, windows = settings_dialog
    posts, persisted = [], []

    def save(data):
        persisted.append(data)
        return outcome != "local_failure"

    def open_request(request, **_kwargs):
        if isinstance(request, str):
            return BytesIO(b"{}")
        posts.append(request.full_url)
        if outcome == "offline":
            raise URLError(ConnectionRefusedError("synthetic offline backend"))
        if outcome == "device_rejected" and request.full_url.endswith("/device"):
            raise HTTPError(request.full_url, 400, "synthetic rejection", {}, None)
        return BytesIO(b"{}")

    monkeypatch.setattr(module, "_save_win_settings", save)
    monkeypatch.setattr(module._NO_PROXY_OPENER, "open", open_request)
    client._open_settings_dialog()
    entries[1].insert(0, "edited")
    next(b for b in buttons if b["text"] == "Save & Apply")["command"]()
    assert persisted[0]["model"] == "edited"
    assert "token" not in persisted[0]
    assert entries[1].get() == "edited"
    if outcome == "local_failure":
        assert "Not saved" in labels[-1].options["text"]
        assert not posts
    elif outcome == "offline":
        assert "Saved locally, not applied" in labels[-1].options["text"]
        assert len(posts) == 1
    elif outcome == "device_rejected":
        assert "control target" in labels[-1].options["text"]
        assert len(posts) == 2
    else:
        assert len(posts) == 2
    assert windows[-1].closed == (outcome == "ok")
