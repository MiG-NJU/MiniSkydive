"""Capture the GNOME Wayland desktop through the XDG Desktop Portal `ScreenCast` stream.

Why this exists: on GNOME Wayland every one-shot screenshot helper (`gnome-screenshot`, the
Pillow `ImageGrab` fallback that shells out to it, `grim`, `scrot`) makes GNOME Shell play the
freedesktop `screen-capture` event sound, so a capture loop dings on every frame. The ScreenCast
portal hands out one long-lived stream instead: the user approves a single "Share your screen"
dialog per app run, frames keep arriving over PipeWire, and no screenshot event is triggered.

The D-Bus handshake runs in `_portal_screencast_helper.py` because a portal session is bound to
the D-Bus connection that created it and the app venv has no `gi`; that helper keeps one
connection open, streams JPEG frames on stdout, and closes the session on EOF/SIGTERM.
"""
from __future__ import annotations

import atexit
import io
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

from ..types import ScreenFrame
from ._portal_screencast_helper import EXIT_CANCELLED

HELPER_PATH = Path(__file__).with_name("_portal_screencast_helper.py")
PYTHON_ENV = "MINISKYDIVE_PORTAL_PYTHON"
FRAME_WAIT_S = 2.5
FRAME_STALE_S = 3.0

_lock = threading.Lock()
_backend: "_PortalStream | None" = None
_disabled_reason: str | None = None
_shutdown = False
_atexit_done = False
_warned: set[str] = set()
_python_cache: dict[str, str | None] = {}
_pipewiresrc_cache: bool | None = None


class PortalUnavailable(RuntimeError):
    """The portal stream cannot deliver frames; callers should use the classic fallback chain."""


class _HelperAbort(PortalUnavailable):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


class _JpegFramer:
    """Split a byte stream into complete JPEG frames (SOI..EOI)."""

    SOI = b"\xff\xd8"
    EOI = b"\xff\xd9"
    MAX_BUFFER = 16 * 1024 * 1024

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, chunk: bytes) -> list[bytes]:
        self._buf += chunk
        frames: list[bytes] = []
        while True:
            start = self._buf.find(self.SOI)
            if start < 0:
                del self._buf[: max(0, len(self._buf) - 1)]
                return frames
            if start:
                del self._buf[:start]
            end = self._buf.find(self.EOI, 2)
            if end < 0:
                if len(self._buf) > self.MAX_BUFFER:
                    self._buf.clear()
                return frames
            frames.append(bytes(self._buf[: end + 2]))
            del self._buf[: end + 2]


class _PortalStream:
    """One helper process holding a portal session open and fanning JPEG frames out to callers."""

    def __init__(self, python: str, helper: Path = HELPER_PATH) -> None:
        self._python = python
        self._helper = helper
        self._proc: subprocess.Popen[bytes] | None = None
        self._cond = threading.Condition()
        self._frames: deque[tuple[float, bytes]] = deque(maxlen=4)
        self._log: deque[str] = deque(maxlen=20)
        self._error: str | None = None
        self._closed = False
        self._served_ts = 0.0

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None and self._error is None

    def _log_tail(self) -> str:
        return self._log[-1] if self._log else "helper produced no diagnostics"

    def start(self) -> None:
        proc = subprocess.Popen(
            [self._python, str(self._helper)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        self._proc = proc
        threading.Thread(target=self._drain_logs, args=(proc,), name="portal-screencast-log", daemon=True).start()
        header = proc.stdout.readline() if proc.stdout is not None else b""
        text = header.decode("utf-8", "replace").strip()
        kind, _, rest = text.partition(" ")
        if kind == "PORTAL_OK":
            threading.Thread(target=self._read_frames, args=(proc,), name="portal-screencast-frames", daemon=True).start()
            return
        if kind == "PORTAL_ERROR":
            code_text, _, message = rest.partition(" ")
            try:
                code = int(code_text)
            except ValueError:
                code = 4
            raise _HelperAbort(code, message or self._log_tail())
        raise PortalUnavailable(f"portal helper failed to start: {text or self._log_tail()}")

    def _drain_logs(self, proc: subprocess.Popen[bytes]) -> None:
        stream = proc.stderr
        if stream is None:
            return
        for raw in stream:
            line = raw.decode("utf-8", "replace").rstrip()
            if not line:
                continue
            self._log.append(line)
            print(f"[portal-screencast] {line}", file=sys.stderr, flush=True)

    def _read_frames(self, proc: subprocess.Popen[bytes]) -> None:
        framer = _JpegFramer()
        stream = proc.stdout
        assert stream is not None
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            for jpeg in framer.feed(chunk):
                with self._cond:
                    self._frames.append((time.time(), jpeg))
                    self._cond.notify_all()
        with self._cond:
            if not self._closed:
                self._error = f"portal capture stream closed ({self._log_tail()})"
            self._cond.notify_all()

    def next_frame(self, *, timeout: float = FRAME_WAIT_S) -> tuple[float, bytes]:
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                newest = self._frames[-1] if self._frames else None
                if newest is not None and newest[0] > self._served_ts:
                    self._served_ts = newest[0]
                    return newest
                if self._error is not None:
                    raise PortalUnavailable(self._error)
                left = deadline - time.monotonic()
                if left <= 0:
                    if newest is not None and time.time() - newest[0] <= FRAME_STALE_S:
                        self._served_ts = newest[0]
                        return newest
                    raise PortalUnavailable("the portal stream produced no new frames")
                self._cond.wait(min(left, 0.25))

    def close(self) -> None:
        with self._cond:
            self._closed = True
        proc = self._proc
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except Exception:  # noqa: BLE001 - best effort shutdown
            pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()


def _has_pipewiresrc() -> bool:
    global _pipewiresrc_cache
    if _pipewiresrc_cache is None:
        inspect = shutil.which("gst-inspect-1.0")
        if inspect is None:
            _pipewiresrc_cache = shutil.which("gst-launch-1.0") is not None
        else:
            try:
                res = subprocess.run([inspect, "pipewiresrc"], capture_output=True, timeout=10)
                _pipewiresrc_cache = res.returncode == 0
            except Exception:  # noqa: BLE001
                _pipewiresrc_cache = False
    return _pipewiresrc_cache


def _portal_python() -> str | None:
    """Locate a Python that can talk to the portal (the venv itself has no PyGObject)."""
    if "python" in _python_cache:
        return _python_cache["python"]
    probe = "import gi; gi.require_version('Gio', '2.0'); from gi.repository import Gio"
    candidates = [os.environ.get(PYTHON_ENV, "").strip(), "/usr/bin/python3", shutil.which("python3") or ""]
    resolved: str | None = None
    seen: set[str] = set()
    for candidate in candidates:
        if not candidate or candidate in seen or not os.path.exists(candidate):
            continue
        seen.add(candidate)
        try:
            res = subprocess.run([candidate, "-c", probe], capture_output=True, timeout=15)
        except Exception:  # noqa: BLE001
            continue
        if res.returncode == 0:
            resolved = candidate
            break
    _python_cache["python"] = resolved
    return resolved


def portal_unavailable_reason() -> str | None:
    """Return why portal capture cannot be used here, or ``None`` when it should work."""
    if not sys.platform.startswith("linux"):
        return "not a Linux desktop"
    from .linux_executor import detect_linux_session_type

    if detect_linux_session_type() != "wayland":
        return "the desktop session is not Wayland"
    desktop = (os.environ.get("XDG_CURRENT_DESKTOP") or "").lower()
    if "gnome" not in desktop:
        return f"XDG_CURRENT_DESKTOP={desktop or 'unset'} is not GNOME"
    if not shutil.which("gst-launch-1.0"):
        return "gst-launch-1.0 is missing (install gstreamer1.0-tools)"
    if not _has_pipewiresrc():
        return "the GStreamer plug-in pipewiresrc is missing (install gstreamer1.0-pipewire)"
    if _portal_python() is None:
        return "no Python interpreter with PyGObject (gi) bindings was found"
    return None


def _warn_once(reason: str) -> None:
    if reason in _warned:
        return
    _warned.add(reason)
    print(f"[portal-screencast] falling back to the screenshot chain: {reason}", file=sys.stderr, flush=True)


def capture_screen_via_portal(*, max_edge: int = 1280, jpeg_quality: int = 65, seq: int = 0) -> ScreenFrame:
    """Grab the newest frame from the long-lived portal stream, re-encoded like other captures."""
    global _atexit_done, _backend, _disabled_reason
    reason = portal_unavailable_reason()
    if reason is not None:
        _warn_once(reason)
        raise PortalUnavailable(reason)

    with _lock:
        if _shutdown:
            raise PortalUnavailable("screen capture is shutting down")
        if _disabled_reason is not None:
            raise PortalUnavailable(_disabled_reason)
        if _backend is None or not _backend.alive:
            if _backend is not None:
                _backend.close()
                _backend = None
            python = _portal_python()
            if python is None:  # pragma: no cover - portal_unavailable_reason covered it
                raise PortalUnavailable("no Python interpreter with PyGObject (gi) bindings was found")
            stream = _PortalStream(python)
            try:
                stream.start()
            except _HelperAbort as exc:
                stream.close()
                if exc.code == EXIT_CANCELLED:
                    _disabled_reason = "the screen-sharing dialog was cancelled; restart MiniSkydive to use the portal again"
                raise PortalUnavailable(str(exc)) from None
            except BaseException:
                stream.close()
                raise
            _backend = stream
            if not _atexit_done:
                atexit.register(shutdown_portal_screencast)
                _atexit_done = True
        stream = _backend
        try:
            _, jpeg = stream.next_frame(timeout=FRAME_WAIT_S)
        except PortalUnavailable:
            stream.close()
            _backend = None
            raise

    from PIL import Image

    from .linux_executor import _encode_pil_to_frame

    try:
        with Image.open(io.BytesIO(jpeg)) as im:
            return _encode_pil_to_frame(im, max_edge=max_edge, jpeg_quality=jpeg_quality, seq=seq)
    except Exception as exc:  # noqa: BLE001
        raise PortalUnavailable(f"portal frame could not be decoded: {exc}") from None


def shutdown_portal_screencast() -> None:
    """Close the portal session and stop the GStreamer reader (safe to call repeatedly)."""
    global _backend, _shutdown
    _shutdown = True
    with _lock:
        if _backend is not None:
            _backend.close()
            _backend = None
