"""Run on the Windows builder with the compiled WebView2/Tauri child."""
import os
import time

import pytest

from windows.native_pet import NativePet, RENDERER


@pytest.mark.skipif(os.name != "nt" or (not RENDERER.exists() and not os.getenv("REQUIRE_KUROCAT")), reason="requires Windows renderer")
@pytest.mark.parametrize("skin, keyboard", [
    ("black", "65"), ("ragdoll", "98"), ("orange-tabby", "108"), ("calico", "macbook"),
    ("tuxedo", "65"), ("siamese", "98"), ("dafeiyu", "108"),
])
def test_real_pet_lifecycle(skin, keyboard):
    child = NativePet.launch(skin, keyboard)
    assert child is not None
    try:
        deadline = time.monotonic() + 16
        while not child.ready and not child.closed and time.monotonic() < deadline:
            child.poll()
            time.sleep(.025)
        assert child.ready, f"First frame failed, child rc={child.process.poll()}"
        l, t, r, b = child.rect
        assert r > l and b > t
        child.pose("thinking", None, {})
        time.sleep(.12)
        child.pose("working", (-50, 100), {"down": {70}, "on_mouse": True})
        time.sleep(.12)
        assert child.passthrough(True)
        assert child.passthrough(False)
        child.pose("done", None, {})
        time.sleep(.12)
        assert child.process.poll() is None
        child.process.stdin.close()  # simulate a parent that disappears
        assert child.process.wait(timeout=8) == 0
    finally:
        child.close()
