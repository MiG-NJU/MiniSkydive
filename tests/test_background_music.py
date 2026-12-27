"""Background music must not be transcribed into commands by the built-in ASR."""
import asyncio
from types import SimpleNamespace

import pytest

from skydive_agent.audio.asr import LocalSenseVoiceASR
from skydive_agent.config import ASRConfig


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (SimpleNamespace(text="The.", event="<|BGM|>"), ""),
        (SimpleNamespace(text="换一首歌。", event="<|Speech|>"), "换一首歌。"),
        (SimpleNamespace(text="换一首歌。"), "换一首歌。"),  # sherpa-onnx builds without event tags
    ],
)
def test_music_segments_are_dropped(result, expected) -> None:
    asr = LocalSenseVoiceASR(ASRConfig(), auto_download=False)
    asr._recognizer = SimpleNamespace(
        create_stream=lambda: SimpleNamespace(accept_waveform=lambda rate, samples: None, result=result),
        decode_stream=lambda stream: None,
    )
    assert asyncio.run(asr.transcribe(b"\0" * 3200, 16000)).text == expected
