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
from skydive_agent.config import LLMConfig
from skydive_agent.desktop_settings import DIALECTS, migrate_realtime_settings, needs_key_clear, protocol_fields
from skydive_agent.llm.realtime_bridge import build_realtime_endpoint
from windows import miniskydive_win


OPENAI = ("wss://api.openai.com/v1/realtime", "gpt-realtime-2.1-mini")
GEMINI = (
    "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent",
    "gemini-live-1",
)


@pytest.mark.parametrize(("dialect", "expected"), [("gemini_live", GEMINI), ("openai_realtime", OPENAI)])
def test_realtime_picker_updates_presets_only(dialect, expected):
    for preset in [("", ""), *DIALECTS.values()]:
        assert protocol_fields(dialect, *preset) == expected
    assert protocol_fields("deepseek", *expected) == DIALECTS["deepseek"]
    assert protocol_fields("openai_realtime", "", "gpt-realtime-2.1") == (OPENAI[0], "gpt-realtime-2.1")
    assert protocol_fields("deepseek", OPENAI[0], "gpt-realtime-2.1") == DIALECTS["deepseek"]
    custom = ("wss://my-gateway.invalid/ws", "custom-model")
    assert protocol_fields(dialect, *custom) == custom
    assert protocol_fields("gemini_live", "", "gemini-4-live") == (GEMINI[0], "gemini-4-live")
    assert protocol_fields("deepseek", GEMINI[0], "models/gemini-4-live") == DIALECTS["deepseek"]


@pytest.mark.parametrize(("alias", "old", "dialect", "model"), [
    ("gemini-live", "models/gemini-2.0-flash-live-001", "gemini_live", GEMINI[1]),
    ("openai-realtime", "gpt-4o-realtime-preview", "openai_realtime", OPENAI[1]),
    ("realtime", "gpt-4o-realtime-preview", "openai_realtime", OPENAI[1]),
])
def test_realtime_migration_preserves_custom_fields(alias, old, dialect, model):
    custom_url = "wss://example.invalid/bridge"
    saved = {"dialect": alias, "model": old, "url": custom_url}
    migrate_realtime_settings(saved)
    assert saved == {"dialect": dialect, "model": model, "url": custom_url}
    saved["model"] = "models/custom-live"
    migrate_realtime_settings(saved)
    assert saved["model"] == "models/custom-live"
    other = {"dialect": "deepseek", "model": "your-vision-model"}
    migrate_realtime_settings(other)
    assert other == {"dialect": "deepseek", "model": "your-vision-model"}


@pytest.mark.parametrize(("client_module", "client_class", "platform"), [
    (miniskydive_linux, miniskydive_linux.MiniSkydiveLinuxClient, "linux"),
    (miniskydive_win, miniskydive_win.MiniSkydiveWindowsClient, "win"),
])
@pytest.mark.parametrize("key_fields", [{}, {"token": ""}, {"token": "private-test-value"}])
@pytest.mark.parametrize(("dialect", "old", "preset"), [
    ("gemini_live", "gemini-2.0-flash-live-001", GEMINI),
    ("openai_realtime", "gpt-4o-realtime-preview", OPENAI),
])
def test_reconnect_upgrades_old_presets(
    tmp_path, monkeypatch, capsys, client_module, client_class, platform, key_fields, dialect, old, preset,
):
    path = tmp_path / "settings.json"
    monkeypatch.setattr(client_module, f"_{platform}_settings_path", lambda: path)
    opener = Mock()
    monkeypatch.setattr(client_module, "_NO_PROXY_OPENER", opener)
    saved = {"dialect": dialect, "model": old, **key_fields}
    path.write_text(json.dumps(saved), encoding="utf-8")
    client = client_class.__new__(client_class)
    client.ws_url = "ws://127.0.0.1:8790/v1/session"
    client._hydrate_saved_settings_to_backend()
    req = opener.open.call_args.args[0]
    assert req.full_url == "http://127.0.0.1:8790/v1/config"
    assert json.loads(req.data) == {**saved, "url": preset[0], "model": preset[1]}
    assert "private-test-value" not in capsys.readouterr().out
    assert json.loads(path.read_text(encoding="utf-8")) == saved


@pytest.mark.parametrize("dialect", ["gemini_live", "openai_realtime"])
def test_clearing_runtime_or_saved_key_requires_confirmation(dialect):
    active = {"dialect": dialect, "url": DIALECTS[dialect][0]}
    gateway = {"dialect": dialect, "url": "wss://gateway.invalid/ws"}
    http = {"dialect": "deepseek"}
    assert needs_key_clear(active, gateway, True, {})
    assert needs_key_clear(gateway, active, False, {**gateway, "token": "old-key"})
    assert needs_key_clear(active, active, False, {**http, "token": "old-key"})
    assert needs_key_clear(http, {**http, "model": DIALECTS[dialect][1]}, True, {})
    assert not needs_key_clear(active, {**active, "model": "custom"}, True, {})
    assert not needs_key_clear(http, active, False, {})


def test_openai_realtime_env_key_is_limited_to_official_gateway(monkeypatch):
    for name in ("SKYDIVE_LLM_API_KEY", "SKYDIVE_API_TOKEN", "SKYDIVE_DS_LLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "openai-test")
    monkeypatch.setenv("GEMINI_API_KEY", "google-test")
    cfg = LLMConfig(dialect="openai_realtime", base_url=OPENAI[0])
    assert build_realtime_endpoint(cfg, cfg.dialect)[1]["Authorization"] == "Bearer openai-test"
    assert cfg.api_key(endpoint="ws://api.openai.com/v1/realtime") is None
    assert cfg.api_key(endpoint="wss://api.openai.com:8443/v1/realtime") is None
    cfg.base_url = "wss://gateway.invalid/ws"
    assert "Authorization" not in build_realtime_endpoint(cfg, cfg.dialect)[1]
    cfg.api_key_value = "explicit"
    assert build_realtime_endpoint(cfg, cfg.dialect)[1]["Authorization"] == "Bearer explicit"


def test_runtime_drops_key_on_provider_or_gateway_change(tmp_path):
    from starlette.testclient import TestClient
    from skydive_agent.agent.runtime import SkyDiveRuntime
    from skydive_agent.api.server import create_app
    from skydive_agent.audio.asr import MockASR
    from skydive_agent.config import AppConfig, VADConfig

    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.context.runs_dir = str(tmp_path)
    cfg.llm.api_key_value = "http-test"
    rt = SkyDiveRuntime(cfg, asr=MockASR(""))
    with TestClient(create_app(runtime=rt)) as client:
        def has_token(**payload):
            return client.post("/v1/config", json=payload).json()["has_token"]

        assert not has_token(dialect="openai_realtime", url=OPENAI[0], model=OPENAI[1])
        assert has_token(token="realtime-test")
        assert has_token(model="custom-model")
        assert not has_token(url="wss://gateway.invalid/ws")
        assert has_token(token="gateway-test")
        assert not has_token(dialect="gemini_live")
        assert has_token(token="gemini-test")
        assert not has_token(dialect="deepseek", url="https://example.invalid/v1", model="custom")


@pytest.mark.parametrize(("previous", "selected"), [
    ("openai_realtime", "gemini_live"),
    ("gemini_live", "deepseek"),
    ("deepseek", "openai_realtime"),
    ("openai_realtime", "deepseek"),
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
    client._key_settings = {"dialect": previous}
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
