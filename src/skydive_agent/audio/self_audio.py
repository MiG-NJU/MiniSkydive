"""Remove what this computer is playing from the microphone signal.

The client streams its own playback (the reference) next to the microphone. An adaptive linear filter predicts how
that playback sounds in the room and subtracts it, so videos, podcasts and songs are not taken for spoken commands
while a person talking over them is still heard.
"""
from __future__ import annotations

import numpy as np

RATE = 16000
_N = 512
_HOP = 128
_BINS = _N // 2 + 1
_TAPS = 8  # ~60 ms of room response
_WINDOW = np.sqrt(np.hanning(_N + 1)[:-1]).astype(np.float32)
_OLA_GAIN = _N / _HOP / 2
_SPEECH = slice(6, 120)  # ~190 Hz .. 3.75 kHz
_BANDS = np.unique(np.geomspace(6, 120, 21).astype(int))
_MAX_LAG = int(0.35 * RATE / _HOP)  # frames the two capture paths may be out of step, either way
_LAG_FRAMES = int(1.5 * RATE / _HOP)
_FORGET = 0.98  # ~0.4 s memory; the two capture clocks drift ~0.2 ms/s, so a longer one never converges
_QUIET = 1e-3  # -60 dBFS
_ONSET = int(0.6 * RATE)  # playback just started and the filter has not learned the room yet


def _rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.square(x)))) if x.size else 0.0


class SelfAudioCanceller:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._ref = np.zeros(0, np.float32)
        # Stream positions in samples; `_offset` maps a microphone position to a reference position and stays fixed
        # while both streams are continuous, because any wobble would keep the filter from converging.
        self._ref_pos = 0
        self._mic_pos = 0
        self._ref_end = 0.0
        self._mic_end = 0.0
        self._offset: int | None = None
        self._restart()

    def _restart(self) -> None:
        self._mic_tail = np.zeros(_N - _HOP, np.float32)
        self._pending = np.zeros(0, np.float32)
        self._overlap = np.zeros(_N, np.float32)
        self._mic_env = np.zeros((0, len(_BANDS) - 1), np.float32)
        self._lag: int | None = None
        self._since_lag = 0
        self._gram = np.zeros((_BINS, _TAPS, _TAPS), np.complex64)
        self._cross = np.zeros((_BINS, _TAPS), np.complex64)
        self._gate = 1.0
        self._onset = _ONSET

    @staticmethod
    def _clock(end: float, ts: float, seconds: float) -> tuple[float, bool]:
        """Follow the sample clock, absorbing delivery jitter. Returns `(end, continuous)`."""
        expected = end + seconds
        if end and abs(ts - expected) < 0.25:
            return expected + 0.02 * (ts - expected), True
        return ts, False

    def push_reference(self, pcm16: bytes, ts: float) -> None:
        x = np.frombuffer(pcm16, np.int16).astype(np.float32) / 32768.0
        self._ref_end, continuous = self._clock(self._ref_end, ts, len(x) / RATE)
        if not continuous:
            self._offset = None
        self._ref = np.concatenate([self._ref, x] if continuous else [x])[-4 * RATE :]
        self._ref_pos += len(x)

    def _ref_frames(self, mic_stop: int, first: int, count: int) -> np.ndarray:
        """`count` reference frames; frame `first` ends `first` hops after microphone position `mic_stop`."""
        stop = len(self._ref) - self._ref_pos + mic_stop + (self._offset or 0) + (first + count - 1) * _HOP
        start = stop - (count - 1) * _HOP - _N
        seg = self._ref[max(0, start) : max(0, stop)]
        seg = np.pad(seg, (min(max(0, -start), stop - start), 0))
        seg = np.pad(seg, (0, max(0, stop - start - len(seg))))
        return np.fft.rfft(np.lib.stride_tricks.sliding_window_view(seg, _N)[::_HOP] * _WINDOW, axis=1)

    @staticmethod
    def _envelope(spec: np.ndarray) -> np.ndarray:
        return np.log(np.add.reduceat(np.abs(spec) ** 2, _BANDS[:-1], axis=1)[:, : len(_BANDS) - 1] + 1e-6)

    def _find_lag(self, mic_stop: int) -> None:
        n = len(self._mic_env)
        ref = self._envelope(self._ref_frames(mic_stop, -n + 1 - _MAX_LAG, n + 2 * _MAX_LAG))
        a = self._mic_env - self._mic_env.mean(0)
        best, best_lag = 0.0, 0
        for lag in range(2 * _MAX_LAG + 1):
            b = ref[lag : lag + n]
            b = b - b.mean(0)
            c = float((a * b).sum() / (np.sqrt((a**2).sum() * (b**2).sum()) + 1e-9))
            if c > best:
                best, best_lag = c, lag - _MAX_LAG
        if best < 0.5:
            return
        if self._lag is None or abs(best_lag - self._lag) > 3:
            self._lag = best_lag
            self._gram[:] = 0
            self._cross[:] = 0

    def process(self, pcm16: bytes, ts: float) -> bytes:
        """Return the microphone chunk without this computer's own sound (delayed by up to 32 ms)."""
        x = np.frombuffer(pcm16, np.int16).astype(np.float32) / 32768.0
        self._mic_end, continuous = self._clock(self._mic_end, ts, len(x) / RATE)
        self._mic_pos += len(x)
        if not continuous:
            self._offset = None
        if not len(self._ref) or _rms(self._ref[-3 * RATE :]) < _QUIET:
            # Keep the learned delay and room response for the next time something plays.
            self._pending = self._pending[:0]
            self._overlap[:] = 0
            self._mic_env = self._mic_env[:0]
            self._mic_tail = np.concatenate([self._mic_tail, x])[-(_N - _HOP) :]
            return pcm16

        if self._offset is None:
            self._restart()
            self._offset = self._ref_pos - self._mic_pos - int((self._ref_end - self._mic_end) * RATE)
        self._pending = np.concatenate([self._pending, x])
        count = len(self._pending) // _HOP
        if not count:
            return b""
        block, self._pending = self._pending[: count * _HOP], self._pending[count * _HOP :]
        mic_stop = self._mic_pos - len(self._pending)
        joined = np.concatenate([self._mic_tail, block])
        self._mic_tail = joined[-(_N - _HOP) :]
        y = np.fft.rfft(np.lib.stride_tricks.sliding_window_view(joined, _N)[::_HOP] * _WINDOW, axis=1)

        self._mic_env = np.concatenate([self._mic_env, self._envelope(y)])[-_LAG_FRAMES:]
        self._since_lag += count
        if len(self._mic_env) >= 40 and self._since_lag >= (12 if self._lag is None else 125) and _rms(joined) > _QUIET:
            self._since_lag = 0
            self._find_lag(mic_stop)

        out = y
        if self._lag is not None:
            # Taps start two frames early so a slightly wrong lag still covers the direct path.
            ref = self._ref_frames(mic_stop, self._lag + 2 - count + 1 - (_TAPS - 1), count + _TAPS - 1)
            idx = np.arange(count)[:, None] + (_TAPS - 1) - np.arange(_TAPS)[None, :]
            taps = ref[idx].transpose(2, 0, 1).astype(np.complex64)  # bins x frames x taps
            weight = _FORGET ** np.arange(count - 1, -1, -1, dtype=np.float32)
            conj = (taps.conj() * weight[None, :, None]).transpose(0, 2, 1)
            self._gram = self._gram * _FORGET**count + conj @ taps
            self._cross = self._cross * _FORGET**count + (conj @ y.T[:, :, None].astype(np.complex64))[:, :, 0]
            load = 3e-3 * np.trace(self._gram, axis1=1, axis2=2).real / _TAPS + 1e-5
            w = np.linalg.solve(self._gram + load[:, None, None] * np.eye(_TAPS, dtype=np.complex64), self._cross[:, :, None])
            echo = (taps @ w)[:, :, 0].T
            residual = y - echo
            # Post-filter: bins still dominated by predicted playback are attenuated further.
            p_echo, p_res = np.abs(echo) ** 2, np.abs(residual) ** 2
            out = residual * np.clip(1.0 - 0.35 * p_echo / (p_res + 1e-9), 0.05, 1.0)
            for k in range(count):
                explained = p_echo[k, _SPEECH].sum()
                share = p_res[k, _SPEECH].sum() / (p_res[k, _SPEECH].sum() + explained + 1e-9)
                target = 1.0 if share > 0.25 else 0.03
                self._gate += (0.5 if target > self._gate else 0.08) * (target - self._gate)
                out[k] *= self._gate

        frames = np.fft.irfft(out, _N, axis=1) * _WINDOW / _OLA_GAIN
        result = np.empty(count * _HOP, np.float32)
        for k in range(count):
            self._overlap += frames[k]
            result[k * _HOP : (k + 1) * _HOP] = self._overlap[:_HOP]
            self._overlap = np.concatenate([self._overlap[_HOP:], np.zeros(_HOP, np.float32)])
        if self._lag is None and self._onset > 0:
            self._onset -= len(result)
            result[:] = 0
        return (np.clip(result, -1, 1) * 32767).astype(np.int16).tobytes()
