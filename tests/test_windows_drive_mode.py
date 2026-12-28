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


@pytest.fixture(autouse=True)
def settings_path(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setattr(win, "_win_settings_path", lambda: path)
    return path


def _client():
    client = win.MiniSkydiveWindowsClient.__new__(win.MiniSkydiveWindowsClient)
    client.ws_url = "ws://test.invalid/v1/session"
    client.stop_flag, client.ui_queue = threading.Event(), queue.Queue()
    client.live_on = False
    client.screen_w = client.screen_h = 100
    client._hydrate_saved_settings_to_backend = Mock()
    client._sync_runtime_config_from_backend = Mock()
    client._save_settings_fn = Mock(wraps=win._save_win_settings)
    client._load_settings_fn = win._load_saved_win_settings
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


@pytest.fixture
def start_client(monkeypatch):
    monkeypatch.setattr(win.MiniSkydiveWindowsClient, "_build_overlay_window", Mock())
    monkeypatch.setattr(win, "list_windows_displays", lambda: [])
    monkeypatch.setattr(win, "get_windows_primary_bounds", lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(win._NO_PROXY_OPENER, "open", Mock(side_effect=OSError("offline")))
    return lambda: win.MiniSkydiveWindowsClient("ws://test.invalid/v1/session", tk_module=win._HeadlessTkStub)


@pytest.fixture
def drive_controls(start_client, monkeypatch):
    controls = {}

    class Radio(win._HeadlessTkStub.Radiobutton):
        def __init__(self, parent, **kw):
            super().__init__(parent, **kw)
            controls[kw["text"]] = kw

    monkeypatch.setattr(win._HeadlessTkStub, "Radiobutton", Radio)
    client = start_client()
    client._open_settings_dialog()
    return client, controls


def test_settings_drive_controls_do_not_change_target_or_cursor(drive_controls):
    client, controls = drive_controls
    for label, enabled in (("Dry run (no input)", False), ("Allow desktop control", True)):
        radio = controls[label]
        radio["variable"].set(radio["value"])
        radio["command"]()
        assert client.drive_mode is enabled
        assert controls["■ Windows Desktop"]["variable"].get() == "windows"
        assert controls["↖ AI Cursor ON"]["variable"].get() == "1"


def test_drive_preference_round_trip(start_client):
    first = start_client()
    assert first.drive_mode
    first._set_drive_mode(False)
    assert start_client().drive_mode is False
    win._save_win_settings({"drive_mode": "false"})
    assert start_client().drive_mode is False


def test_failed_disable_survives_restart_and_explicit_reenable(start_client, settings_path):
    win._save_win_settings({"drive_mode": True, "theme": "light"})
    original = settings_path.read_bytes()
    client = start_client()
    client._save_settings_fn = Mock(return_value=None)  # Writer logged an error and returned.
    assert client._set_drive_mode(False) == "drive_off_backup"
    assert not client.drive_mode and client._drive_epoch == 1
    assert settings_path.read_bytes() == original
    restarted = start_client()
    assert not restarted.drive_mode
    assert restarted._set_drive_mode(True) is None
    assert restarted.drive_mode and start_client().drive_mode
    assert win._load_saved_win_settings()["theme"] == "light"


def test_drive_save_retry_never_reenables_or_reconnects_twice(start_client, monkeypatch):
    client = start_client()
    client._post_net = Mock()
    client._save_settings_fn = Mock(return_value=False)
    client.ui_language_pref = "zh-CN"
    monkeypatch.setattr(Path, "touch", Mock(side_effect=PermissionError))

    def retry(title, message, *, parent):
        assert not client.drive_mode
        assert "重启后可能重新开启" in message
        client._save_settings_fn = win._save_win_settings
        return True

    box = SimpleNamespace(askretrycancel=Mock(side_effect=retry))
    monkeypatch.setitem(sys.modules, "tkinter", SimpleNamespace(messagebox=box))
    client._choose_drive_mode(False, client.root)
    box.askretrycancel.assert_called_once()
    assert not client.drive_mode and not start_client().drive_mode
    client._post_net.assert_called_once_with("drive_changed", None)


def test_cannot_grant_drive_when_save_is_not_confirmed(start_client):
    win._save_win_settings({"drive_mode": False})
    client = start_client()
    client._post_net = Mock()
    client._save_settings_fn = Mock(return_value=None)
    assert client._set_drive_mode(True) == "drive_enable_failed"
    assert not client.drive_mode and not start_client().drive_mode
    client._post_net.assert_not_called()


def test_cancel_failed_enable_restores_radio_and_keeps_marker(drive_controls, start_client, monkeypatch):
    client, controls = drive_controls
    client._save_settings_fn = Mock(side_effect=PermissionError)
    assert client._set_drive_mode(False) == "drive_off_backup"
    client._save_settings_fn = win._save_win_settings
    box = SimpleNamespace(askretrycancel=Mock(return_value=False))
    monkeypatch.setitem(sys.modules, "tkinter", SimpleNamespace(messagebox=box))
    radio = controls["Allow desktop control"]
    radio["variable"].set("1")
    with monkeypatch.context() as m:
        m.setattr(Path, "unlink", Mock(side_effect=PermissionError))
        radio["command"]()
    box.askretrycancel.assert_called_once()
    assert radio["variable"].get() == "0"
    assert not client.drive_mode and not start_client().drive_mode
