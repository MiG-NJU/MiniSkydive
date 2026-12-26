"""Tests for the enrolled-speaker (voiceprint) gate."""
from __future__ import annotations

import os
import pytest

from skydive_agent.config import AppConfig, SpeakerConfig
from skydive_agent.audio.speaker_id import SpeakerGate

MODEL_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "models", "speaker")
MODEL = os.path.join(MODEL_DIR, "3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx")


def _tone(seconds: float = 1.0, freq: float = 220.0, rate: int = 16000) -> bytes:
    import math
    import struct

    n = int(rate * seconds)
    return b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * freq * i / rate))) for i in range(n))


def _usable() -> bool:
    return os.path.isfile(MODEL)


pytestmark = pytest.mark.skipif(not _usable(), reason="CAM++ speaker model not present")


def test_disabled_gate_passes_everything(tmp_path):
    cfg = SpeakerConfig(enabled=False, profile_path=str(tmp_path / "p.json"))
    gate = SpeakerGate(cfg)
    assert gate.verify(_tone(2.0)).ok is True


def test_short_audio_is_not_trusted(tmp_path):
    cfg = SpeakerConfig(enabled=True, profile_path=str(tmp_path / "p.json"), model_dir=MODEL_DIR,
                        threshold=0.5, min_speech_ms=400)
    gate = SpeakerGate(cfg)
    res = gate.verify(_tone(0.1))
    assert res.ok is False
    assert res.reason == "too_short"


def test_no_profile_drops_or_falls_back_per_policy(tmp_path):
    cfg = SpeakerConfig(enabled=True, profile_path=str(tmp_path / "p.json"), model_dir=MODEL_DIR,
                        threshold=0.5, min_speech_ms=100, fallback_accept=True)
    gate = SpeakerGate(cfg)
    res = gate.verify_policy(_tone(1.0))
    assert res.reason.endswith("fallback_accept")
    assert res.ok is True

    cfg.fallback_accept = False
    res2 = gate.verify_policy(_tone(1.0))
    assert res2.ok is False
    assert res2.reason == "no_profile"


def test_enroll_then_verify_same_voice(tmp_path):
    cfg = SpeakerConfig(enabled=True, profile_path=str(tmp_path / "p.json"), model_dir=MODEL_DIR,
                        threshold=0.5, min_speech_ms=400)
    gate = SpeakerGate(cfg)
    samples = [_tone(2.0, 180.0), _tone(2.0, 185.0), _tone(2.0, 190.0)]
    info = gate.enroll(samples)
    assert info["samples"] == 3
    assert gate.has_profile is True
    res = gate.verify(_tone(2.0, 188.0))
    assert res.reason == "match"
    assert res.ok is True
    assert 0.0 <= res.score <= 1.0


def test_enroll_rejects_too_short(tmp_path):
    cfg = SpeakerConfig(enabled=True, profile_path=str(tmp_path / "p.json"), model_dir=MODEL_DIR,
                        min_enroll_ms=4000)
    gate = SpeakerGate(cfg)
    with pytest.raises(ValueError):
        gate.enroll([_tone(0.5)])


def test_config_roundtrip_has_speaker_section():
    cfg = AppConfig()
    assert hasattr(cfg, "speaker")
    assert cfg.speaker.enabled is False
    assert 0.0 < cfg.speaker.threshold < 1.0
