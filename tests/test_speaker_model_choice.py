"""Tests for speaker model selection (ERes2NetV2 default / CAM++ option)."""
from __future__ import annotations

import os

import pytest

from skydive_agent.audio.speaker_id import (
    DEFAULT_SPEAKER_MODEL,
    SPEAKER_MODEL_CHOICES,
    SpeakerGate,
    speaker_model_filename,
    speaker_model_key,
)
from skydive_agent.config import SpeakerConfig

MODEL_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "models", "speaker")


def _tone(seconds: float = 2.0, freq: float = 240.0, rate: int = 16000) -> bytes:
    import math
    import struct

    n = int(rate * seconds)
    return b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * freq * i / rate))) for i in range(n))


def test_default_model_is_eres2netv2():
    assert DEFAULT_SPEAKER_MODEL == "eres2netv2"
    assert SpeakerConfig().model == "eres2netv2"


def test_model_choice_mapping():
    assert speaker_model_filename() == SPEAKER_MODEL_CHOICES["eres2netv2"]
    assert speaker_model_filename("campplus") == SPEAKER_MODEL_CHOICES["campplus"]
    assert speaker_model_key(SPEAKER_MODEL_CHOICES["campplus"]) == "campplus"
    # Unknown values fall back to the default model.
    assert speaker_model_filename("nope") == SPEAKER_MODEL_CHOICES["eres2netv2"]


def test_campplus_still_loads(tmp_path):
    model = os.path.join(MODEL_DIR, SPEAKER_MODEL_CHOICES["campplus"])
    if not os.path.isfile(model):
        pytest.skip("CAM++ model not present")
    gate = SpeakerGate(SpeakerConfig(model="campplus", model_dir=MODEL_DIR,
                                     profile_path=str(tmp_path / "p.json")))
    emb = gate.embed(_tone(2.0))
    assert len(emb) > 0


def test_switching_model_resets_loaded_state(tmp_path):
    model = os.path.join(MODEL_DIR, SPEAKER_MODEL_CHOICES["eres2netv2"])
    if not os.path.isfile(model):
        pytest.skip("ERes2NetV2 model not present")
    cfg = SpeakerConfig(model="eres2netv2", model_dir=MODEL_DIR, profile_path=str(tmp_path / "p.json"))
    gate = SpeakerGate(cfg)
    gate.embed(_tone(2.0))  # force load
    assert gate._extractor is not None
    gate.cfg = SpeakerConfig(model="campplus", model_dir=MODEL_DIR, profile_path=str(tmp_path / "p.json"))
    assert gate._extractor is None
    assert gate._profile_embeddings == []
