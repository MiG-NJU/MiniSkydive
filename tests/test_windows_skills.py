import asyncio
import io
import json
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image, ImageDraw, ImageFont

from skydive_agent import windows_skills as skills
from skydive_agent.actions import windows_executor
from skydive_agent.actions.executor import DryRunExecutor
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.skydive_session import SkydiveAppSession
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))


def enable(name):
    skill = next(s for s in skills.discover()[0] if s.manifest.id == name)
    assert not skill.enabled
    skills.toggle(skill)


def test_published_manifest_contract():
    assert json.loads((skills.bundled() / "skill.schema.json").read_text("utf-8")) == skills.Manifest.model_json_schema()


def test_external_annotation_tool_without_screen(monkeypatch):
    path = skills.home() / "skills/example"
    shutil.copytree(skills.bundled() / "word-count", path)
    spec = json.loads((path / "skill.json").read_text("utf-8"))
    spec.update(id="note", name="旁注", prefixes=["示例旁注"], output="annotations")
    (path / "skill.json").write_text(json.dumps(spec), encoding="utf-8")
    server = (path / "server.py").read_text("utf-8")
    server = server.replace("def count(text):", 'def count(text):\n    return {"regions": [{"box": [0, 0, .5, .4], "text": text}]}')
    (path / "server.py").write_text(server, encoding="utf-8")
    enable("note")
    capture = Mock(side_effect=AssertionError)
    monkeypatch.setattr(windows_executor, "capture_windows_screen", capture)
    text, notes = asyncio.run(skills.run_skill(skills.match("示例旁注 名词解释"), None))
    assert notes == [{"box": [0, 0, .5, .4], "text": "名词解释"}] and text == "名词解释"
    capture.assert_not_called()


def test_word_count_uses_real_mcp_without_capture(monkeypatch):
    assert not skills.discover()[1]
    assert not skills.match("统计字数 this")
    enable("word-count")
    assert skills.match("统计", partial=True) and not skills.match("统计")
    assert not skills.match("打开计算器")
    capture = Mock(side_effect=AssertionError)
    monkeypatch.setattr(windows_executor, "capture_windows_screen", capture)
    task = skills.match("统计字数，你好 hello world")
    text, notes = asyncio.run(skills.run_skill(task, None))
    assert "汉字 2 个，英文 2 词" in text and not notes
    capture.assert_not_called()
    skills.toggle(task[0])
    assert not skills.match("统计字数 hello")


def test_reload_reapproval_and_duplicate_triggers():
    root = skills.home() / "skills"
    plugin = root / "demo"
    shutil.copytree(skills.bundled() / "word-count", plugin)
    known = skills.discover()[0]
    copy = next(s for s in known if s.folder == plugin)
    skills.toggle(copy)
    (plugin / "server.py").write_text("raise AssertionError()", encoding="utf-8")
    assert not any(s.enabled for s in skills.discover()[0])
    with pytest.raises(skills.SkillError, match="重新确认"):
        asyncio.run(skills.run_skill(skills.match("/count hello"), None))
    enable("word-count")
    assert isinstance(skills.match("统计字数"), str)
    (plugin / "skill.json").write_text('{"version":7}')
    assert "demo" in skills.discover()[1]


@pytest.mark.parametrize("box", [[-1, 0, 1, 1], [0, 0, 1, 2], [0, .5, 1, .2], [0, 0, float("nan"), 1]])
def test_reject_invalid_boxes(box):
    with pytest.raises(ValueError):
        skills.regions({"regions": [{"text": "x", "box": box}]})


@pytest.mark.parametrize("lines", [[], [[0, 0, 1, 1]], [[.2, .2, float("nan"), .5]],
                                   [[.2, .2, .3, .4]] * 129])
def test_reject_invalid_line_boxes(lines):
    with pytest.raises(ValueError):
        skills.regions({"regions": [{"text": "x", "box": [.1, .1, .9, .9], "line_boxes": lines}]})


def test_mcp_cancellation(tmp_path):
    path = skills.home() / "skills/slow"
    shutil.copytree(skills.bundled() / "word-count", path)
    (path / "server.py").write_text("import time; time.sleep(60)")
    skills.toggle(next(s for s in skills.discover()[0] if s.folder == path))

    async def run():
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(skills.run_skill(skills.match("/count test"), None), .5)
    asyncio.run(run())


def test_session_skill_text_and_voice(tmp_path):
    enable("word-count")

    async def run():
        cfg = AppConfig(vad=VADConfig(backend="energy"))
        cfg.context.runs_dir = str(tmp_path)
        cfg.context.persistent_desktop_memory = False
        cfg.agent.device_target = "windows"
        base = SkyDiveRuntime(cfg, asr=MockASR(), llm=object(), executor=DryRunExecutor())
        ws = AsyncMock()
        ws.client = SimpleNamespace(host="127.0.0.1")
        ws.headers = {}
        session = SkydiveAppSession(ws, base)
        try:
            await session.handle_json(json.dumps({"type":"session.create", "data":{
                "mode":"drive","capabilities":["windows_skills_v1"]}}))
            for source in ("text", "voice"):
                await session._start_task("统计字数 测试 hello", source=source)
                result = await session.runtime._active_task
                assert result["status"] == "completed" and result["skill"]
            events = [json.loads(c.args[0]) for c in ws.send_text.await_args_list]
            assert len([e for e in events if e["type"] == "say" and "英文 1 词" in e["data"]["text"]]) == 2
            assert len([e for e in events if e["type"] == "task.outcome"]) == 2
            ws.headers = {"origin": "https://example.org"}
            assert session._match_skill("统计字数") is None
            ws.headers = {}
            ws.client.host = "192.0.2.4"
            assert session._match_skill("统计字数") is None
            ws.client.host = "127.0.0.1"
            session.mode = "dry-run"
            assert session._match_skill("统计字数") is None
        finally:
            await session.runtime.aclose()
            await base.aclose()
    asyncio.run(run())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows OCR")
def test_real_ocr_with_synthetic_document(monkeypatch):
    enable("reader")
    assert skills.match("框出第二段并在旁边翻译")[0].manifest.id == "reader"
    assert not skills.match("框出第一行")
    assert skills.match("框出第二段", partial=True)
    im = Image.new("RGB", (1440, 840), "white")
    draw = ImageDraw.Draw(im)
    font = ImageFont.truetype("arial.ttf", 29)
    lines = ["The quick brown fox jumps over the lazy dog.", "This is the end of the first paragraph.",
             "We use clean energy to power our city.", "This is the second paragraph."]
    for line, y in zip(lines, [150, 190, 320, 360]):
        draw.text((110, y), line, font=font, fill="black")
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=95)
    capture = Mock(return_value=SimpleNamespace(jpeg_bytes=buf.getvalue()))
    monkeypatch.setattr(windows_executor, "capture_windows_screen", capture)

    async def stream(messages):
        payload = json.loads(messages[-1]["content"])
        assert payload["request"] == "第二段"
        assert len(payload["paragraphs"]) == 2
        assert "energy" in payload["paragraphs"][1][1]
        yield '{"index":1,"translation":"城市使用清洁能源供电。这是第二段。"}'

    text, notes = asyncio.run(skills.run_skill(skills.match("框选翻译第二段"), SimpleNamespace(stream_fast_action=stream)))
    assert "清洁能源" in text
    capture.assert_called_once_with(max_edge=3000, jpeg_quality=95)
    pixels = [round(n * dim) for n, dim in zip(notes[0]["box"], im.size * 2)]
    assert len(notes[0]["line_boxes"]) == 2
    assert notes[0]["line_boxes"][1][2] < notes[0]["line_boxes"][0][2]
    assert pixels == pytest.approx([110, 326, 611, 393], abs=6)
