from __future__ import annotations

import asyncio
import json
import math
import wave
from pathlib import Path

import numpy as np
import pytest
from starlette.testclient import TestClient

from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.server import create_app
from skydive_agent.api.skydive_session import MEDIA_HEADER, SkydiveAppSession
from skydive_agent.audio import voiceprint
from skydive_agent.audio.asr import MockASR
from skydive_agent.audio.voiceprint import (
    CAMPP_PLUS_MODEL_FILE,
    VoiceprintVerifier,
    cosine_similarity,
    default_voiceprint_profile,
    enroll,
    ensure_campplus_model,
    load_profile,
    save_profile,
)
from skydive_agent.config import AppConfig, ASRConfig, VADConfig, load_config
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult


# ---------------------------------------------------------------------------
# Synthetic CAM++ stand-in: embeds by dominant frequency band.
# 200-300 Hz tones -> [1, 0] (enrolled speaker), higher tones -> [0, 1] (impostor).
# Never loads a model, never touches the network.
# ---------------------------------------------------------------------------
class _FakeStream:
    def __init__(self) -> None:
        self.rate: int | None = None
        self.samples: np.ndarray | None = None

    def accept_waveform(self, sample_rate: int, samples: np.ndarray) -> None:
        self.rate = int(sample_rate)
        self.samples = np.asarray(samples, dtype=np.float32)


class _FakeExtractor:
    def __init__(self) -> None:
        self.calls = 0
        self.last_stream: _FakeStream | None = None

    def create_stream(self) -> _FakeStream:
        return _FakeStream()

    def compute(self, stream: _FakeStream) -> list[float]:
        self.calls += 1
        self.last_stream = stream
        assert stream.samples is not None and stream.rate
        if stream.samples.size == 0:
            return [0.0, 0.0]
        if stream.samples.size < 4:
            return [0.0, 1.0]
        spec = np.abs(np.fft.rfft(stream.samples))
        freqs = np.fft.rfftfreq(stream.samples.size, d=1.0 / float(stream.rate))
        if spec.size <= 1:
            return [0.0, 1.0]
        peak = float(freqs[int(np.argmax(spec[1:])) + 1])
        return [1.0, 0.0] if peak < 300.0 else [0.0, 1.0]


class _MinimalLLM:
    def __init__(self) -> None:
        self.last_usage: dict[str, int] = {}
        self.last_ttft_ms = 1.0
        self.calls = 0

    async def stream_fast_action(self, _messages):
        self.calls += 1
        self.last_usage = {"prompt_tokens": 100}
        yield 'done "ok"\n'

    async def reflect_low_thinking(self, _messages) -> LLMCallResult:
        return LLMCallResult(
            content=json.dumps(
                {
                    "task_completed": True,
                    "should_continue": False,
                    "next_action_plan": "",
                    "reason": "ok",
                    "confidence": 0.99,
                }
            ),
            elapsed_ms=2.0,
            usage={"prompt_tokens": 120},
        )

    async def aclose(self) -> None:
        return None


class _StubDualModeLLM:
    """Mirrors the consolidated session tests: emits one click then done."""

    def __init__(self) -> None:
        self.last_usage: dict[str, int] = {}
        self.last_ttft_ms = 3.0

    async def stream_fast_action(self, _messages):
        self.last_usage = {"prompt_tokens": 420}
        yield "click 400 250 left\n"
        yield 'done "typed"\n'

    async def reflect_low_thinking(self, _messages) -> LLMCallResult:
        return LLMCallResult(
            content=json.dumps(
                {
                    "task_completed": True,
                    "should_continue": False,
                    "next_action_plan": "",
                    "reason": "done",
                    "confidence": 0.95,
                }
            ),
            elapsed_ms=8.0,
            usage={"prompt_tokens": 550},
        )

    async def aclose(self) -> None:
        return None


def _tone_pcm16(freq: float, seconds: float, rate: int = 16000, amp: int = 13000) -> bytes:
    n = int(rate * seconds)
    t = np.arange(n, dtype=np.float32) / float(rate)
    return (amp * np.sin(2.0 * math.pi * freq * t)).astype(np.int16).tobytes()


def _speech_pcm24k(freq: float, seconds: float = 0.25, amp: int = 12000) -> bytes:
    n = int(24000 * seconds)
    t = np.arange(n, dtype=np.float32) / 24000.0
    return (amp * np.sin(2.0 * math.pi * freq * t)).astype(np.int16).tobytes()


def _silence_pcm24k(seconds: float = 0.35) -> bytes:
    return np.zeros(int(24000 * seconds), dtype=np.int16).tobytes()


def _no_network(*_args, **_kwargs):
    raise AssertionError("voiceprint tests must never download models")


def _make_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, _FakeExtractor]:
    fake = _FakeExtractor()
    monkeypatch.setattr(voiceprint, "build_extractor", lambda model_dir=None, *, auto_download=True: fake)
    profile = tmp_path / "voiceprint" / "profile.json"
    enroll(_tone_pcm16(200.0, 0.4), 16000, profile, tmp_path / "vp-model", extractor=fake)
    return profile, fake


def _voiceprint_asr_cfg(tmp_path: Path, profile: str | Path, *, gate: bool) -> ASRConfig:
    return ASRConfig(
        mode="mock",
        voiceprint_gate=gate,
        voiceprint_profile=str(profile),
        voiceprint_threshold=0.5,
        voiceprint_model_dir=str(tmp_path / "vp-model"),
    )


def _feed_utterance(rt: SkyDiveRuntime, freq: float) -> tuple[list[dict], list[str]]:
    async def _run():
        events: list[str] = []
        rt.on_event(lambda ev: events.append(ev.type))
        triggered: list[dict] = []
        triggered.extend(await rt.feed_audio_pcm(_tone_pcm16(freq, 0.28), 16000))
        triggered.extend(await rt.feed_audio_pcm(np.zeros(int(16000 * 0.45), dtype=np.int16).tobytes(), 16000))
        if triggered:
            await asyncio.sleep(0)
            await rt.stop_current(reason="test_cleanup")
        return triggered, events

    return asyncio.run(_run())


# === test_voiceprint_math_and_profiles.py ===
def test_cosine_similarity_l2_normalize_and_profile_roundtrip_json_npy(tmp_path):
    assert cosine_similarity([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert cosine_similarity([1.0, 0.0], [-1.0, 0.0]) == pytest.approx(-1.0)
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)
    assert cosine_similarity([3.0, 4.0], [6.0, 8.0]) == pytest.approx(1.0)
    assert cosine_similarity([0.0, 0.0], [1.0, 0.0]) == 0.0
    assert cosine_similarity([1.0], [1.0, 0.0]) == 0.0

    emb = np.array([3.0, 4.0, 0.0], dtype=np.float32)
    p_json = tmp_path / "profile.json"
    save_profile(p_json, emb, sample_rate=16000)
    loaded = load_profile(p_json)
    assert loaded.shape == (3,)
    assert np.linalg.norm(loaded) == pytest.approx(1.0, rel=1e-5)
    assert cosine_similarity(loaded, emb) == pytest.approx(1.0, rel=1e-5)
    data = json.loads(p_json.read_text(encoding="utf-8"))
    assert data["model"] == CAMPP_PLUS_MODEL_FILE
    assert data["dim"] == 3 and len(data["embedding"]) == 3

    p_npy = tmp_path / "profile.npy"
    save_profile(p_npy, emb)
    loaded_npy = load_profile(p_npy)
    assert cosine_similarity(loaded_npy, emb) == pytest.approx(1.0, rel=1e-5)
    with pytest.raises(FileNotFoundError):
        load_profile(tmp_path / "missing.json")


def test_verify_accepts_enrolled_speaker_and_rejects_impostor_with_fake_extractor(tmp_path, monkeypatch):
    profile, fake = _make_profile(tmp_path, monkeypatch)
    owner = _tone_pcm16(200.0, 0.4)
    impostor = _tone_pcm16(500.0, 0.4)

    assert fake.calls == 1  # only enroll() computed an embedding so far
    assert fake.last_stream is not None
    assert fake.last_stream.rate == 16000
    assert fake.last_stream.samples is not None
    assert fake.last_stream.samples.dtype == np.float32
    assert fake.last_stream.samples.size == 6400

    verifier = VoiceprintVerifier(profile, model_dir=tmp_path / "vp-model", threshold=0.5)
    assert fake.calls == 1  # lazy: no inference before verify()

    ok, sim = verifier.verify(owner, 16000)
    assert ok is True and sim == pytest.approx(1.0, abs=1e-4)
    ok2, sim2 = verifier.verify(impostor, 16000)
    assert ok2 is False and sim2 == pytest.approx(0.0, abs=1e-4)
    # Explicit threshold override applies (a stricter-than-1 threshold rejects even the owner).
    ok3, sim3 = verifier.verify(owner, 16000, threshold=1.01)
    assert ok3 is False and sim3 == pytest.approx(1.0, abs=1e-4)
    # Sample rate is forwarded verbatim to accept_waveform (sherpa accepts arbitrary rates).
    verifier.verify(owner, 24000)
    assert fake.last_stream is not None and fake.last_stream.rate == 24000


# === test_voiceprint_fail_open.py ===
def test_verifier_fails_open_when_profile_or_model_missing(tmp_path, monkeypatch, capsys):
    build_calls = 0

    def _build(*_args, **_kwargs):
        nonlocal build_calls
        build_calls += 1
        raise FileNotFoundError("no CAM++ model in tests")

    monkeypatch.setattr(voiceprint, "build_extractor", _build)
    pcm = _tone_pcm16(200.0, 0.2)

    # 1) Missing profile -> warn once, allow audio, never build/load the model.
    no_profile = VoiceprintVerifier(tmp_path / "missing.json", model_dir=tmp_path / "m")
    assert no_profile.verify(pcm, 16000) == (True, 0.0)
    assert build_calls == 0
    out = capsys.readouterr().out
    assert out.count("Profile not found") == 1
    assert no_profile.verify(pcm, 16000) == (True, 0.0)
    assert capsys.readouterr().out == ""
    assert build_calls == 0

    # 2) Profile present but model unavailable -> warn once, allow audio, latch the failure.
    profile = save_profile(tmp_path / "profile.json", [1.0, 0.0])
    verifier = VoiceprintVerifier(profile, model_dir=tmp_path / "m", auto_download=False)
    assert verifier.verify(pcm, 16000) == (True, 0.0)
    assert build_calls == 1
    assert "CAM++ model unavailable" in capsys.readouterr().out
    assert verifier.verify(pcm, 16000) == (True, 0.0)
    assert build_calls == 1
    assert capsys.readouterr().out == ""


def test_verifier_fails_open_when_extraction_raises(tmp_path, monkeypatch, capsys):
    class _BrokenExtractor:
        def create_stream(self):
            raise RuntimeError("boom")

    monkeypatch.setattr(voiceprint, "build_extractor", lambda *_a, **_k: _BrokenExtractor())
    profile = save_profile(tmp_path / "profile.json", [1.0, 0.0])
    verifier = VoiceprintVerifier(profile, model_dir=tmp_path / "m")
    assert verifier.verify(_tone_pcm16(200.0, 0.1), 16000) == (True, 0.0)
    assert "Speaker verification failed" in capsys.readouterr().out
    assert verifier.verify(_tone_pcm16(200.0, 0.1), 16000) == (True, 0.0)
    assert capsys.readouterr().out == ""


def test_ensure_campplus_model_offline_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(voiceprint.urllib.request, "urlopen", _no_network)
    model_dir = tmp_path / "vp-model"
    model_dir.mkdir()
    model_file = model_dir / CAMPP_PLUS_MODEL_FILE
    model_file.write_bytes(b"fake-onnx")
    assert ensure_campplus_model(model_dir) == model_file
    with pytest.raises(FileNotFoundError):
        ensure_campplus_model(tmp_path / "empty-model-dir", auto_download=False)
    profile = default_voiceprint_profile()
    assert profile.name == "profile.json"
    assert profile.parent.name == "voiceprint"


def test_voiceprint_config_defaults_off_and_toml_env_overrides(tmp_path, monkeypatch):
    for key in (
        "SKYDIVE_VOICEPRINT_GATE",
        "SKYDIVE_VOICEPRINT_PROFILE",
        "SKYDIVE_VOICEPRINT_THRESHOLD",
        "SKYDIVE_VOICEPRINT_MODEL_DIR",
    ):
        monkeypatch.delenv(key, raising=False)

    default_cfg = AppConfig()
    assert default_cfg.asr.voiceprint_gate is False
    assert default_cfg.asr.voiceprint_profile == ""
    assert default_cfg.asr.voiceprint_threshold == 0.5
    assert default_cfg.asr.voiceprint_model_dir == ""

    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        "[asr]\n"
        "voiceprint_gate = true\n"
        'voiceprint_profile = "vp/profile.json"\n'
        "voiceprint_threshold = 0.62\n"
        'voiceprint_model_dir = "vp/model"\n',
        encoding="utf-8",
    )
    loaded = load_config(cfg_file)
    assert loaded.asr.voiceprint_gate is True
    assert loaded.asr.voiceprint_profile == "vp/profile.json"
    assert loaded.asr.voiceprint_threshold == 0.62
    assert loaded.asr.voiceprint_model_dir == "vp/model"

    monkeypatch.setenv("SKYDIVE_VOICEPRINT_GATE", "1")
    monkeypatch.setenv("SKYDIVE_VOICEPRINT_PROFILE", str(tmp_path / "env-profile.json"))
    monkeypatch.setenv("SKYDIVE_VOICEPRINT_THRESHOLD", "0.73")
    monkeypatch.setenv("SKYDIVE_VOICEPRINT_MODEL_DIR", str(tmp_path / "env-model"))
    env_cfg = load_config(None)
    assert env_cfg.asr.voiceprint_gate is True
    assert env_cfg.asr.voiceprint_profile == str(tmp_path / "env-profile.json")
    assert env_cfg.asr.voiceprint_threshold == 0.73
    assert env_cfg.asr.voiceprint_model_dir == str(tmp_path / "env-model")


# === test_voiceprint_cli.py ===
def test_cli_enroll_and_verify_from_wav(tmp_path, monkeypatch, capsys):
    fake = _FakeExtractor()
    monkeypatch.setattr(voiceprint, "build_extractor", lambda model_dir=None, *, auto_download=True: fake)
    profile = tmp_path / "cli-profile.json"
    model_dir = tmp_path / "mdl"
    owner_wav = tmp_path / "owner.wav"
    with wave.open(str(owner_wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(_tone_pcm16(200.0, 0.3, rate=16000))

    rc = voiceprint.main(
        ["enroll", "--wav", str(owner_wav), "--profile", str(profile), "--model-dir", str(model_dir), "--no-download"]
    )
    assert rc == 0 and profile.is_file()
    assert load_profile(profile).shape == (2,)
    assert "Enrolled" in capsys.readouterr().out

    rc_ok = voiceprint.main(
        ["verify", "--wav", str(owner_wav), "--profile", str(profile), "--model-dir", str(model_dir), "--no-download"]
    )
    assert rc_ok == 0
    assert "ACCEPT" in capsys.readouterr().out

    # Stereo WAV is down-mixed to mono and rejected as a different speaker.
    stereo_wav = tmp_path / "stereo.wav"
    mono = np.frombuffer(_tone_pcm16(500.0, 0.3, rate=16000), dtype=np.int16)
    stereo = np.repeat(mono[:, None], 2, axis=1).reshape(-1).tobytes()
    with wave.open(str(stereo_wav), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(stereo)
    rc_bad = voiceprint.main(
        ["verify", "--wav", str(stereo_wav), "--profile", str(profile), "--model-dir", str(model_dir), "--no-download"]
    )
    assert rc_bad == 1
    assert "REJECT" in capsys.readouterr().out


# === test_voiceprint_runtime_gate.py ===
def test_runtime_gate_rejects_impostor_and_accepts_enrolled_speaker(tmp_path, monkeypatch):
    profile, _fake = _make_profile(tmp_path, monkeypatch)
    asr = MockASR("open notepad")
    cfg = AppConfig(
        vad=VADConfig(backend="energy", start_ms=60, hangover_ms=140, speech_dbfs=-30.0),
        asr=_voiceprint_asr_cfg(tmp_path, profile, gate=True),
    )
    cfg.context.runs_dir = str(tmp_path / "runs")
    rt = SkyDiveRuntime(cfg, llm=_MinimalLLM(), asr=asr, history=HistoryStore(tmp_path / "runs", session_id="vp-rt"))
    assert rt._voiceprint_verifier is None  # lazy: nothing loaded until an utterance arrives

    out_bad, events_bad = _feed_utterance(rt, 500.0)
    assert out_bad == []
    assert asr.calls == 0
    assert "vad.speech_end" in events_bad
    assert "voiceprint.rejected" in events_bad
    assert "asr.final" not in events_bad
    assert rt._voiceprint_rejected == 1 and rt._voiceprint_accepted == 0
    assert rt.status()["voiceprint_rejected"] == 1

    out_ok, events_ok = _feed_utterance(rt, 200.0)
    assert [item["text"] for item in out_ok] == ["open notepad"]
    assert asr.calls == 1
    assert "asr.final" in events_ok and "voiceprint.rejected" not in events_ok
    assert rt._voiceprint_accepted == 1 and rt._voiceprint_rejected == 1


def test_runtime_gate_off_has_zero_overhead(tmp_path, monkeypatch):
    profile, _fake = _make_profile(tmp_path, monkeypatch)
    asr = MockASR("hello")
    cfg = AppConfig(
        vad=VADConfig(backend="energy", start_ms=60, hangover_ms=140, speech_dbfs=-30.0),
        asr=_voiceprint_asr_cfg(tmp_path, profile, gate=False),
    )
    cfg.context.runs_dir = str(tmp_path / "runs-off")
    rt = SkyDiveRuntime(cfg, llm=_MinimalLLM(), asr=asr, history=HistoryStore(tmp_path / "runs-off", session_id="vp-off"))
    out, events = _feed_utterance(rt, 500.0)
    assert [item["text"] for item in out] == ["hello"]
    assert asr.calls == 1
    assert rt._voiceprint_verifier is None
    assert "voiceprint.rejected" not in events
    assert rt.status()["voiceprint_gate"] is False


def test_runtime_gate_fails_open_when_profile_missing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(voiceprint, "build_extractor", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not load model")))
    missing_profile = tmp_path / "no-profile.json"
    asr = MockASR("hello")
    cfg = AppConfig(
        vad=VADConfig(backend="energy", start_ms=60, hangover_ms=140, speech_dbfs=-30.0),
        asr=_voiceprint_asr_cfg(tmp_path, missing_profile, gate=True),
    )
    cfg.context.runs_dir = str(tmp_path / "runs-missing")
    rt = SkyDiveRuntime(
        cfg, llm=_MinimalLLM(), asr=asr, history=HistoryStore(tmp_path / "runs-missing", session_id="vp-missing")
    )
    out, events = _feed_utterance(rt, 500.0)
    assert [item["text"] for item in out] == ["hello"]
    assert asr.calls == 1
    assert "Profile not found" in capsys.readouterr().out
    assert "voiceprint.rejected" not in events


# === test_voiceprint_session_gate.py ===
def test_session_live_voice_gate_drops_impostor_and_accepts_owner(tmp_path, monkeypatch):
    profile, _fake = _make_profile(tmp_path, monkeypatch)
    asr = MockASR("Click center and type test")
    cfg = AppConfig(
        vad=VADConfig(backend="energy", start_ms=60, hangover_ms=150, speech_dbfs=-30.0),
        asr=_voiceprint_asr_cfg(tmp_path, profile, gate=True),
    )
    cfg.context.runs_dir = str(tmp_path / "runs-sess")
    cfg.agent.early_action_on_partial = False
    rt = SkyDiveRuntime(
        cfg, llm=_StubDualModeLLM(), asr=asr, history=HistoryStore(tmp_path / "runs-sess", session_id="vp-sess")
    )
    app = create_app(runtime=rt)

    with TestClient(app) as client, client.websocket_connect("/v1/session") as ws:
        ws.send_json({"type": "session.create", "data": {"mode": "drive", "displays": []}})
        _ = ws.receive_json()  # session.created
        _ = ws.receive_json()  # label
        ws.send_json({"type": "live.start", "data": {}})
        for _ in range(4):
            if ws.receive_json()["type"] == "live.state":
                break

        # 1) Impostor: 750 Hz @ 24 kHz (750 Hz @ 16 kHz) -> rejected before ASR / transcript / task
        ws.send_bytes(MEDIA_HEADER.pack(2, 1.1, 1) + _speech_pcm24k(750.0))
        ws.send_bytes(MEDIA_HEADER.pack(2, 1.4, 2) + _silence_pcm24k())
        rejected = 0
        for _ in range(25):
            ev = ws.receive_json()
            if ev["type"] == "voiceprint.rejected":
                rejected += 1
                assert ev["data"]["similarity"] < ev["data"]["threshold"]
                break
            if ev["type"] == "live.transcript" and ev["data"].get("final"):
                raise AssertionError("impostor speech must never produce a transcript")
        assert rejected == 1
        assert asr.calls == 0

        # 2) Enrolled speaker: 220 Hz @ 24 kHz (same 220 Hz @ 16 kHz) -> passes gate, ASR + task run
        ws.send_bytes(MEDIA_HEADER.pack(2, 2.1, 3) + _speech_pcm24k(220.0))
        ws.send_bytes(MEDIA_HEADER.pack(2, 2.4, 4) + _silence_pcm24k(0.4))
        seen_transcript: str | None = None
        rejected_after_owner = False
        for _ in range(80):
            ev = ws.receive_json()
            etype = ev["type"]
            if etype == "live.transcript" and ev["data"].get("final"):
                seen_transcript = ev["data"]["text"]
            elif etype == "voiceprint.rejected":
                rejected_after_owner = True
            elif etype == "computer.commands":
                for c in ev["data"]["cmds"]:
                    ws.send_json(
                        {
                            "type": "computer.command.results",
                            "data": {"results": [{"cmd_id": c["cmd_id"], "ok": True, "at": 3.0}]},
                        }
                    )
            elif etype == "task.updated" and ev["data"].get("state") == "done":
                break
        assert seen_transcript == "Click center and type test"
        assert rejected_after_owner is False
        assert asr.calls == 1


def test_session_partial_asr_gate_blocks_impostor_before_transcribe(tmp_path, monkeypatch):
    profile, _fake = _make_profile(tmp_path, monkeypatch)
    asr = MockASR("early action")
    cfg = AppConfig(
        vad=VADConfig(backend="energy", start_ms=60, hangover_ms=140, speech_dbfs=-30.0),
        asr=_voiceprint_asr_cfg(tmp_path, profile, gate=True),
    )
    cfg.context.runs_dir = str(tmp_path / "runs-partial")
    rt = SkyDiveRuntime(
        cfg, llm=_MinimalLLM(), asr=asr, history=HistoryStore(tmp_path / "runs-partial", session_id="vp-partial")
    )

    class _NullWS:
        async def send_text(self, _payload: str) -> None:
            return None

    session = SkydiveAppSession(_NullWS(), rt)

    async def _run() -> int:
        session.runtime.vad._in_speech = True  # simulate a mid-utterance partial
        session._utterance_gen = 1
        session._spawn_partial_asr_job(_tone_pcm16(500.0, 0.3), 1)
        task = session._partial_asr_task
        assert task is not None
        await asyncio.wait_for(task, timeout=5)
        return asr.calls

    assert asyncio.run(_run()) == 0
    assert session.runtime._voiceprint_rejected >= 1


# === test_voiceprint_config_endpoint.py ===
def test_config_endpoint_exposes_and_updates_voiceprint_gate(tmp_path):
    cfg = AppConfig(vad=VADConfig(backend="energy"), asr=ASRConfig(mode="mock"))
    cfg.context.runs_dir = str(tmp_path)
    rt = SkyDiveRuntime(
        cfg, llm=_MinimalLLM(), asr=MockASR("hi"), history=HistoryStore(tmp_path, session_id="vp-cfg")
    )
    app = create_app(runtime=rt)
    with TestClient(app) as client:
        v0 = client.get("/v1/config").json()["voiceprint"]
        assert v0 == {"gate": False, "profile": "", "threshold": 0.5, "model_dir": ""}

        r1 = client.post(
            "/v1/config",
            json={"voiceprint": {"gate": True, "profile": "p.json", "threshold": 0.75, "model_dir": "m"}},
        )
        assert r1.status_code == 200
        assert r1.json()["voiceprint"] == {"gate": True, "profile": "p.json", "threshold": 0.75, "model_dir": "m"}
        assert rt.cfg.asr.voiceprint_gate is True

        r2 = client.post("/v1/config", json={"voiceprint_gate": False, "voiceprint_threshold": 9})
        v2 = r2.json()["voiceprint"]
        assert v2["gate"] is False
        assert v2["threshold"] == 1.0  # clamped to [0, 1]
        assert rt.cfg.asr.voiceprint_gate is False
