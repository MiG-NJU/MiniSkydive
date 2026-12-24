"""Synthetic frames only. No monitor access or application interaction."""
from __future__ import annotations

import asyncio
import io
import json
import os
import struct
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw, ImageFont

from skydive_agent.actions import windows_visible_text as ocr
from skydive_agent.types import ScreenFrame


_FRAME = ScreenFrame(b"\xff\xd8fixture", 640, 360, capture_bounds=(-1920, 0, 0, 1080))
_ROW = [["打", 60, 40, 20, 26], ["开", 82, 42, 21, 25]]


@pytest.fixture
def fake_windows(monkeypatch):
    monkeypatch.setattr(ocr, "sys", SimpleNamespace(platform="win32", executable=sys.executable))
    calls = []

    def recognize(command, **kw):
        calls.append((command, kw))
        return SimpleNamespace(returncode=0, stdout=json.dumps([1280, 720, [_ROW]]).encode())

    monkeypatch.setattr(ocr.subprocess, "run", recognize)
    return calls


def test_one_jpeg_only_no_credentials_or_query_in_worker(fake_windows, monkeypatch):
    monkeypatch.setenv("MAGPIE_GATEWAY_KEY", "test-sentinel")
    query = "《打开》"
    assert asyncio.run(ocr.locate_visible_text(_FRAME, query)) == (30, 20, 52, 34)
    [(command, options)] = fake_windows
    assert command == [sys.executable, "-I", "-B", str(ocr._WORKER)]
    assert not options.get("shell") and options["timeout"] <= 2
    assert options["input"] == struct.pack("<IIB", 640, 360, 1) + _FRAME.jpeg_bytes
    assert "MAGPIE_GATEWAY_KEY" not in options["env"]
    assert options["stderr"] == subprocess.DEVNULL


def test_only_complete_label_no_substring_column_join_or_duplicate():
    other = [["文档", 105, 42, 40, 22]]
    for rows in ([], [_ROW, _ROW], [_ROW + other], [_ROW, _ROW + other]):
        assert ocr._match([1280, 720, rows], "打开", _FRAME) is None
    separated = [_ROW + [["文档", 200, 42, 40, 22]]]
    assert ocr._match([1280, 720, separated], "打开文档", _FRAME) is None
    assert ocr._match([1280, 720, separated], "打开", _FRAME) == (30, 20, 52, 34)


def test_english_case_unicode_and_spacing_preserve_word_boundaries():
    words = [["Nature", 10, 40, 110, 20], ["Adventures", 134, 40, 140, 20]]
    assert ocr._match([640, 360, [words]], ocr._normalize("ＮATURE   Adventures"), _FRAME) == (10, 40, 274, 60)
    for bad in ("nature", "natureadventures", "nature adventure"):
        assert ocr._match([640, 360, [words]], bad, _FRAME) is None


def test_wrapped_card_title_must_be_tightly_aligned_and_unique():
    title = "中国传统文化系列春节和元宵节"
    first = [["中国传统文化系列", 42, 30, 160, 20]]
    second = [["春节和元宵节", 40, 56, 120, 20]]
    assert ocr._match([640, 360, [first, second]], title, _FRAME) == (40, 30, 202, 76)
    for x, y, h in ((240, 56, 20), (40, 100, 20), (40, 56, 12)):
        unrelated = [["春节和元宵节", x, y, 120, h]]
        assert ocr._match([640, 360, [first, unrelated]], title, _FRAME) is None
    assert ocr._match([640, 360, [first, second] * 2], title, _FRAME) is None
    assert ocr._match([640, 360, [first, second, [[title, 20, 110, 240, 20]]]], title, _FRAME) is None


@pytest.mark.parametrize("raw", [
    b"not JSON", b"[]", b"x" * 524289, b"[0,0,[]]",
    json.dumps([1280, 360, [_ROW]]).encode(),
    json.dumps([640, 360, [_ROW, [["打开", 635, 10, 20, 20]]]]).encode(),
    json.dumps([640, 360, [[["打开", 0, 10, float("nan"), 20]]]]).encode(),
])
def test_malformed_or_out_of_bounds_result_abstains(raw, fake_windows, monkeypatch):
    mock = SimpleNamespace(returncode=0, stdout=raw)
    monkeypatch.setattr(ocr.subprocess, "run", lambda *_a, **_kw: mock)
    assert asyncio.run(ocr.locate_visible_text(_FRAME, "打开")) is None


def test_no_work_for_invalid_queries_images_or_unsupported_os(fake_windows, monkeypatch):
    for bad in ("", "a", "\n打开", "1" * 4, "x" * 129, None):
        assert asyncio.run(ocr.locate_visible_text(_FRAME, bad)) is None
    for bad in (None, ScreenFrame(b"png", 10, 10), ScreenFrame(b"\xff\xd8", 6400, 1080)):
        assert asyncio.run(ocr.locate_visible_text(bad, "打开")) is None
    monkeypatch.setattr(ocr.sys, "platform", "linux")
    assert asyncio.run(ocr.locate_visible_text(_FRAME, "打开")) is None
    assert not fake_windows


@pytest.mark.parametrize("exc", [FileNotFoundError(), subprocess.TimeoutExpired("worker", 1)])
def test_timeout_or_unavailable_worker_abstains_and_unlocks(exc, fake_windows, monkeypatch):
    def unavailable(*args, **kwargs):
        raise exc

    monkeypatch.setattr(ocr.subprocess, "run", unavailable)
    assert asyncio.run(ocr.locate_visible_text(_FRAME, "打开")) is None
    assert not ocr._BUSY.locked()


def test_busy_and_slow_worker_cannot_queue_ocr_for_stale_frames(fake_windows, monkeypatch):
    async def exercise():
        with ocr._BUSY:
            assert await ocr.locate_visible_text(_FRAME, "打开") is None
        assert not fake_windows
        monkeypatch.setattr(ocr, "_TIMEOUT", .01)
        monkeypatch.setattr(ocr, "_locate", lambda *_: time.sleep(.45) or (0, 0, 10, 10))
        assert await asyncio.wait_for(ocr.locate_visible_text(_FRAME, "打开"), .35) is None
    asyncio.run(exercise())


@pytest.mark.skipif(sys.platform != "win32", reason="Only Windows includes Windows.Media.Ocr")
@pytest.mark.parametrize("title,locale,font_name", [
    ("清晨的小鸟唱着歌", "zh-cn", "msyh.ttc"),
    ("Nature Adventures", "en-us", "segoeui.ttf"),
])
def test_real_winrt_generated_jpeg_matches_and_rejects_duplicate(title, locale, font_name):
    windows = Path(os.environ["SystemRoot"])
    font_path = windows / "Fonts" / font_name
    if not (windows / "OCR" / locale).is_dir() or not font_path.is_file():
        pytest.skip(f"No local OCR language pack or font for {locale}")
    image = Image.new("RGB", (1280, 800), "white")
    font = ImageFont.truetype(str(font_path), 32)
    draw = ImageDraw.Draw(image)

    def locate():
        data = io.BytesIO()
        image.save(data, format="JPEG", quality=70)
        return asyncio.run(ocr.locate_visible_text(ScreenFrame(data.getvalue(), *image.size), title))

    draw.text((220, 170), title, font=font, fill=(48, 48, 48))
    expected = draw.textbbox((220, 170), title, font=font)
    assert locate() == pytest.approx(expected, abs=5)
    draw.text((220, 480), title, font=font, fill=(48, 48, 48))
    assert locate() is None
