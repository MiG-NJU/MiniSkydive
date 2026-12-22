"""Regression tests for the GNOME Wayland XDG portal ScreenCast capture backend."""
from __future__ import annotations

import io
import sys
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from skydive_agent.actions import linux_executor, portal_screencast  # noqa: E402
from skydive_agent.actions.portal_screencast import PortalUnavailable, _JpegFramer  # noqa: E402


def _jpeg(color: tuple[int, int, int], size: tuple[int, int] = (32, 24)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG")
    return buf.getvalue()


def test_jpeg_framer_reassembles_stream_fed_in_small_chunks() -> None:
    frames = [_jpeg((255, 0, 0)), _jpeg((0, 255, 0)), _jpeg((0, 0, 255))]
    stream = b"".join(frames)
    framer = _JpegFramer()
    out: list[bytes] = []
    for i in range(0, len(stream), 7):
        out.extend(framer.feed(stream[i : i + 7]))
    assert out == frames


def test_jpeg_framer_skips_leading_garbage_and_keeps_partial_tail() -> None:
    first = _jpeg((10, 20, 30))
    second = _jpeg((40, 50, 60))
    framer = _JpegFramer()
    out = framer.feed(b"noise" + first + second[: len(second) // 2])
    assert out == [first]
    out = framer.feed(second[len(second) // 2 :])
    assert out == [second]


def test_portal_reason_rejects_non_wayland_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "GNOME")
    reason = portal_screencast.portal_unavailable_reason()
    assert reason is not None
    assert "Wayland" in reason


def test_portal_reason_rejects_non_gnome_desktops(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    reason = portal_screencast.portal_unavailable_reason()
    assert reason is not None
    assert "GNOME" in reason


def test_capture_linux_screen_falls_back_when_portal_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(linux_executor, "detect_linux_session_type", lambda env=None: "wayland")

    def _boom(**_kwargs: Any) -> Any:
        raise PortalUnavailable("portal stream closed")

    monkeypatch.setattr(portal_screencast, "capture_screen_via_portal", _boom)

    class _FakeImageGrab:
        @staticmethod
        def grab(*_args: Any, **_kwargs: Any) -> Image.Image:
            return Image.new("RGB", (640, 480), (12, 34, 56))

    monkeypatch.setattr("PIL.ImageGrab.grab", _FakeImageGrab.grab)

    frame = linux_executor.capture_linux_screen(max_edge=320, jpeg_quality=60, seq=7)
    assert frame.seq == 7
    assert frame.width == 320
    assert frame.height == 240
    with Image.open(io.BytesIO(frame.jpeg_bytes)) as im:
        assert im.size == (320, 240)


def test_stream_start_surfaces_helper_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    helper = tmp_path / "helper.py"
    helper.write_text("import sys\nsys.stdout.write('PORTAL_ERROR 6 cancelled\\n')\nsys.stdout.flush()\n")
    stream = portal_screencast._PortalStream(sys.executable, helper)
    with pytest.raises(PortalUnavailable) as excinfo:
        stream.start()
    stream.close()
    assert getattr(excinfo.value, "code", None) == 6
    assert "cancelled" in str(excinfo.value)


def test_stream_start_reports_success_header(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    helper = tmp_path / "helper.py"
    helper.write_text(
        "import sys, time\n"
        "sys.stdout.write('PORTAL_OK node=42\\n')\n"
        "sys.stdout.flush()\n"
        "time.sleep(0.5)\n"
    )
    stream = portal_screencast._PortalStream(sys.executable, helper)
    stream.start()
    assert stream.alive
    stream.close()
    assert not stream.alive
