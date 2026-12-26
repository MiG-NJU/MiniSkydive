"""Conservative, local-only text location on an existing Windows frame."""
from __future__ import annotations

import asyncio
import json
import math
import os
import re
import struct
import subprocess
import sys
import threading
import unicodedata
from pathlib import Path

from ..types import ScreenFrame

_WORKER = Path(__file__).with_name("_windows_ocr.py")
_TIMEOUT = 1.5
_BUSY = threading.Lock()
_HAN = r"\u3400-\u9fff\uf900-\ufaff"
Rect = tuple[int, int, int, int]


def _normalize(text: str) -> str:
    text = " ".join(unicodedata.normalize("NFKC", text).casefold().split())
    if len(text) > 1 and text[0] + text[-1] in ("《》", "“”", '""', "「」"):
        text = text[1:-1].strip()
    # The Chinese OCR language frequently inserts spaces between characters.
    return re.sub(rf"(?<=[{_HAN}]) | (?=[{_HAN}])", "", text)


def _rows(lines: list, width: int, height: int):
    """Keep each word's rectangle. A wide gutter is a separate UI label."""
    for line in lines:
        words = []
        for word, x, y, w, h in line:
            if not isinstance(word, str) or not (0 <= x < x + w <= width and 0 <= y < y + h <= height):
                raise ValueError("Invalid OCR result")
            if words and x - words[-1][3] > max(h, words[-1][4] - words[-1][2]):
                yield words
                words = []
            words.append((word, x, y, x + w, y + h))
        if words:
            yield words


def _match(data: list, query: str, frame: ScreenFrame) -> Rect | None:
    """Require one complete label. No fuzzy matches, substrings or column joins."""
    width, height, lines = data
    if not (0 < width <= 4096 and 0 < height <= 4096):
        return None
    sx, sy = frame.width / width, frame.height / height
    if abs(sx - sy) > .01:
        return None
    hits = 0
    match = None
    previous = None
    for words in _rows(lines, width, height):
        value = _normalize(" ".join(word[0] for word in words))
        box = (
            min(word[1] for word in words), min(word[2] for word in words),
            max(word[3] for word in words), max(word[4] for word in words),
        )
        hits += value.count(query)
        if value == query:
            match = box
        # A video card may wrap onto two tightly spaced, left-aligned lines.
        # Require the entire title and comparable glyph sizes on both lines.
        if previous and len(query) >= 6 and len(value) >= 2:
            prior, (left, top, right, bottom) = previous
            h = bottom - top
            if (len(prior) >= 3 and abs(left - box[0]) <= h * .35
                    and 0 <= box[1] - bottom <= h * .55
                    and h * .75 <= box[3] - box[1] <= h * 1.25
                    and box[2] <= right + h and _normalize(prior + " " + value) == query):
                hits += 1
                match = (min(left, box[0]), top, max(right, box[2]), box[3])
        if hits > 1:
            return None
        previous = value, box
    if match is None:
        return None
    return (
        math.floor(match[0] * sx), math.floor(match[1] * sy),
        math.ceil(match[2] * sx), math.ceil(match[3] * sy),
    )


def _video_context(data: list, query: str) -> bool:
    """Independent page evidence, excluding occurrences of the requested title."""
    w, h, lines = data
    for words in _rows(lines, w, h):
        label = _normalize(" ".join(word[0] for word in words))
        if query in label:
            continue
        if re.search(r"视频|播放量|观看次数|哔哩哔哩|\bbilibili\b|\byoutube\b|\bvideos?\b", label):
            return True
    return False


def _locate(frame: ScreenFrame, query: str, require_video: bool = False) -> Rect | None:
    if not _BUSY.acquire(blocking=False):
        return None
    try:
        # Only the supplied image and language selector cross the anonymous pipe.
        # Keep application API keys out of the child, command line and logs.
        keys = ("SystemRoot", "WINDIR", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
                "ProgramData", "ProgramFiles", "SystemDrive", "TEMP", "TMP")
        language = bool(re.search(f"[{_HAN}]", query))
        header = struct.pack("<IIB", frame.width, frame.height, language)
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(_WORKER)],
            input=header + frame.jpeg_bytes, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={k: os.environ[k] for k in keys if k in os.environ},
            timeout=_TIMEOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode or len(result.stdout) > 512 * 1024:
            return None
        data = json.loads(result.stdout)
        rect = _match(data, query, frame)
        if rect and require_video and not _video_context(data, query):
            return None
        return rect
    finally:
        _BUSY.release()


async def locate_visible_text(
    frame: ScreenFrame | None, query: str, *, require_video: bool = False,
) -> Rect | None:
    """Return a unique label in original JPEG coordinates, or None on any uncertainty.

    A short-lived worker isolates the COM apartment and lets us terminate a
    hung OS recognizer. It never captures the desktop or retains frame history.
    """
    if sys.platform != "win32" or getattr(sys, "frozen", False) or frame is None:
        return None
    if not isinstance(query, str) or len(query) > 128 or not query.isprintable():
        return None
    query = _normalize(query)
    if len(query) < 2 or not any(char.isalpha() for char in query):
        return None
    if not (0 < frame.width <= 4096 and 0 < frame.height <= 4096
            and frame.mime_type == "image/jpeg" and len(frame.jpeg_bytes) <= 8 * 1024 * 1024
            and frame.jpeg_bytes.startswith(b"\xff\xd8")):
        return None
    try:
        return await asyncio.wait_for(asyncio.to_thread(_locate, frame, query, require_video), _TIMEOUT + .15)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, ArithmeticError, RecursionError):
        return None
