"""Exercise task planning and subtitles without a live model or desktop interaction."""
import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from skydive_agent import windows_skills as skills
from skydive_agent.actions.parser import LineActionParser
from skydive_agent.agent.planner import Plan, complex_request
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.skydive_session import SkydiveAppSession
from skydive_agent.audio.asr import MockASR
from skydive_agent.actions.executor import DryRunExecutor
from skydive_agent.config import AppConfig, VADConfig
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ScreenFrame
from windows import pet_bubbles
from windows.miniskydive_win import MiniSkydiveWindowsClient


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))


def test_stream_lifetime_and_fifo():
    parser = LineActionParser()
    parser.feed('type "not for display')
    assert not parser.speech_preview
    parser.feed('"\nsay "中文')
    assert parser.speech_preview == "中文"
    s = pet_bubbles.Stack()
    s.update("task.updated", {"state":"active", "task_id":"1"}, 0)
    for n in range(5):
        parser.feed("字")
        s.update("say.preview", parser.speech_preview, n)
    s.expire(100)
    assert len(s.items) == 1 and s.items[0].text == "中文字字字字字"
    s.update("say", "完整内容", 100)
    s.update("say", "处理完成", 101)
    s.update("task.outcome", {"task_id":"1"}, 102)
    assert s.items[0].text == "完整内容\n处理完成"
    assert s.items[0].alpha(131) == 1
    assert 0 < s.items[0].alpha(132.25) < 1
    s.expire(133)
    assert not s.items
    for i in range(4):
        s.update("say", str(i), 134+i)
    assert [i.text for i in s.items] == ["1", "2", "3"]


def test_subtitles_fit_negative_monitor(monkeypatch):
    b = pet_bubbles.Bubbles(None, 1.25)
    monkeypatch.setattr(pet_bubbles, "monitor_area", lambda _: (-1600, 0, 0, 900))
    b.present = Mock()
    for i in range(3):
        b.update("say", "英文 mixed text 测试" * 60, i)
    for i in range(10):
        b.tick((-180, 648, 0, 850), 4+i*.04)
    img, x, y = b.present.call_args.args
    assert -1600 <= x < x+img.width <= 0 and 0 <= y < y+img.height <= 648
    assert not img.getpixel((0, 0))[-1]
    b.tick((-1580, 0, -1400, 160), 6)
    assert b.present.call_args.args[2] > 160


def test_update_deferred_and_periodic():
    client = object.__new__(MiniSkydiveWindowsClient)
    client.auto_update_check = True
    client.root = Mock()
    client.panel = Mock(downloaded=None)
    client._poll_release()
    client.panel.check_updates.assert_called_once()
    assert client.root.after.call_args.args[0] == 1800000
    client.stop_flag = NS(is_set=lambda: False)
    client.panel.downloaded = ("setup", "digest")
    client.panel.chat.active = True
    client._resume_update()
    client.panel.install_update.assert_not_called()
    client.panel.chat.active = client.panel.saving = False
    client.root.after.call_args.args[1]()
    client.panel.install_update.assert_called_once_with(client.panel.downloaded)


def test_mcp_choices_and_supplement(monkeypatch):
    assert complex_request("打开浏览器然后统计网页字数")
    assert not complex_request("打开浏览器")
    for item in skills.discover()[0]:
        if item.manifest.id in ("ocr", "word-count"):
            skills.toggle(item)

    async def scenario():
        plan = Plan("识别屏幕然后统计字数")
        calls = []
        async def tool(match, llm, confirmed):
            assert confirmed
            calls.append(match[0].manifest.id)
            return ("示例" if len(calls) == 1 else "两个字"), []
        monkeypatch.setattr(skills, "run_skill", tool)
        async def reflect(messages):
            n = len(calls)
            return LLMCallResult(json.dumps({"steps":["识别", "统计", "复核"], "completed":n,
                                             "tool":[1,2,0][n], "query":"示例" if n else "",
                                             "facts":["示例"] if n else []}))
        rt = NS(llm=NS(reflect_low_thinking=reflect), _resume_event=asyncio.Event(), _emit=AsyncMock())
        rt._resume_event.set()
        await plan.advance(rt)
        assert calls == ["ocr","word-count"]
        plan.supplement("只计算汉字")
        assert plan.completed == 0 and "只计算汉字" in plan.context() and "两个字" in plan.context()
    asyncio.run(scenario())


def test_scoped_voice_permission_and_refusal():
    async def scenario():
        item = next(s for s in skills.discover()[0] if s.manifest.id == "hands")
        plan = Plan("滚动")
        runtime = NS(_emit=AsyncMock())
        for allow in (True, False):
            job = asyncio.create_task(plan.authorize(runtime, item, ""))
            await asyncio.sleep(0)
            code = plan.pending[0]
            assert not plan.respond("同意") and not plan.respond("不要授权"+code)
            assert plan.respond("授权 " + code if allow else "拒绝")
            assert await job is allow
            assert not plan.respond("授权"+code)
    asyncio.run(scenario())


def test_replan_cancels_old_execution_and_streams(tmp_path):
    async def scenario():
        cfg = AppConfig(vad=VADConfig(backend="energy"))
        cfg.agent.device_target = "windows"
        cfg.context.runs_dir = str(tmp_path)
        cfg.context.persistent_desktop_memory = False
        started = asyncio.Event()
        requests = []
        class Fake:
            last_usage = {}
            last_ttft_ms = 0
            async def reflect_low_thinking(self, messages):
                if messages[0]["content"].startswith("Plan a desktop"):
                    requests.append(messages[1]["content"])
                    return LLMCallResult('{"steps":["搜集","核价"],"completed":0,"facts":["产品A"]}')
                return LLMCallResult('{"task_completed":true,"should_continue":false,"next_action_plan":""}')
            async def stream_fast_action(self, messages):
                if len(requests) == 1:
                    started.set()
                    await asyncio.Event().wait()
                yield 'say "已经'
                yield '完成"\ndone "ok"\n'
            async def aclose(self):
                pass
        base = SkyDiveRuntime(cfg, asr=MockASR(), llm=Fake(), executor=DryRunExecutor())
        ws = AsyncMock()
        ws.client = NS(host="127.0.0.1")
        ws.headers = {}
        session = SkydiveAppSession(ws, base)
        rt = session.runtime
        rt._frame_provider = None
        rt._fresh_frame_provider = lambda seq: ScreenFrame(b"synthetic", 2, 2, seq)
        rt.cfg.agent.auto_capture_screen = False
        try:
            await session.handle_json(json.dumps({"type":"session.create", "data":{
                "mode":"drive","capabilities":["windows_skills_v1","task_plan_v1","pet_subtitles"]}}))
            await session._start_task("对比电脑价格", source="text")
            await asyncio.wait_for(started.wait(), 3)
            tid = session._active_task_id
            await session.handle_json(json.dumps({"type":"task.amend","data":{"task_id":tid,"text":"预算6000"}}))
            assert session._active_task_id == tid
            result = await asyncio.wait_for(rt._active_task, 4)
            assert result["status"] == "completed"
            assert "产品A" in requests[1] and "预算6000" in requests[1]
            events = [json.loads(call.args[0]) for call in ws.send_text.await_args_list]
            assert any(e["type"] == "say.preview" and e["data"]["text"] == "已经" for e in events)
            assert any(e["type"] == "task.plan" and e["data"]["completed"] == 2 for e in events)
        finally:
            await rt.aclose()
            await base.aclose()
    asyncio.run(scenario())
