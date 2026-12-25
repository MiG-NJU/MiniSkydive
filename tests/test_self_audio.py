"""Sound played by the computer is removed from the microphone; the user's voice is kept."""
import numpy as np
import pytest

from skydive_agent.audio.self_audio import RATE, SelfAudioCanceller


def _speechlike(seconds: float, seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    n = int(seconds * RATE)
    knots = np.arange(n // 1600 + 2) * 1600
    envelope = np.interp(np.arange(n), knots, rng.uniform(0, 1, len(knots)) ** 2)
    return np.convolve(rng.standard_normal(n), np.ones(4) / 4, "same") * envelope * 0.2


def _pcm(x: np.ndarray) -> bytes:
    return (np.clip(x, -1, 1) * 32767).astype(np.int16).tobytes()


def _run(mic: np.ndarray, ref: np.ndarray | None) -> np.ndarray:
    canceller = SelfAudioCanceller()
    out, chunk = [], 1360
    for i in range(0, len(mic) - chunk + 1, chunk):
        end = 100.0 + (i + chunk) / RATE
        if ref is not None:
            for j in range(i, i + chunk, 340):
                canceller.push_reference(_pcm(ref[j : j + 340]), 100.0 + (j + 340) / RATE)
        out.append(canceller.process(_pcm(mic[i : i + chunk]), end))
    return np.frombuffer(b"".join(out), np.int16) / 32768.0


def _db(x: np.ndarray) -> float:
    return 20 * np.log10(np.sqrt(np.mean(x**2)) + 1e-9)


def _room(ref: np.ndarray) -> np.ndarray:
    delay = 400
    response = np.zeros(delay + 500)
    response[delay] = 0.8
    response[delay + 1 :] = np.random.default_rng(5).standard_normal(499) * np.exp(-np.arange(499) / 90) * 0.1
    return np.convolve(ref, response)[: len(ref)]


def test_playback_is_removed() -> None:
    ref = _speechlike(8, 1)
    mic = _room(ref)
    out = _run(mic, ref)
    assert _db(out[3 * RATE :]) < _db(mic[3 * RATE :]) - 15


def test_user_talking_over_playback_is_kept() -> None:
    ref = _speechlike(8, 1)
    user = np.zeros(8 * RATE)
    user[5 * RATE : 7 * RATE] = _speechlike(2, 2)
    out = _run(_room(ref) + user, ref)
    during, before = _db(out[5 * RATE : 7 * RATE]), _db(out[3 * RATE : 5 * RATE])
    assert during > before + 10
    assert abs(during - _db(user[5 * RATE : 7 * RATE])) < 4


@pytest.mark.parametrize("ref", [None, np.zeros(4 * RATE)], ids=["old-client", "nothing-playing"])
def test_microphone_is_untouched_without_playback(ref) -> None:
    mic = _speechlike(4, 3)
    out = _run(mic, ref)
    assert np.array_equal(out, np.frombuffer(_pcm(mic[: len(out)]), np.int16) / 32768.0)


def test_unrelated_playback_does_not_mute_the_user() -> None:
    """Headphones or working echo cancellation: something plays, but the microphone only hears the user."""
    mic, ref = _speechlike(8, 4), _speechlike(8, 6)
    out = _run(mic, ref)
    assert abs(_db(out[2 * RATE :]) - _db(mic[2 * RATE : len(out)])) < 3
