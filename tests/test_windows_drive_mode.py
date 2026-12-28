"""Windows Drive consent tests. Never access real input, audio, network or account settings."""
import asyncio
import json
import queue
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import websockets

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
from windows import miniskydive_win as win


def _client():
    client = win.MiniSkydiveWindowsClient.__new__(win.MiniSkydiveWindowsClient)
    client.ws_url = "ws://test.invalid/v1/session"
    client.stop_flag, client.ui_queue = threading.Event(), queue.Queue()
    client.live_on = False
    client.screen_w = client.screen_h = 100
    client._hydrate_saved_settings_to_backend = Mock()
    client._sync_runtime_config_from_backend = Mock()
    client._save_settings_fn = Mock()
    client._apply_status_badge = Mock()
    client.executor = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(ok=True, error=None)))
    return client


class Socket:
    def __init__(self, client, commands):
        self.client = client
        self.commands = commands
        self.sent = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        self.client.stop_flag.set()

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    async def __aiter__(self):
        yield json.dumps({"type": "computer.commands", "data": {"cmds": self.commands}})


def _run(monkeypatch, client, commands):
    socket = Socket(client, commands)
    monkeypatch.setattr(websockets, "connect", lambda *a, **kw: socket)
    monkeypatch.setattr(win, "_ensure_loopback_no_proxy", lambda: None)
    asyncio.run(client._network_main())
    return {msg["type"]: msg["data"] for msg in socket.sent}


def test_disabled_session_never_calls_executor(monkeypatch):
    client = _client()
    client.drive_mode = False
    events = _run(monkeypatch, client, [
        {"cmd_id": "a", "mode": "dry-run", "line": "click 5 9"},
        {"cmd_id": "b", "mode": "drive", "line": 'type "hello"'},
    ])
    client.executor.execute.assert_not_awaited()
    assert events["session.create"]["mode"] == "dry-run"
    assert events["session.create"]["drive_consent"] is False
    simulated, rejected = events["computer.command.results"]["results"]
    assert simulated["ok"] and simulated["simulated"]
    assert not rejected["ok"]


def test_enabled_client_requires_explicit_drive_command(monkeypatch):
    client = _client()
    events = _run(monkeypatch, client, [
        {"cmd_id": str(i), "mode": mode, "line": "click 5 9"}
        for i, mode in enumerate(("dry-run", None, "unknown", "drive"))
    ])
    client.executor.execute.assert_awaited_once()
    assert events["session.create"]["drive_consent"] is True
    assert [r["ok"] for r in events["computer.command.results"]["results"]] == [True, False, False, True]


def test_toggle_during_batch_never_replays_old_commands(monkeypatch):
    client = _client()

    async def switch(*args):
        client._set_drive_mode(False)
        client._set_drive_mode(True)
        return SimpleNamespace(ok=True, error=None)

    client.executor.execute.side_effect = switch
    events = _run(monkeypatch, client, [
        {"cmd_id": str(i), "mode": "drive", "line": "click 5 9"} for i in range(2)
    ])
    client.executor.execute.assert_awaited_once()
    assert not events["computer.command.results"]["results"][1]["ok"]
    client._save_settings_fn.assert_called_with({"drive_mode": True})


def test_offline_toggle_is_persisted_without_changing_live_state():
    client = _client()
    client.net_loop = client.out_queue = None
    client._set_drive_mode(False)
    assert not client.drive_mode and not client.live_on
    client._save_settings_fn.assert_called_once_with({"drive_mode": False})


@pytest.mark.parametrize("enabled", [False, True])
def test_mode_change_closes_old_session_without_a_late_stop_reply(monkeypatch, enabled):
    client = _client()
    client.drive_mode = enabled
    closed = asyncio.Event()

    class SwitchingSocket(Socket):
        async def close(self):
            closed.set()

        async def __aiter__(self):
            client._set_drive_mode(not enabled)
            await asyncio.wait_for(closed.wait(), timeout=1)
            yield json.dumps({"type": "session.closed"})

    ws = SwitchingSocket(client, [])
    monkeypatch.setattr(websockets, "connect", lambda *a, **kw: ws)
    monkeypatch.setattr(win, "_ensure_loopback_no_proxy", lambda: None)
    asyncio.run(asyncio.wait_for(client._network_main(), timeout=3))
    assert closed.is_set()
    expected = ["session.create", "live.stop"]
    if enabled:
        expected.append("client.state")
        assert ws.sent[-1]["data"] == {"drive_consent": False, "mode": "dry-run"}
    assert [msg["type"] for msg in ws.sent] == expected


def test_settings_drive_controls_do_not_change_target_or_cursor(tmp_path, monkeypatch):
    monkeypatch.setattr(win, "_win_settings_path", lambda: tmp_path / "settings.json")
    monkeypatch.setattr(win.MiniSkydiveWindowsClient, "_build_overlay_window", Mock())
    monkeypatch.setattr(win, "list_windows_displays", lambda: [])
    monkeypatch.setattr(win, "get_windows_primary_bounds", lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(win._NO_PROXY_OPENER, "open", Mock(side_effect=OSError("offline")))
    controls = {}

    class Radio(win._HeadlessTkStub.Radiobutton):
        def __init__(self, parent, **kw):
            super().__init__(parent, **kw)
            controls[kw["text"]] = kw

    monkeypatch.setattr(win._HeadlessTkStub, "Radiobutton", Radio)
    client = win.MiniSkydiveWindowsClient("ws://test.invalid/v1/session", tk_module=win._HeadlessTkStub)
    client._open_settings_dialog()
    for label, enabled in (("Dry run (no input)", False), ("Allow desktop control", True)):
        radio = controls[label]
        radio["variable"].set(radio["value"])
        radio["command"]()
        assert client.drive_mode is enabled
        assert controls["■ Windows Desktop"]["variable"].get() == "windows"
        assert controls["↖ AI Cursor ON"]["variable"].get() == "1"


def test_drive_preference_round_trip(tmp_path, monkeypatch):
    monkeypatch.setattr(win, "_win_settings_path", lambda: tmp_path / "settings.json")
    cls = win.MiniSkydiveWindowsClient
    monkeypatch.setattr(cls, "_build_overlay_window", Mock())
    monkeypatch.setattr(win, "get_windows_primary_bounds", lambda: (0, 0, 1920, 1080))

    def start():
        return cls("ws://test.invalid/v1/session", tk_module=win._HeadlessTkStub)

    first = start()
    assert first.drive_mode
    first._set_drive_mode(False)
    assert start().drive_mode is False
    win._save_win_settings({"drive_mode": "false"})
    assert start().drive_mode is False
