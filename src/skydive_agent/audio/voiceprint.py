"""Optional local CAM++ speaker verification gate (sherpa-onnx) for group-room voice isolation.

The gate compares every VAD-finalized utterance against a locally enrolled speaker embedding and
drops audio from anyone else. Everything is lazy-loaded: importing this module never touches ONNX
runtime or the network, and a missing profile/model fails OPEN (warn once + allow audio) so the
main voice pipeline is never blocked.

CLI (standard-library ``wave`` reader, 16-bit PCM WAV):
    python -m skydive_agent.audio.voiceprint enroll --wav my_voice.wav [--profile PATH]
    python -m skydive_agent.audio.voiceprint verify --wav test.wav [--profile PATH] [--threshold 0.5]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.request
import wave
from pathlib import Path
from typing import Any

import numpy as np

CAMPP_PLUS_MODEL_FILE = "3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx"
_CAMPP_PLUS_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
    "speaker-recongition-models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx"
)
_CAMPP_PLUS_URLS = (_CAMPP_PLUS_URL,)
_PROFILE_FILENAME = "profile.json"
DEFAULT_SAMPLE_RATE = 16000
DEFAULT_THRESHOLD = 0.5


def default_voiceprint_dir() -> Path:
    """Default asset dir, mirroring `asr.default_local_asr_dir` root conventions."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Skydive-Agent" / "voiceprint"
    if sys.platform == "win32":
        local_appdata = os.environ.get("LOCALAPPDATA")
        base = Path(local_appdata) if local_appdata else (Path.home() / "AppData" / "Local")
        return base / "MiniSkydive" / "voiceprint"
    return Path.home() / ".cache" / "skydive-agent" / "voiceprint"


def default_voiceprint_profile() -> Path:
    return default_voiceprint_dir() / _PROFILE_FILENAME


def resolve_voiceprint_dir(configured: str = "") -> Path:
    """Resolve the voiceprint asset dir (configured > SKYDIVE_VOICEPRINT_MODEL_DIR > default)."""
    if configured:
        return Path(configured).expanduser()
    if env_dir := os.environ.get("SKYDIVE_VOICEPRINT_MODEL_DIR"):
        return Path(env_dir).expanduser()
    return default_voiceprint_dir()


def ensure_campplus_model(model_dir: Path | str | None = None, *, auto_download: bool = True) -> Path:
    """Ensure the CAM++ ONNX model exists locally, downloading it on first run if allowed."""
    folder = resolve_voiceprint_dir(str(model_dir) if model_dir else "")
    folder.mkdir(parents=True, exist_ok=True)
    dst = folder / CAMPP_PLUS_MODEL_FILE
    if dst.is_file() and dst.stat().st_size > 0:
        return dst
    if not auto_download:
        raise FileNotFoundError(
            f"CAM++ speaker model not found at {dst}. Run the voiceprint `enroll` CLI with network access "
            "or place the ONNX file there manually."
        )
    last_err: Exception | None = None
    tmp = folder / f".{CAMPP_PLUS_MODEL_FILE}.part"
    for url in _CAMPP_PLUS_URLS:
        try:
            print(f"[VOICEPRINT] Downloading CAM++ speaker model -> {dst} ...", flush=True)
            req = urllib.request.Request(url, headers={"User-Agent": "MiniSkydive/0.2"})
            with urllib.request.urlopen(req, timeout=20) as resp, tmp.open("wb") as out:
                while chunk := resp.read(256 * 1024):
                    out.write(chunk)
            if tmp.stat().st_size == 0:
                raise RuntimeError("downloaded model file is empty")
            tmp.replace(dst)
            last_err = None
            return dst
        except Exception as exc:
            last_err = exc
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    raise RuntimeError(f"Failed to download CAM++ speaker model ({CAMPP_PLUS_MODEL_FILE}): {last_err}") from last_err


def pcm16_to_samples(pcm16: bytes) -> np.ndarray:
    """Convert mono PCM16 bytes to float32 samples in [-1, 1)."""
    if len(pcm16) % 2:
        pcm16 = pcm16[: len(pcm16) - 1]
    return np.frombuffer(pcm16, dtype=np.int16).astype(np.float32) / 32768.0


def l2_normalize(vector: Any) -> np.ndarray:
    arr = np.asarray(vector, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(arr)) if arr.size else 0.0
    if norm > 0.0 and np.isfinite(norm):
        arr = arr / norm
    return arr.astype(np.float32, copy=False)


def cosine_similarity(a: Any, b: Any) -> float:
    """Cosine similarity of two embeddings (L2-normalized defensively)."""
    va = l2_normalize(a)
    vb = l2_normalize(b)
    if va.size == 0 or vb.size == 0 or va.shape != vb.shape:
        return 0.0
    sim = float(np.dot(va, vb))
    if not np.isfinite(sim):
        return 0.0
    return max(-1.0, min(1.0, sim))


def compute_embedding(extractor: Any, pcm16: bytes, sample_rate: int) -> np.ndarray:
    """Run sherpa-onnx SpeakerEmbeddingExtractor and return an L2-normalized embedding."""
    if sample_rate <= 0:
        raise ValueError(f"invalid sample_rate: {sample_rate}")
    samples = pcm16_to_samples(pcm16)
    if samples.size == 0:
        raise ValueError("empty audio")
    stream = extractor.create_stream()
    stream.accept_waveform(int(sample_rate), samples)
    raw = extractor.compute(stream)
    emb = l2_normalize(raw)
    if emb.size == 0:
        raise ValueError("extractor returned an empty embedding")
    return emb


def save_profile(
    profile_path: Path | str,
    embedding: Any,
    *,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
) -> Path:
    """Persist a registered speaker embedding (JSON by default; `.npy` when the path ends with .npy)."""
    path = Path(profile_path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    emb = l2_normalize(embedding)
    if emb.size == 0 or not np.all(np.isfinite(emb)):
        raise ValueError("cannot save an empty or non-finite voiceprint embedding")
    if path.suffix.lower() == ".npy":
        np.save(path, emb)
        return path
    payload = {
        "version": 1,
        "model": CAMPP_PLUS_MODEL_FILE,
        "sample_rate": int(sample_rate),
        "dim": int(emb.size),
        "embedding": [float(x) for x in emb.tolist()],
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def load_profile(profile_path: Path | str) -> np.ndarray:
    """Load a registered speaker embedding and return it L2-normalized."""
    path = Path(profile_path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"voiceprint profile not found: {path}")
    if path.suffix.lower() == ".npy":
        raw = np.load(path, allow_pickle=False)
    else:
        data = json.loads(path.read_text(encoding="utf-8"))
        raw = data.get("embedding") if isinstance(data, dict) else data
        if not isinstance(raw, list) or not raw:
            raise ValueError(f"invalid voiceprint profile format: {path}")
    arr = np.asarray(raw, dtype=np.float32).reshape(-1)
    if arr.size == 0 or not np.all(np.isfinite(arr)):
        raise ValueError(f"invalid voiceprint embedding in {path}")
    return l2_normalize(arr)


def build_extractor(model_dir: Path | str | None = None, *, auto_download: bool = True) -> Any:
    """Create a sherpa-onnx SpeakerEmbeddingExtractor (lazy import; may download the model)."""
    try:
        import sherpa_onnx
    except ImportError as exc:
        raise RuntimeError(
            "Voiceprint gate requires `sherpa-onnx` (install with `pip install sherpa-onnx`)."
        ) from exc
    model_path = ensure_campplus_model(model_dir, auto_download=auto_download)
    cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(model_path), num_threads=1)
    return sherpa_onnx.SpeakerEmbeddingExtractor(cfg)


def enroll(
    pcm16: bytes,
    sample_rate: int,
    profile_path: Path | str,
    model_dir: Path | str | None = None,
    *,
    extractor: Any | None = None,
    auto_download: bool = True,
) -> Path:
    """Compute the speaker embedding for registered audio and save it to `profile_path`."""
    ext = extractor if extractor is not None else build_extractor(model_dir, auto_download=auto_download)
    embedding = compute_embedding(ext, pcm16, sample_rate)
    return save_profile(profile_path, embedding, sample_rate=sample_rate)


class VoiceprintVerifier:
    """Speaker verification gate backed by an enrolled CAM++ embedding profile.

    Lazy: the profile is read and the ONNX model loaded only on the first `verify()` call.
    Fail-open: missing profile / missing model / inference errors warn once (per kind) and
    return `(True, 0.0)` so audio is never blocked by a misconfigured optional feature.
    """

    def __init__(
        self,
        profile_path: Path | str | None = None,
        *,
        model_dir: Path | str | None = None,
        threshold: float = DEFAULT_THRESHOLD,
        auto_download: bool = True,
    ) -> None:
        self.profile_path = Path(profile_path).expanduser() if profile_path else default_voiceprint_profile()
        self.model_dir = Path(model_dir).expanduser() if model_dir else None
        self.threshold = float(threshold)
        self.auto_download = bool(auto_download)
        self.last_similarity: float = 0.0
        self._extractor: Any | None = None
        self._extractor_failed: bool = False
        self._embedding: np.ndarray | None = None
        self._warned: set[str] = set()
        self._load_lock = threading.Lock()
        self._infer_lock = threading.Lock()

    def _warn_once(self, key: str, message: str) -> None:
        if key in self._warned:
            return
        self._warned.add(key)
        print(message, flush=True)

    def _ensure_profile(self) -> np.ndarray | None:
        if self._embedding is not None:
            return self._embedding
        with self._load_lock:
            if self._embedding is not None:
                return self._embedding
            try:
                self._embedding = load_profile(self.profile_path)
                return self._embedding
            except FileNotFoundError:
                self._warn_once(
                    "profile_missing",
                    f"[VOICEPRINT] Profile not found at {self.profile_path}; "
                    "voiceprint gate allows audio until a speaker is enrolled.",
                )
            except Exception as exc:
                self._warn_once(
                    "profile_invalid",
                    f"[VOICEPRINT] Invalid profile at {self.profile_path} ({exc}); voiceprint gate allows audio.",
                )
            return None

    def _ensure_extractor(self) -> Any | None:
        if self._extractor is not None:
            return self._extractor
        if self._extractor_failed:
            return None
        with self._load_lock:
            if self._extractor is not None:
                return self._extractor
            if self._extractor_failed:
                return None
            try:
                self._extractor = build_extractor(self.model_dir, auto_download=self.auto_download)
            except Exception as exc:
                self._extractor_failed = True
                self._warn_once(
                    "extractor_failed",
                    f"[VOICEPRINT] CAM++ model unavailable ({exc}); voiceprint gate disabled (allowing audio).",
                )
                return None
            return self._extractor

    @property
    def ready(self) -> bool:
        """Best-effort readiness check (loads profile/model lazily on first call)."""
        return self._ensure_profile() is not None and self._ensure_extractor() is not None

    def verify(self, pcm16: bytes, sample_rate: int, threshold: float | None = None) -> tuple[bool, float]:
        """Verify PCM16 mono audio against the enrolled embedding -> `(passed, similarity)`."""
        thr = self.threshold if threshold is None else float(threshold)
        profile = self._ensure_profile()
        if profile is None:
            return True, 0.0
        extractor = self._ensure_extractor()
        if extractor is None:
            return True, 0.0
        if not pcm16 or len(pcm16) < 2:
            self.last_similarity = 0.0
            return False, 0.0
        try:
            with self._infer_lock:
                embedding = compute_embedding(extractor, pcm16, sample_rate)
            sim = cosine_similarity(embedding, profile)
        except Exception as exc:
            self._warn_once(
                "verify_failed",
                f"[VOICEPRINT] Speaker verification failed ({exc}); allowing audio.",
            )
            return True, 0.0
        self.last_similarity = float(sim)
        return bool(sim >= thr), float(sim)


def _read_wav_pcm16(path_value: str | Path) -> tuple[bytes, int]:
    """Read a 16-bit PCM WAV via the standard library; down-mix multi-channel to mono."""
    path = Path(path_value).expanduser()
    with wave.open(str(path), "rb") as w:
        channels = w.getnchannels()
        width = w.getsampwidth()
        rate = int(w.getframerate())
        frames = w.readframes(w.getnframes())
    if width != 2:
        raise ValueError(f"only 16-bit PCM WAV is supported (got sampwidth={width})")
    if channels <= 0:
        raise ValueError("invalid WAV channel count")
    if channels > 1:
        arr = np.frombuffer(frames, dtype=np.int16).reshape(-1, channels).astype(np.float32).mean(axis=1)
        frames = arr.astype(np.int16).tobytes()
    return frames, rate


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m skydive_agent.audio.voiceprint",
        description="Enroll or test a local CAM++ speaker voiceprint profile.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("enroll", "Register a speaker embedding from a WAV file"),
        ("verify", "Compare a WAV file against an enrolled voiceprint profile"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--wav", required=True, help="Path to a 16-bit PCM WAV file")
        p.add_argument("--profile", default="", help="Voiceprint profile path (default: user data dir)")
        p.add_argument("--model-dir", default="", help="CAM++ model directory (default: user data dir)")
        p.add_argument("--no-download", action="store_true", help="Never download the CAM++ model")
        if name == "verify":
            p.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD, help="Cosine similarity threshold")

    args = parser.parse_args(argv)
    profile = Path(args.profile).expanduser() if args.profile else default_voiceprint_profile()
    model_dir = args.model_dir or None
    pcm, rate = _read_wav_pcm16(args.wav)
    if args.command == "enroll":
        out = enroll(pcm, rate, profile, model_dir, auto_download=not args.no_download)
        emb = load_profile(out)
        duration = len(pcm) / 2.0 / max(1, rate)
        print(f"[VOICEPRINT] Enrolled {args.wav} ({duration:.2f}s @ {rate}Hz) -> {out} (dim={emb.size})")
        return 0
    verifier = VoiceprintVerifier(
        profile,
        model_dir=model_dir,
        threshold=args.threshold,
        auto_download=not args.no_download,
    )
    ok, sim = verifier.verify(pcm, rate, args.threshold)
    print(f"[VOICEPRINT] similarity={sim:.4f} threshold={args.threshold:.2f} -> {'ACCEPT' if ok else 'REJECT'}")
    return 0 if ok else 1


if __name__ == "__main__":  # pragma: no cover - manual CLI entry point
    raise SystemExit(main())
