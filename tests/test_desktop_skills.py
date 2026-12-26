"""Synthetic inputs only. Never open a device, touch the real clipboard or send mouse events."""
import asyncio
from contextlib import nullcontext
import io
import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace as NS
from unittest.mock import Mock

from PIL import Image, ImageDraw, ImageFont
import pytest

from skydive_agent import windows_skills as skills
from skydive_agent import desktop_skills
from skydive_agent.actions import windows_executor
from skydive_agent.desktop_skills import InputError, installed, vision, clipboard, hands, multiclick

_capture = windows_executor.capture_windows_screen


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(windows_executor, "capture_windows_screen", Mock(side_effect=AssertionError))


def enable(*names):
    items, invalid = skills.discover()
    assert not invalid
    for name in names:
        skill = next(s for s in items if s.manifest.id == name)
        assert not skill.enabled
        skills.toggle(skill)


def run(text, llm=None):
    return asyncio.run(skills.run_skill(skills.match(text), llm))


def test_dependency_install_recovers_offline_and_reuses_profile(tmp_path, monkeypatch):
    target = tmp_path / "ocr"
    target.mkdir()
    monkeypatch.setattr(desktop_skills, "package_dir", lambda feature: target)
    attempts = []

    def fake_installer(cmd, **kwargs):
        assert "--only-binary=:all:" in cmd
        staged = Path(cmd[cmd.index("--target") + 1])
        assert staged != target
        attempts.append(staged)
        if len(attempts) == 1:
            raise OSError("offline")
        for name in ("cv2", "rapidocr_onnxruntime", "onnxruntime", "numpy"):
            (staged / name).mkdir(parents=True)
            (staged / name / "__init__.py").touch()

    monkeypatch.setattr(desktop_skills.subprocess, "run", fake_installer)
    with pytest.raises(OSError):
        desktop_skills.install("ocr")
    assert not installed("ocr")
    desktop_skills.install("ocr")
    desktop_skills.install("ocr")
    assert installed("ocr") and len(attempts) == 2


def test_mcp_routing_no_devices(monkeypatch):
    enable("hands", "clipboard", "multiclick", "annotate")
    assert "停止" in run("关闭手势")[0]
    assert skills.match("开启手势")[1] == ""
    assert skills.match("多点点击 20,10;30,40")[1] == "20,10;30,40"
    assert skills.match("剪贴板助手 去重")[1] == "去重"
    windows_executor.capture_windows_screen.assert_not_called()
    fake = Mock(return_value=NS(jpeg_bytes=b"stub"))
    monkeypatch.setattr(windows_executor, "capture_windows_screen", fake)
    assert run("标注区域 10,20,60,80 标签")[1] == [{"box": [.1,.2,.6,.8], "text": "标签"}]
    fake.assert_called_once_with(max_edge=4096, jpeg_quality=95)
    with pytest.raises(skills.SkillError, match="百分比"):
        run("/mark 40,10,30,90")


@pytest.mark.skipif(not installed("ocr") or not Path("C:/Windows/Fonts/msyh.ttc").exists(), reason="optional RapidOCR + YaHei")
def test_mcp_precision_and_translation(monkeypatch):
    enable("ocr", "reader", "annotate")
    im = Image.new("RGB", (1200, 500), "white")
    draw = ImageDraw.Draw(im)
    font = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 32)
    draw.text((80, 110), "Hello Windows 你好世界", font=font, fill="black")
    draw.text((80, 200), "Saving energy makes our city cleaner.", font=font, fill="black")
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=95)
    monkeypatch.setattr(windows_executor, "capture_windows_screen", lambda **kw: NS(jpeg_bytes=buf.getvalue()))
    text, notes = run("识别屏幕文字")
    assert "你好世界" in text and "energy" in text and not notes
    text, _ = run("/ocr 0,0,100,35")
    assert "你好世界" in text and "energy" not in text
    label, notes = run("框选文字 energy|能源")
    assert label == "能源"
    x, y, r, b = notes[0]["box"]
    assert .11 < x < .22 and .21 < r < .31 and .35 < y < b < .54

    async def stream(messages):
        candidates = json.loads(messages[-1]["content"])["paragraphs"]
        index = next(i for i, line in candidates if "energy" in line and "cleaner" in line)
        yield json.dumps({"index": index, "translation": "节约能源"})

    assert run("框选翻译 energy", NS(stream_fast_action=stream))[0] == "节约能源"


def test_boxes_and_drag(monkeypatch):
    monkeypatch.setattr(vision, "select_region", lambda: [.2, .3, .7, .8])
    assert vision.annotate("手选 名称", "")["regions"] == [{"box": [.2, .3, .7, .8], "text": "名称"}]
    assert vision.rectangle([(150, 35), (-10, 90)], 100, 70) == [0, 35, 100, 70]
    line = {"text": "A B", "chars": [[0, 0, 5, 10], [10, 0, 20, 10]], "box": [0, 0, 20, 10]}
    assert vision.keyword_regions([line]*8, "b", (20, 10)) == [{"box": [.5, 0, 1, 1]}]*6
    line["chars"] = []
    assert vision.keyword_regions([line], "b", (20, 10)) == [{"box": [0, 0, 1, 1]}]


def test_wrapped_phrase():
    def row(text, y):
        return dict(text=text, box=[0, y, len(text)*10, y+10],
                    chars=[[i*10, y, i*10+10, y+10] for i in range(len(text))])
    rows = [row("Use clean", 0), row("energy now", 15)]
    assert vision.keyword_regions(rows, "clean energy", (100, 100)) == [
        {"box": [0, 0, .9, .25], "line_boxes": [[.4, 0, .9, .1], [0, .15, .6, .25]]}]
    assert not vision.keyword_regions([rows[0], row("energy", 40)], "clean energy", (100, 100))


def test_hold_and_hand_poses():
    points = [NS(x=.5, y=.5) for _ in range(21)]
    points[0].y = .85
    for tip in (8, 12, 16, 20):
        points[tip].y = .65
    assert hands.direction(points) == 0
    points[8].y = .30
    assert hands.direction(points) == -1
    points[12].y = .30
    assert hands.direction(points) == 1
    points[16].y = .30
    assert hands.direction(points) == 0
    points[16].y = 1.2
    assert hands.direction(points) == 0
    h = hands.Hold()
    assert [h.step(-1, t) for t in (0,.2,.5,.55,.85,1,1.6)] == [0,0,-1,0,0,-1,0]
    assert not h.step(1, 1.8) and not h.step(0, 2.0) and not h.step(1, 2.1)


def test_no_camera_without_confirmation(monkeypatch):
    monkeypatch.setattr(hands, "use_packages", Mock(side_effect=AssertionError))
    monkeypatch.setattr(hands.tk, "Tk", Mock())
    monkeypatch.setattr(hands.messagebox, "askokcancel", lambda *a, **kw: False)
    monkeypatch.setitem(sys.modules, "cv2", NS(VideoCapture=Mock(side_effect=AssertionError)))
    monkeypatch.setitem(sys.modules, "mediapipe", NS())
    assert "取消" in hands.hands("")


def test_failed_camera_is_released(monkeypatch):
    camera = Mock()
    camera.isOpened.return_value = False
    root = Mock()
    monkeypatch.setattr(hands, "use_packages", lambda _: None)
    monkeypatch.setattr(hands.tk, "Tk", lambda: root)
    monkeypatch.setattr(hands.tk, "Label", Mock())
    monkeypatch.setattr(hands.tk, "Button", Mock())
    monkeypatch.setattr(hands.messagebox, "askokcancel", lambda *a, **kw: True)
    monkeypatch.setitem(sys.modules, "cv2", NS(VideoCapture=lambda *a: camera, CAP_DSHOW=1))
    monkeypatch.setitem(sys.modules, "mediapipe", NS())
    with pytest.raises(InputError, match="摄像头"):
        hands.hands("")
    camera.release.assert_called_once()
    root.destroy.assert_called_once()


def test_concurrent_click_groups():
    coords = multiclick.parse_points("1,20;2,30；1，40", 100, 100)
    gate = threading.Barrier(2, timeout=3)
    received = {1: [], 2: []}

    def click(window, pos):
        if not received[window]:
            gate.wait()
        received[window].append(pos)
        return True

    fake = NS(resolve=lambda pt: pt, click=click)
    assert multiclick.dispatch(fake, coords, coords) == 3
    assert received == {1: [20, 40], 2: [30]}
    with pytest.raises(InputError, match="已改变"):
        multiclick.dispatch(fake, coords, coords[::-1])
    assert received == {1: [20, 40], 2: [30]}


@pytest.mark.parametrize("query", ["1,2;1,2", "100,2;0,0", "-1,2", "bad", ";".join(f"1,{n}" for n in range(9))])
def test_bad_points(query):
    with pytest.raises(InputError):
        multiclick.parse_points(query, 100, 100)


def test_clipboard_formats():
    assert clipboard.transform(" a\n\n b\n a ", "去重") == "a\nb"
    assert clipboard.transform(" a   b\n c", "合并") == "a b c"
    assert clipboard.transform("abc", "大写") == "ABC"
    assert clipboard.transform('{"值": 1}', "压缩 JSON") == '{"值":1}'
    assert clipboard.transform("x\ty\n3\t4|5", "表格") == "| x | y |\n| --- | --- |\n| 3 | 4\\|5 |"
    assert clipboard.transform('x,y\n"a,b",c', "markdown").endswith("| a,b | c |")
    with pytest.raises(InputError):
        clipboard.transform("{oops", "json")
    with pytest.raises(InputError):
        clipboard.transform('{"x":1,"x":2}', "json")


@pytest.mark.parametrize("confirm,changed", [(False, False), (True, True), (True, False)])
def test_clipboard_confirmation(monkeypatch, confirm, changed):
    fake = Mock()
    fake.clipboard_get.side_effect = [" private ", "new" if changed else " private "]
    monkeypatch.setattr(clipboard.tk, "Tk", lambda: fake)
    monkeypatch.setattr(clipboard.messagebox, "askyesno", lambda *a, **kw: confirm)
    assert "private" not in clipboard.clipboard("")
    if confirm and not changed:
        fake.clipboard_append.assert_called_once_with("private")
    else:
        fake.clipboard_clear.assert_not_called()
    fake.destroy.assert_called_once()


def test_primary_screen_not_first(monkeypatch):
    monkeypatch.setenv("MINISKYDIVE_ALLOW_MSS_SIM", "1")
    monkeypatch.setattr(windows_executor, "enable_windows_dpi_awareness", lambda: None)
    monkeypatch.setattr(windows_executor, "get_windows_primary_bounds", lambda: (0, 0, 2, 2))
    primary = {"left": 0, "top": 0, "width": 2, "height": 2}
    grab = Mock(return_value=NS(size=(2, 2), bgra=bytes(16)))
    monitors = [{}, {"left": -1920, "top": 0}, primary]
    monkeypatch.setitem(sys.modules, "mss", NS(mss=lambda: nullcontext(NS(monitors=monitors, grab=grab))))
    _capture()
    grab.assert_called_once_with(primary)
