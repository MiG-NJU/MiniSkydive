"""Desktop protocol selection and reconnect migration, without a display or network."""
import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from linux import miniskydive_linux
from skydive_agent.desktop_settings import DIALECTS, migrate_gemini_settings, needs_key_clear, protocol_fields
from windows import miniskydive_win


GEMINI = (
    "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent",
    "gemini-live-1",
)


@pytest.mark.parametrize("preset", [("", ""), DIALECTS["deepseek"], DIALECTS["openai_realtime"]])
def test_gemini_picker_updates_defaults_only(preset):
    assert protocol_fields("gemini_live", *preset) == GEMINI


def test_gemini_picker_allows_switching_back_and_preserves_custom_fields():
    assert protocol_fields("openai_realtime", *GEMINI) == DIALECTS["openai_realtime"]
    assert protocol_fields("deepseek", *GEMINI) == DIALECTS["deepseek"]
    assert protocol_fields("gemini_live", "", "gemini-4-live") == (GEMINI[0], "gemini-4-live")
    assert protocol_fields("deepseek", GEMINI[0], "models/gemini-4-live") == DIALECTS["deepseek"]
    custom = ("wss://my-gateway.invalid/ws", "models/custom-live")
    assert protocol_fields("gemini_live", *custom) == custom


def test_gemini_migration_preserves_unrelated_fields():
    custom_url = "wss://example.invalid/bridge"
    saved = {"dialect": "gemini-live", "model": "models/gemini-2.0-flash-live-001", "url": custom_url}
    migrate_gemini_settings(saved)
    assert saved == {"dialect": "gemini_live", "model": GEMINI[1], "url": custom_url}
    saved["model"] = "models/custom-live"
    migrate_gemini_settings(saved)
    assert saved["model"] == "models/custom-live"
    other = {"dialect": "deepseek", "model": "your-vision-model"}
    migrate_gemini_settings(other)
    assert other == {"dialect": "deepseek", "model": "your-vision-model"}


@pytest.mark.parametrize(("client_module", "client_class", "platform"), [
    (miniskydive_linux, miniskydive_linux.MiniSkydiveLinuxClient, "linux"),
    (miniskydive_win, miniskydive_win.MiniSkydiveWindowsClient, "win"),
])
@pytest.mark.parametrize("key_fields", [{}, {"token": ""}, {"token": "private-test-value"}])
def test_gemini_reconnect_upgrades_old_presets(tmp_path, monkeypatch, capsys, client_module, client_class, platform, key_fields):
    path = tmp_path / "settings.json"
    monkeypatch.setattr(client_module, f"_{platform}_settings_path", lambda: path)
    opener = Mock()
    monkeypatch.setattr(client_module, "_NO_PROXY_OPENER", opener)
    saved = {"dialect": "gemini_live", "model": "gemini-2.0-flash-live-001", **key_fields}
    path.write_text(json.dumps(saved), encoding="utf-8")
    client = client_class.__new__(client_class)
    client.ws_url = "ws://127.0.0.1:8790/v1/session"
    client._hydrate_saved_settings_to_backend()
    req = opener.open.call_args.args[0]
    assert req.full_url == "http://127.0.0.1:8790/v1/config"
    assert json.loads(req.data) == {**saved, "url": GEMINI[0], "model": GEMINI[1]}
    assert "private-test-value" not in capsys.readouterr().out
    assert json.loads(path.read_text(encoding="utf-8")) == saved


def test_stale_saved_key_requires_confirmation_even_after_runtime_switch():
    saved = {"dialect": "deepseek", "token": "old-key"}
    assert needs_key_clear("gemini_live", {"dialect": "gemini_live"}, False, saved)
    assert not needs_key_clear("deepseek", {"dialect": "deepseek"}, True, saved)
    assert not needs_key_clear("deepseek", {"dialect": "gemini_live"}, False, {})


def test_saved_live_key_cannot_follow_a_gateway_change_on_restart():
    saved = {"dialect": "gemini_live", "url": GEMINI[0], "token": "old-key"}
    assert needs_key_clear("gemini_live", {"dialect": "gemini_live", "url": "wss://gateway.invalid/ws"}, True, saved)
    assert not needs_key_clear("gemini_live", {"dialect": "gemini_live", "model": "gemini-4-live"}, True, saved)
    assert needs_key_clear("deepseek", {"dialect": "deepseek", "model": "gemini-4-live"}, True,
                           {"dialect": "deepseek", "token": "other-key"})


@pytest.mark.parametrize(("previous", "selected"), [
    ("openai_realtime", "gemini_live"),
    ("gemini_live", "deepseek"),
])
def test_windows_requires_confirmation_before_clearing_previous_key(monkeypatch, previous, selected):
    from windows import ui_components

    confirm = Mock(return_value=False)
    monkeypatch.setattr(ui_components, "confirm_clear_key", confirm)
    client = miniskydive_win.MiniSkydiveWindowsClient.__new__(miniskydive_win.MiniSkydiveWindowsClient)
    client._form = {
        "dialect": miniskydive_win._HeadlessTkStub.StringVar(selected),
        "token": miniskydive_win._HeadlessTkStub.StringVar(""),
    }
    client._key_dialect = previous
    client._has_secret = {"token": True}
    client._clean_ascii_fn = miniskydive_win._clean_ascii_field
    client._saving = False
    client._settings_win = Mock()
    client._lang = lambda: "en"
    client._refresh_form = Mock()
    client._post_config = Mock()
    client._load_settings_fn = Mock(return_value={})
    client._save_settings_fn = Mock()
    client._save_form(quick=True)
    confirm.assert_called_once()
    client._post_config.assert_not_called()
    client._save_settings_fn.assert_not_called()
    confirm.return_value = True
    client._save_form(quick=True)
    assert client._post_config.call_args.args[0]["token"] == ""
    assert client._save_settings_fn.call_args.args[0]["token"] == ""
    assert not client._has_secret["token"]
