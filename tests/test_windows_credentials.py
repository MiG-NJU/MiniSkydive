"""Isolated Windows credential and settings tests. Never read the user's settings."""
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
from windows import miniskydive_win as app


@pytest.fixture
def path(tmp_path, monkeypatch):
    target = tmp_path / "settings.json"
    monkeypatch.setattr(app, "_win_settings_path", lambda: target)
    if os.name != "nt":
        # Exercise persistence on other CI hosts, never ship a plaintext fallback.
        def fake(data, field, *, decrypt):
            prefix = field.encode() + b":"
            if decrypt:
                if not data.startswith(prefix):
                    raise OSError
                return data[len(prefix):]
            return prefix + data
        monkeypatch.setattr(app.credential_store, "_crypt", fake)
    return target


def disk(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_migrate_both_keys_and_preserve_preferences(path):
    old = {"token": "test-vision-value", "asr_api_key": "test-speech-value",
           "url": "https://example.invalid/v1", "theme": "dark", "future": {"data": 42}}
    path.write_text(json.dumps(old), encoding="utf-8")
    assert app._load_saved_win_settings() == old
    raw = disk(path)
    for key in ("token", "asr_api_key"):
        assert key not in raw and old[key] not in path.read_text(encoding="utf-8")
        assert raw[key + "_dpapi"].startswith("v1:")
    assert app._load_saved_win_settings() == old
    assert app._save_win_settings({"theme": "light", "token": None})
    assert disk(path) == {**raw, "theme": "light"}
    assert app._load_saved_win_settings() == {**old, "theme": "light"}


def test_write_before_first_read_and_independent_clear(path):
    path.write_text(json.dumps({"token": "test-one", "asr_api_key": "test-two"}))
    assert app._save_win_settings({"drive_mode": False})
    assert "test-one" not in path.read_text()
    assert app._save_win_settings({"token": "test-replaced"})
    assert app._save_win_settings({"asr_api_key": ""})
    data = app._load_saved_win_settings()
    assert data["token"] == "test-replaced" and not data.get("asr_api_key")
    assert "test-replaced" not in path.read_text()
    assert app._save_win_settings({"token": ""})
    assert not app._load_saved_win_settings().get("token")


def test_unreadable_key_survives_unrelated_save_and_can_be_replaced(path):
    app._save_win_settings({"token": "old-value", "asr_api_key": "speech-value"})
    raw = disk(path)
    raw["token_dpapi"] = "v1:invalid!"
    path.write_text(json.dumps(raw))
    settings = app._load_saved_win_settings()
    assert not settings.get("token") and settings["asr_api_key"] == "speech-value"
    assert "token" in settings["_unavailable_secrets"]
    assert app._save_win_settings({"theme": "light"})
    assert disk(path)["token_dpapi"] == "v1:invalid!"
    assert app._save_win_settings({"token": "restored-value"})
    assert app._load_saved_win_settings()["token"] == "restored-value"


def test_protection_failure_does_not_downgrade_or_log_secrets(path, monkeypatch, capsys):
    old = b'{"token":"legacy-sensitive","theme":"dark"}'
    path.write_bytes(old)
    failure = Mock(side_effect=OSError("legacy-sensitive new-sensitive"))
    monkeypatch.setattr(app.credential_store, "_crypt", failure)
    data = app._load_saved_win_settings()
    assert data["theme"] == "dark" and not data.get("token")
    assert app._save_win_settings({"token": "new-sensitive"}) is False
    assert path.read_bytes() == old
    captured = capsys.readouterr()
    assert "sensitive" not in captured.out + captured.err


def test_atomic_replace_failure_preserves_original(path, monkeypatch):
    old = b'{"token":"old-value","unknown":1}'
    path.write_bytes(old)
    monkeypatch.setattr(os, "replace", Mock(side_effect=PermissionError))
    assert not app._save_win_settings({"asr_api_key": "new-value"})
    assert path.read_bytes() == old
    assert list(path.parent.iterdir()) == [path]


def test_malformed_file_is_not_overwritten(path):
    path.write_bytes(b'{"model":')
    assert not app._save_win_settings({"token": "new-value"})
    assert path.read_bytes() == b'{"model":'


def test_concurrent_preferences_do_not_lose_secret(path):
    updates = [{"token": "kept-value"}] + [{f"field{i}": i} for i in range(12)]
    with ThreadPoolExecutor(4) as pool:
        assert all(pool.map(app._save_win_settings, updates))
    assert app._load_saved_win_settings() == {k: v for changes in updates for k, v in changes.items()}


@pytest.mark.skipif(os.name != "nt", reason="Real per-user DPAPI requires Windows")
def test_native_dpapi_randomized_and_bound_to_field(path):
    protect = app.credential_store._crypt
    secret = "临时测试🔑".encode()
    cipher = protect(secret, "token", decrypt=False)
    assert cipher != secret and cipher != protect(secret, "token", decrypt=False)
    assert protect(cipher, "token", decrypt=True) == secret
    with pytest.raises(OSError):
        protect(cipher, "asr_api_key", decrypt=True)
    with pytest.raises(OSError):
        protect(cipher[:12], "token", decrypt=True)


def form():
    client = app.MiniSkydiveWindowsClient.__new__(app.MiniSkydiveWindowsClient)
    client._saving = False
    client._save_settings_fn = app._save_win_settings
    client._clean_ascii_fn = app._clean_ascii_field
    client._post_config = Mock()
    client._refresh_form = Mock()
    client._has_secret = {"token": True, "asr_api_key": True}
    client._pending_clear = set()
    client._unavailable_secrets = set()
    client._form = {}
    for key, value in {"token": "", "asr_api_key": "", "asr_mode": "http",
                       "capture_max_edge": "1280", "capture_jpeg_quality": "80"}.items():
        client._form[key] = Mock()
        client._form[key].get.return_value = value
    return client


@pytest.mark.parametrize("key", ["token", "asr_api_key"])
def test_explicit_clear_reaches_backend_and_spares_other_key(path, key):
    keys = {"token": "test-vlm", "asr_api_key": "test-asr"}
    app._save_win_settings(keys)
    c = form()
    c._toggle_clear_secret(key)
    assert app._load_saved_win_settings() == keys
    c._save_form()
    payload = c._post_config.call_args.args[0]
    if key == "token":
        assert payload["token"] == "" and "api_key" not in payload["asr"]
    else:
        assert payload["asr"]["api_key"] == "" and "token" not in payload
    loaded = app._load_saved_win_settings()
    assert not c._has_secret[key] and not loaded.get(key)
    other = next(k for k in keys if k != key)
    assert loaded[other] == keys[other]


def test_clear_asr_key_preserves_profile_and_display_on_reconnect(path, monkeypatch):
    c = form()
    c.ws_url = "ws://test.invalid/v1/session"
    c.executor = Mock()
    for key, value in (("asr_profile", "sensevoice-small"), ("display_target", "2")):
        c._form[key] = Mock()
        c._form[key].get.return_value = value
    assert app._save_win_settings({"asr_api_key": "old-key"})
    c._toggle_clear_secret("asr_api_key")
    c._save_form()
    payload = c._post_config.call_args.args[0]
    assert payload["asr"] == {"mode": "http", "local_profile": "sensevoice-small", "api_key": ""}
    assert c.display_target == c.executor.display_target == payload["display_target"] == "2"
    opener = Mock()
    monkeypatch.setattr(app, "_NO_PROXY_OPENER", opener)
    c._hydrate_saved_settings_to_backend()
    replay = json.loads(opener.open.call_args.args[0].data)
    assert replay["asr"] == payload["asr"]
    assert replay["display_target"] == "2"


def test_failed_save_does_not_switch_display_or_lose_pending_clear(path):
    c = form()
    c.display_target = "auto"
    c.executor = Mock(display_target="auto")
    c._form["display_target"] = Mock()
    c._form["display_target"].get.return_value = "2"
    c._toggle_clear_secret("asr_api_key")
    c._save_settings_fn = Mock(return_value=False)
    c._save_form()
    assert c.display_target == c.executor.display_target == "auto"
    assert c._pending_clear == {"asr_api_key"}
    c._post_config.assert_not_called()


def test_form_does_not_report_success_when_storage_failed(path):
    c = form()
    c._form["token"].get.return_value = "new-value"
    c._save_settings_fn = Mock(return_value=False)
    c._save_form(quick=True)
    c._post_config.assert_not_called()
    c._form["token"].set.assert_not_called()
    assert c._notice == "settings_save_failed" and not c._saving


def test_hydration_skips_bad_ciphertext_and_never_sends_internal_fields(path, monkeypatch):
    c = form()
    c.ws_url = "ws://test.invalid/v1/session"
    assert app._save_win_settings({"token": "test-vlm", "asr_api_key": "test-asr"})
    opener = Mock()
    monkeypatch.setattr(app, "_NO_PROXY_OPENER", opener)
    c._hydrate_saved_settings_to_backend()
    assert json.loads(opener.open.call_args.args[0].data) == {"token": "test-vlm", "asr": {"api_key": "test-asr"}}
    path.write_text(json.dumps({**disk(path), "token_dpapi": "v2:unknown"}))
    c._hydrate_saved_settings_to_backend()
    assert json.loads(opener.open.call_args.args[0].data) == {"asr": {"api_key": "test-asr"}}


def test_offline_clear_is_replayed_when_the_backend_reconnects(path, monkeypatch):
    c = form()
    c.ws_url = "ws://test.invalid/v1/session"
    app._save_win_settings({"token": "test-key", "asr_api_key": "test-speech"})
    assert app._save_win_settings({"token": ""})
    opener = Mock()
    monkeypatch.setattr(app, "_NO_PROXY_OPENER", opener)
    c._hydrate_saved_settings_to_backend()
    assert json.loads(opener.open.call_args.args[0].data) == {"token": "", "asr": {"api_key": "test-speech"}}
    assert app._save_win_settings({"token": "replacement"})
    assert app._load_saved_win_settings()["token"] == "replacement"


def test_sanitized_blank_does_not_clear_saved_secret(path):
    app._save_win_settings({"token": "kept-key"})
    c = form()
    c._form["token"].get.return_value = "\u200b"
    c._save_form()
    assert app._load_saved_win_settings()["token"] == "kept-key"
    assert "token" not in c._post_config.call_args.args[0]


def test_undo_clear_and_replacement(path):
    app._save_win_settings({"token": "old-key"})
    c = form()
    c._toggle_clear_secret("token")
    c._toggle_clear_secret("token")
    c._save_form()
    assert "token" not in c._post_config.call_args.args[0]
    assert app._load_saved_win_settings()["token"] == "old-key"
    c = form()
    c._toggle_clear_secret("token")
    c._form["token"].get.return_value = "new-key"
    c._save_form()
    assert app._load_saved_win_settings()["token"] == "new-key"


def test_migration_checks_round_trip_before_replace(path, monkeypatch):
    original = b'{"token":"legacy-value","layout":"dark"}'
    path.write_bytes(original)
    monkeypatch.setattr(app.credential_store, "_crypt", lambda *a, **kw: b"mismatch")
    assert not app._load_saved_win_settings().get("token")
    assert path.read_bytes() == original
