"""7x24 streaming VAD (Silero ONNX + Energy fallback), Qwen3-ASR-1.7B server/clients, and mic capture."""
from .asr import ASREvent, FastASR, HttpFastASR, MockASR, WebSocketStreamingASR, make_asr, pcm_to_wav
from .asr_server import ASRServerConfig, Qwen3ASRBackend, create_asr_app, create_asr_backend
from .mic import iter_microphone_pcm16, iter_wav_pcm16, list_input_devices, run_voice_client
from .vad import EnergyVAD, SileroVAD, StreamingVAD, VADEvent, make_vad, rms_dbfs
from .voiceprint import (
    VoiceprintVerifier,
    cosine_similarity,
    default_voiceprint_dir,
    default_voiceprint_profile,
    enroll,
    load_profile,
    save_profile,
)

__all__ = [
    "ASREvent",
    "ASRServerConfig",
    "EnergyVAD",
    "FastASR",
    "HttpFastASR",
    "MockASR",
    "Qwen3ASRBackend",
    "SileroVAD",
    "StreamingVAD",
    "VADEvent",
    "VoiceprintVerifier",
    "WebSocketStreamingASR",
    "cosine_similarity",
    "create_asr_app",
    "create_asr_backend",
    "default_voiceprint_dir",
    "default_voiceprint_profile",
    "enroll",
    "iter_microphone_pcm16",
    "iter_wav_pcm16",
    "list_input_devices",
    "load_profile",
    "make_asr",
    "make_vad",
    "pcm_to_wav",
    "rms_dbfs",
    "run_voice_client",
    "save_profile",
]
