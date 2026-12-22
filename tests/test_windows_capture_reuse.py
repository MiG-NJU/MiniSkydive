from __future__ import annotations

import sys
from types import SimpleNamespace

from skydive_agent.actions.windows_executor import WindowsScreenCapture


def test_windows_screen_capture_reuses_mss_session(monkeypatch):
    instances = []

    class FakeMss:
        def __init__(self):
            self.monitors = [None, {"left": 0, "top": 0, "width": 2, "height": 2}]
            self.grabs = 0
            self.closed = False
            instances.append(self)

        def grab(self, _monitor):
            self.grabs += 1
            return SimpleNamespace(size=(2, 2), bgra=b"\x10\x20\x30\x00" * 4)

        def close(self):
            self.closed = True

    monkeypatch.setenv("MINISKYDIVE_ALLOW_MSS_SIM", "1")
    monkeypatch.setitem(sys.modules, "mss", SimpleNamespace(mss=FakeMss))

    capture = WindowsScreenCapture()
    first = capture.capture(max_edge=2, jpeg_quality=60, seq=1)
    second = capture.capture(max_edge=2, jpeg_quality=60, seq=2)

    assert (first.width, first.height, first.seq) == (2, 2, 1)
    assert (second.width, second.height, second.seq) == (2, 2, 2)
    assert len(instances) == 1
    assert instances[0].grabs == 2
    capture.close()
    assert instances[0].closed is True
