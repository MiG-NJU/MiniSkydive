"""Tests for `skydive-agent doctor` setup diagnostics (Windows / Linux / model checks)."""
from __future__ import annotations

import json
import sys
import types

import pytest

from skydive_agent import cli
from skydive_agent.config import AppConfig


class _FakeVad:
    def __init__(self, name: str) -> None:
        self.backend_name = name


def _stub_environment(monkeypatch, tmp_path, *, perms: dict, vad_name: str = "silero", elevated: bool = False):
    cfg = AppConfig()
    cfg.agent.device_target = "auto"
    monkeypatch.setattr(cli, "load_config", lambda _path=None: cfg)
    monkeypatch.setattr("skydive_agent.actions.executor.check_platform_permissions", lambda **_kw: dict(perms))
    monkeypatch.setattr("skydive_agent.audio.vad.make_vad", lambda _cfg=None: _FakeVad(vad_name))

    model_dir = tmp_path / "sensevoice"
    model_dir.mkdir()
    (model_dir / "tokens.txt").write_text("t", encoding="utf-8")
    (model_dir / "model.int8.onnx").write_bytes(b"x")
    monkeypatch.setattr("skydive_agent.audio.asr.resolve_sensevoice_dir", lambda _p="": model_dir)

    monkeypatch.setitem(
        sys.modules,
        "sounddevice",
        types.SimpleNamespace(query_devices=lambda kind=None: {"name": "Test Mic", "default_samplerate": 48000.0}),
    )
    monkeypatch.setattr("skydive_agent.actions.windows_executor.is_windows_admin_or_high_integrity", lambda: elevated)


def test_doctor_json_windows_reports_ok_with_uipi_warning(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(sys, "platform", "win32")
    _stub_environment(
        monkeypatch,
        tmp_path,
        perms={
            "platform": "win32",
            "screen_recording": True,
            "accessibility": True,
            "logical_width": 1920.0,
            "logical_height": 1080.0,
        },
        elevated=False,
    )

    with pytest.raises(SystemExit) as exc:
        cli.main(["doctor", "--json"])

    assert exc.value.code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    assert report["target"]["resolved"] == "windows"
    assert report["vad"]["active"] == "silero"
    assert report["asr"]["model_ready"] is True
    assert report["microphone"]["name"] == "Test Mic"
    assert report["windows"]["elevated"] is False
    assert any("UIPI" in w for w in report["warnings"])


def test_doctor_fails_on_linux_without_input_backend(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(sys, "platform", "linux")
    _stub_environment(
        monkeypatch,
        tmp_path,
        perms={
            "platform": "linux",
            "session_type": "wayland",
            "capture_backend": "pil_imagegrab",
            "input_backend": "none",
            "screen_recording": False,
            "accessibility": False,
        },
    )

    with pytest.raises(SystemExit) as exc:
        cli.main(["doctor", "--target", "linux", "--json"])

    assert exc.value.code == 1
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False
    assert any("xdotool" in e and "ydotool" in e for e in report["errors"])
    assert any("wayland" in w.lower() for w in report["warnings"])


def test_doctor_warns_when_silero_vad_falls_back_to_energy(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(sys, "platform", "win32")
    _stub_environment(
        monkeypatch,
        tmp_path,
        perms={"platform": "win32", "screen_recording": True, "accessibility": True},
        vad_name="energy",
    )

    with pytest.raises(SystemExit) as exc:
        cli.main(["doctor", "--json"])

    assert exc.value.code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["vad"] == {"requested": "silero", "active": "energy"}
    assert any("silero-vad" in w for w in report["warnings"])
