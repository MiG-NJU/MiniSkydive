"""No credentials, desktop input or model service required."""

import asyncio
import json
from collections import Counter

import pytest
from PIL import Image, ImageDraw

from benchmarks.windows_click.core import (
    cases,
    inside,
    messages,
    predict,
    score,
    summary,
)
from benchmarks.windows_click.desktop import PAGE, Halt, locate
from benchmarks.windows_click.layers import ClickGate
from benchmarks.windows_click.report import compare_rows, report
from skydive_agent.config import AppConfig
from skydive_agent.types import ActionCommand, ScreenFrame


@pytest.mark.parametrize("n", [1, 10, 17, 100, 101])
def test_cases(n):
    rows = list(cases(n, 42))
    assert rows == list(cases(101, 42))[:n]
    assert len({r["id"] for r in rows}) == n
    counts = Counter((r["kind"], r["level"]) for r in rows)
    assert max(counts.values()) - min(counts.values()) <= 1
    assert len(counts) == min(n, 10)


@pytest.mark.parametrize(
    "mode,line,expected",
    [
        ("normalized", "click 500 500", True),
        ("pixel", "click 50 25", True),
        ("pixel", "click 101 51", False),
        ("normalized", "click 1001 10", False),
        ("pixel", "click 1 2\nclick 50 25", False),
        ("pixel", "missing", False),
    ],
)
def test_grounding(mode, line, expected):
    cfg = AppConfig().agent
    cfg.coord_space = mode
    model = ScreenFrame(b"", 101, 51)
    row = {"shape": "circle", "box": [95, 45, 10, 10]}
    assert not inside(row, [95, 45])
    predict(row, line, ScreenFrame(b"", 201, 101), model, cfg)
    assert row["hit"] == expected
    assert row["adjusted_hit"] == expected
    query = messages(model, "click square", mode)
    assert len(query) == 2 and query[1]["content"][1]["text"] == "click square"
    assert "offset" not in str(query)


def test_mapping_rejects_obstruction():
    img = Image.new("RGB", (1000, 800), "white")
    marks = [(100, 80), (900, 80), (500, 400), (100, 720), (900, 720)]
    for x, y in marks:
        ImageDraw.Draw(img).rectangle([x - 8, y - 8, x + 8, y + 8], fill="#fb03cf")
    assert locate(img, marks, 1) == (0, 0)
    ImageDraw.Draw(img).rectangle([480, 380, 520, 420], fill="white")
    with pytest.raises(Halt):
        locate(img, marks, 1)


@pytest.mark.parametrize("success_at,expected", [(1, 1), (2, 2), (9, 3)])
def test_gate(success_at, expected):
    class FakePage:
        size = (100, 100)
        count = 0

        async def click(self, p):
            self.count += 1
            return {"hit": True, "passed": self.count == success_at}

    async def exercise():
        page = FakePage()
        row = {"layer": "L3", "attempts": [], "ms": 30}
        gate = ClickGate(row, page, AppConfig())
        model = ScreenFrame(b"", 100, 100)
        assert not (await gate.execute(ActionCommand("open_app", {}, ""), model)).ok
        for _ in range(4):
            await gate.execute(ActionCommand("click", {"x": 4, "y": 4}, ""), model)
        assert page.count == expected
        score(row)
        assert row["hit"] and row["success"] == (success_at <= 3)
        assert row["first_success"] == (success_at == 1)

    asyncio.run(exercise())


def test_summary():
    timeout = {"layer": "L3", "attempts": [], "ms": 10, "reason": "timeout"}
    score(timeout)
    other = {"layer": "L3", "attempts": [{}, {"passed": True}], "ms": 20}
    score(other)
    s = summary([timeout, other, {"invalid": "focus"}], 4)
    assert (s["valid"], s["invalid"], s["unrun"]) == (2, 1, 1)
    assert s["hit"] == 0 and s["success"] == s["timeout"] == s["recovery"] == 0.5
    miss = {"layer": "L1", "events": [], "ms": 0}
    score(miss)
    assert summary([miss], 1)["error"] is None


def test_compare():
    r = {"layer": "L2", "id": "a", "hit": True}
    current = {"rows": [r]}
    assert compare_rows(current, {"rows": [dict(r, hit=False), dict(r, id="b")]}) == [
        "L2 b"
    ]
    assert r["change"] == "进步"


def test_page_and_report(tmp_path):
    pw = pytest.importorskip("playwright.sync_api")
    with pw.sync_playwright() as app:
        try:
            browser = app.chromium.launch()
        except pw.Error as exc:
            if "Executable doesn't exist" in str(exc):
                pytest.skip("install playwright chromium --only-shell")
            raise
        page = browser.new_page(offline=True)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(PAGE.as_uri() + "#run")
        assert page.locator("header strong").inner_text() == "Skydive Arena"
        assert page.locator("#next").is_hidden()
        assert page.locator("#reset").is_hidden()
        for w, h in [(720, 540), (1366, 768)]:
            page.set_viewport_size({"width": w, "height": h})
            for c in cases(101, 42):
                data = page.evaluate("c=>arena.show(c)", c)
                assert data == page.evaluate("c=>arena.show(c)", c)
        page.mouse.click(12, 12)
        assert not page.evaluate("arena.read().passed")
        x, y, w, h = data["box"]
        page.mouse.click(x + w / 2, y + h / 2)
        assert page.evaluate("arena.read().passed")
        row = dict(c, **data, layer="L2", hit=True, attempts=[], ms=1)
        m = {
            "layers": ["L2"],
            "model": "</script>",
            "summary": {"L2": summary([row], 1)},
        }
        (tmp_path / "run.json").write_text(json.dumps(m))
        (tmp_path / "cases.jsonl").write_text(json.dumps(row))
        report(tmp_path)
        page.goto((tmp_path / "report.html").as_uri())
        page.locator("tbody tr").click(timeout=3000)
        assert page.locator("#detail").is_visible()
        page.locator("#detail button").click()
        page.locator(".track button").first.click()
        assert page.locator("#detail").is_visible()
        page.locator("#detail button").click()
        page.locator("input").fill("no-such-case")
        assert page.locator("#empty").is_visible()
        page.goto(PAGE.as_uri())
        assert page.locator("footer").bounding_box()["y"] < page.viewport_size["height"]
        page.locator("#steps button").last.click()
        assert "10 / 10" in page.locator("#brief small").inner_text()
        page.locator("#reset").click()
        assert "01 / 10" in page.locator("#brief small").inner_text()
        assert not errors
        browser.close()


def test_single_request_and_no_history(monkeypatch):
    from benchmarks.windows_click import layers

    calls = []

    class Model:
        def __init__(self, cfg):
            self.last_usage = {"total_tokens": 42}

        async def stream_fast_action(self, query):
            calls.append(query)
            yield "click 40 40"

        async def aclose(self):
            pass

    monkeypatch.setattr(layers, "UnifiedDualModeLLM", Model)
    row = {"instruction": "target", "box": [30, 30, 20, 20], "shape": "rect"}
    asyncio.run(layers.grounding(row, AppConfig(), Image.new("RGB", (100, 100))))
    assert len(calls) == 1 and len(calls[0]) == 2
    assert row["hit"] and row["adjusted_hit"] and row["tokens"] == 42


def test_case_isolation_and_stop(monkeypatch):
    from pathlib import Path

    from benchmarks.windows_click import layers

    paths = []
    gates = []

    class Runtime:
        def __init__(self, cfg, **kwargs):
            assert not cfg.context.persistent_desktop_memory
            assert not cfg.context.restore_recent_memory
            assert not cfg.agent.allow_slow_bash
            paths.append(Path(cfg.context.runs_dir))
            gates.append(kwargs["executor"])

        async def submit_text(self, text):
            return {"status": "done"}

        async def aclose(self):
            pass

    class Desktop:
        def check(self):
            pass

    monkeypatch.setattr(layers, "SkyDiveRuntime", Runtime)
    for _ in range(2):
        asyncio.run(
            layers.agent(
                {"instruction": "x", "attempts": []},
                AppConfig(),
                Desktop(),
                Image.new("RGB", (80, 80)),
            )
        )
    assert paths[0] != paths[1] and not any(path.exists() for path in paths)
    assert all(g.done.is_set() for g in gates)


def test_l1_offset_and_missing_event():
    row = {
        "layer": "L1",
        "point": [39, 40],
        "box": [30, 30, 20, 20],
        "events": [{"type": "pointerdown"}],
        "hit": True,
    }
    score(row)
    assert row["error"] == 1 and row["dx"] == -1 and row["hit"]
    row["events"] = []
    score(row)
    assert not row["hit"]
