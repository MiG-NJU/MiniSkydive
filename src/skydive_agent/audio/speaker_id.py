"""Enrolled-speaker gate: keep only the owner's voice ("speaker verification").

Only the *identity* of the speaker is checked (is this the enrolled "me" voice?)
- not the content. Utterances that do not resemble the enrolled profile are
dropped before they reach ASR / the agent, so roommates talking next to the
user cannot drive the desktop agent.

Models: 3D-Speaker CAM++ (Chinese-optimised, ~28 MB ONNX, CPU only) through
sherpa_onnx's SpeakerEmbeddingExtractor / SpeakerEmbeddingManager. Both are
already dependencies of skydive-agent (sherpa-onnx ships the built-in ASR),
so this adds no new package.

The profile is a list of 192-d embeddings saved as JSON under the user data
dir; no raw audio is persisted.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from ..config import SpeakerConfig, _default_user_data_dir

# Available speaker-verification models (3D-Speaker / sherpa-onnx, CPU ONNX).
# `eres2netv2` is the default: the ERes2NetV2 paper targets *short* utterances
# (VoxCeleb1-O EER 0.98% @ 3 s, 1.48% @ 2 s), which is the relevant case here —
# the gate sees one short spoken command at a time.
SPEAKER_MODEL_CHOICES: dict[str, str] = {
    "eres2netv2": "3dspeaker_speech_eres2netv2_sv_zh-cn_16k-common.onnx",
    "campplus": "3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx",
}
DEFAULT_SPEAKER_MODEL = "eres2netv2"
# Back-compat alias kept for callers / tests that still reference the filename.
SPEAKER_MODEL_FILENAME = SPEAKER_MODEL_CHOICES["campplus"]
_MODEL_MIRROR_BASES = (
    "https://hf-mirror.com/csukuangfj/speaker-embedding-models/resolve/main/",
    "https://huggingface.co/csukuangfj/speaker-embedding-models/resolve/main/",
)


def speaker_model_filename(choice: str = DEFAULT_SPEAKER_MODEL) -> str:
    """Map a model choice id (or a literal filename / path) to an ONNX filename."""
    c = (choice or "").strip()
    if c in SPEAKER_MODEL_CHOICES:
        return SPEAKER_MODEL_CHOICES[c]
    if c.endswith(".onnx"):
        return Path(c).name
    return SPEAKER_MODEL_CHOICES[DEFAULT_SPEAKER_MODEL]


def speaker_model_key(choice: str = DEFAULT_SPEAKER_MODEL) -> str:
    """Normalise any accepted ``model`` value to one of SPEAKER_MODEL_CHOICES ids."""
    fn = speaker_model_filename(choice)
    for k, v in SPEAKER_MODEL_CHOICES.items():
        if v == fn:
            return k
    return fn


def _mirrors_for(filename: str) -> tuple[str, ...]:
    return tuple(base + filename for base in _MODEL_MIRROR_BASES)


def default_speaker_model_dir() -> Path:
    return _default_user_data_dir() / "models" / "speaker"


def default_profile_path() -> Path:
    return _default_user_data_dir() / "speaker_profiles.json"


def resolve_speaker_model(configured: str = "", choice: str = DEFAULT_SPEAKER_MODEL) -> Path:
    """Locate a speaker ONNX model (explicit path -> bundled -> user data dir)."""
    filename = speaker_model_filename(choice)
    candidates: list[Path] = []
    if configured:
        p = Path(configured).expanduser()
        candidates.append(p if p.suffix == ".onnx" else p / filename)
    if env := os.environ.get("SKYDIVE_SPEAKER_MODEL"):
        candidates.append(Path(env).expanduser())
    try:
        candidates.append(Path.cwd() / "models" / "speaker" / filename)
    except OSError:
        pass
    here = Path(__file__).resolve()
    for parent in here.parents:
        cand = parent / "models" / "speaker" / filename
        if cand not in candidates:
            candidates.append(cand)
    candidates.append(default_speaker_model_dir() / filename)
    for c in candidates:
        if c.is_file() and c.stat().st_size > 0:
            return c
    return candidates[-1]


def ensure_speaker_model(model_dir: Path | None = None, choice: str = DEFAULT_SPEAKER_MODEL) -> Path:
    """Download the selected speaker model on first use if it is missing."""
    model_dir = model_dir or default_speaker_model_dir()
    model_dir.mkdir(parents=True, exist_ok=True)
    filename = speaker_model_filename(choice)
    dst = model_dir / filename
    if dst.is_file() and dst.stat().st_size > 0:
        return dst
    last_err: Exception | None = None
    for url in _mirrors_for(filename):
        tmp = dst.with_suffix(".onnx.part")
        try:
            print(f"[SPEAKER] Downloading {filename} -> {dst} ...", flush=True)
            req = urllib.request.Request(url, headers={"User-Agent": "MiniSkydive/0.2"})
            with urllib.request.urlopen(req, timeout=30) as resp, tmp.open("wb") as out:
                while chunk := resp.read(256 * 1024):
                    out.write(chunk)
            tmp.replace(dst)
            last_err = None
            break
        except Exception as exc:  # network errors, 404 from mirror, ...
            last_err = exc
            tmp.unlink(missing_ok=True)
    if last_err is not None:
        raise RuntimeError(
            f"Failed to download speaker model {filename}: {last_err}. "
            f"Place it into {model_dir} manually."
        ) from last_err
    return dst


@dataclass
class VerifyResult:
    ok: bool
    score: float = 0.0
    reason: str = ""  # "match" | "mismatch" | "no_profile" | "too_short" | "no_model" | "error"
    elapsed_ms: float = 0.0
    extra: dict[str, float] = field(default_factory=dict)


class SpeakerGate:
    """Speaker verification: decides whether an utterance belongs to the owner.

    ``verify`` never raises; any failure degrades to ``ok=False`` with a reason
    so the caller can apply its own fallback policy (default: drop).
    """

    def __init__(self, cfg: SpeakerConfig):
        self._cfg = cfg
        self._lock = threading.Lock()
        self._extractor = None
        self._manager = None
        self._loaded_model = ""  # filename of the currently loaded ONNX model
        self._profile_embeddings: list[list[float]] = []
        self._centroid: np.ndarray | None = None
        self._dirty_profile = True

    @property
    def cfg(self) -> SpeakerConfig:
        return self._cfg

    @cfg.setter
    def cfg(self, value: SpeakerConfig) -> None:
        """Replace the config; switch models lazily when the choice changed."""
        old_choice = speaker_model_filename(getattr(self._cfg, "model", None) or DEFAULT_SPEAKER_MODEL)
        new_choice = speaker_model_filename(getattr(value, "model", None) or DEFAULT_SPEAKER_MODEL)
        self._cfg = value
        if old_choice != new_choice:
            with self._lock:
                self._extractor = None
                self._manager = None
                self._loaded_model = ""
                self._profile_embeddings = []
                self._centroid = None
                self._dirty_profile = True

    # ------------------------------------------------------------------ model
    def _ensure_loaded(self) -> None:
        import sherpa_onnx

        choice = getattr(self.cfg, "model", None) or DEFAULT_SPEAKER_MODEL
        filename = speaker_model_filename(choice)
        if self._extractor is not None and self._loaded_model == filename:
            return
        if self._extractor is not None and self._loaded_model != filename:
            # Model changed at runtime: drop the old extractor/manager; the
            # profile is re-embedded from the raw audio? No - the stored
            # embeddings belong to the old model and are incompatible, so the
            # user must re-enroll. Mark the profile empty for this model.
            print(
                f"[SPEAKER] switching model {self._loaded_model} -> {filename}: "
                "stored embeddings are model-specific, re-enrollment required",
                flush=True,
            )
            self._extractor = None
            self._manager = None
            self._profile_embeddings = []
            self._centroid = None
            self._dirty_profile = True

        model_path = resolve_speaker_model(self.cfg.model_dir, choice)
        if not model_path.is_file() or model_path.stat().st_size == 0:
            model_path = ensure_speaker_model(
                Path(self.cfg.model_dir).expanduser() if self.cfg.model_dir else None,
                choice,
            )
        t0 = time.perf_counter()
        opts = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=str(model_path),
            num_threads=max(1, min(2, os.cpu_count() or 2)),
            provider="cpu",
            debug=False,
        )
        self._extractor = sherpa_onnx.SpeakerEmbeddingExtractor(opts)
        self._manager = sherpa_onnx.SpeakerEmbeddingManager(self._extractor.dim)
        self._loaded_model = filename
        self._dirty_profile = True
        print(
            f"[SPEAKER] Loaded {filename} in {(time.perf_counter() - t0) * 1000:.0f}ms "
            f"(dim={self._extractor.dim}, {model_path})",
            flush=True,
        )

    # --------------------------------------------------------------- profile
    def _load_profile_locked(self) -> list[list[float]]:
        """Read saved embeddings for the configured profile name.

        Profile file format (JSON):
        {"profiles": {"me": {"embeddings": [[...], ...], "updated_at": 0.0}}}
        """
        path = Path(self.cfg.profile_path).expanduser() if self.cfg.profile_path else default_profile_path()
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return []
        profiles = payload.get("profiles") if isinstance(payload, dict) else None
        if not isinstance(profiles, dict):
            return []
        entry = profiles.get(self.cfg.profile)
        if not isinstance(entry, dict):
            return []
        # Embeddings are model-specific (dimension/space differ). A profile
        # enrolled with CAM++ is NOT valid for ERes2NetV2, so require the
        # stored model id to match the configured one.
        stored_model = str(entry.get("model") or "")
        want_model = speaker_model_filename(getattr(self.cfg, "model", None) or DEFAULT_SPEAKER_MODEL)
        if stored_model and stored_model != want_model:
            print(
                f"[SPEAKER] profile {self.cfg.profile!r} was enrolled with {stored_model}, "
                f"current model is {want_model}: re-enrollment required",
                flush=True,
            )
            return []
        embs = entry.get("embeddings")
        if not isinstance(embs, list):
            return []
        out: list[list[float]] = []
        for e in embs:
            if isinstance(e, list) and e and all(isinstance(v, (int, float)) for v in e):
                out.append([float(v) for v in e])
        return out

    def _load_profile(self) -> None:
        """Reload embeddings into the sherpa manager (called lazily)."""
        if not self._dirty_profile:
            return
        self._ensure_loaded()
        assert self._manager is not None
        # Rebuild manager from scratch so removed/changed profiles take effect.
        import sherpa_onnx

        dim = self._extractor.dim
        self._manager = sherpa_onnx.SpeakerEmbeddingManager(dim)
        self._profile_embeddings = self._load_profile_locked()
        if not self._profile_embeddings:
            self._dirty_profile = False
            self._centroid = None
            return
        # Average all enrollment samples into one voiceprint; keep individual
        # samples only for diagnostics. One centroid is what verify() scores.
        centroid = np.mean(np.asarray(self._profile_embeddings, dtype=np.float32), axis=0)
        centroid = centroid / (np.linalg.norm(centroid) + 1e-9)
        self._centroid = centroid
        accepted = self._manager.add(self.cfg.profile, centroid.astype(np.float32).tolist())
        if not accepted:
            print(f"[SPEAKER] WARNING: manager rejected profile {self.cfg.profile!r}", flush=True)
        self._dirty_profile = False

    def reload(self) -> None:
        with self._lock:
            self._dirty_profile = True

    @property
    def has_profile(self) -> bool:
        try:
            with self._lock:
                self._load_profile()
                return bool(self._profile_embeddings) and self._manager is not None and (
                    self.cfg.profile in (self._manager.all_speakers or [])
                )
        except Exception:
            return False

    # ------------------------------------------------------------- embedding
    def _embed_locked(self, pcm16k: bytes) -> np.ndarray:
        self._ensure_loaded()
        assert self._extractor is not None
        samples = np.frombuffer(pcm16k, dtype=np.int16).astype(np.float32) / 32768.0
        stream = self._extractor.create_stream()
        stream.accept_waveform(16000, samples)
        emb = np.asarray(self._extractor.compute(stream), dtype=np.float32)
        if emb.size == 0:
            raise RuntimeError("empty speaker embedding")
        norm = float(np.linalg.norm(emb))
        if norm > 0:
            emb = emb / norm
        return emb

    def embed(self, pcm16k: bytes) -> list[float]:
        with self._lock:
            return [float(v) for v in self._embed_locked(pcm16k)]

    # ----------------------------------------------------------------- enroll
    def enroll(self, pcm_chunks: list[bytes]) -> dict[str, float]:
        """Add enrollment samples (16 kHz mono PCM16) to the configured profile.

        Returns {"samples": n, "duration_ms": total}. Raises on unusable audio.
        """
        if not pcm_chunks:
            raise ValueError("no audio provided for enrollment")
        min_bytes = int(self.cfg.min_enroll_ms) * 32  # 16k * 2 bytes / 1000ms = 32 bytes/ms
        total_bytes = sum(len(c) for c in pcm_chunks if len(c) >= 2)
        if total_bytes < min_bytes:
            raise ValueError(
                f"enrollment audio too short: {total_bytes / 32:.0f} ms < {self.cfg.min_enroll_ms} ms"
            )
        new_embs: list[list[float]] = []
        for chunk in pcm_chunks:
            if len(chunk) < 320:
                continue
            try:
                with self._lock:
                    new_embs.append([float(v) for v in self._embed_locked(chunk)])
            except Exception as exc:
                print(f"[SPEAKER] skip enrollment chunk: {exc}", flush=True)
        if not new_embs:
            raise ValueError("no usable enrollment audio (all chunks failed embedding)")
        with self._lock:
            existing = self._load_profile_locked()
            # Cap the number of stored samples so the profile cannot grow forever.
            kept = (existing + new_embs)[-max(1, int(self.cfg.max_enroll_samples)):]
            path = Path(self.cfg.profile_path).expanduser() if self.cfg.profile_path else default_profile_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            profiles = payload.get("profiles")
            if not isinstance(profiles, dict):
                profiles = {}
            profiles[self.cfg.profile] = {
                "embeddings": kept,
                "updated_at": time.time(),
                "sample_count": len(kept),
                "model": speaker_model_filename(
                    getattr(self.cfg, "model", None) or DEFAULT_SPEAKER_MODEL
                ),
            }
            payload["profiles"] = profiles
            tmp = path.with_suffix(".json.part")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            tmp.replace(path)
            self._dirty_profile = True
        return {"samples": len(new_embs), "duration_ms": total_bytes / 32.0, "total_samples": len(kept)}

    def clear_profile(self) -> None:
        path = Path(self.cfg.profile_path).expanduser() if self.cfg.profile_path else default_profile_path()
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and isinstance(payload.get("profiles"), dict):
                payload["profiles"].pop(self.cfg.profile, None)
                tmp = path.with_suffix(".json.part")
                tmp.write_text(json.dumps(payload), encoding="utf-8")
                tmp.replace(path)
        except Exception:
            pass
        with self._lock:
            self._dirty_profile = True

    # ----------------------------------------------------------------- verify
    def verify(self, pcm16k: bytes) -> VerifyResult:
        """Decide whether ``pcm16k`` is the enrolled speaker.

        Never raises. ``ok=False`` means the utterance should be dropped.
        """
        t0 = time.perf_counter()
        try:
            if not self.cfg.enabled:
                return VerifyResult(ok=True, reason="disabled")
            dur_ms = len(pcm16k) / 32.0
            if dur_ms < self.cfg.min_speech_ms:
                return VerifyResult(ok=False, reason="too_short", elapsed_ms=(time.perf_counter() - t0) * 1000.0)
            with self._lock:
                self._load_profile()
                if self._manager is None or self._centroid is None:
                    return VerifyResult(
                        ok=False, reason="no_profile", elapsed_ms=(time.perf_counter() - t0) * 1000.0
                    )
                emb = self._embed_locked(pcm16k)
                # SpeakerEmbeddingManager.verify only returns a bool; we want the
                # actual similarity so threshold tuning is observable. The stored
                # centroid and our query embedding are both L2-normalised, so the
                # dot product is the cosine similarity.
                centroid = self._centroid
                if centroid is None:
                    return VerifyResult(
                        ok=False, reason="no_profile", elapsed_ms=(time.perf_counter() - t0) * 1000.0
                    )
                score = float(np.dot(emb, centroid))
            elapsed = (time.perf_counter() - t0) * 1000.0
            ok = score >= float(self.cfg.threshold)
            return VerifyResult(
                ok=ok,
                score=score,
                reason="match" if ok else "mismatch",
                elapsed_ms=elapsed,
            )
        except Exception as exc:
            return VerifyResult(
                ok=False,
                reason=f"error: {exc}",
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            )

    def verify_policy(self, pcm16k: bytes) -> VerifyResult:
        """Apply ``know_who``: on uncertainty use the configured fallback."""
        res = self.verify(pcm16k)
        if res.reason == "too_short":
            if self.cfg.unknown_policy == "accept":
                return VerifyResult(ok=True, score=res.score, reason="too_short_accept", elapsed_ms=res.elapsed_ms)
            return VerifyResult(ok=False, score=res.score, reason="too_short", elapsed_ms=res.elapsed_ms)
        if res.reason in ("no_profile", "no_model") or res.reason.startswith("error"):
            if self.cfg.fallback_accept:
                return VerifyResult(ok=True, score=res.score, reason=res.reason + "_fallback_accept", elapsed_ms=res.elapsed_ms)
        return res
