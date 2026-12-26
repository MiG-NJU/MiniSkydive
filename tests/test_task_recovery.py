import asyncio
import json
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from skydive_agent.actions.executor import DryRunExecutor
from skydive_agent.agent.planner import Plan, complex_request
from skydive_agent.agent.policy import TaskPolicy
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.agent.tasks import TaskShelf, WEEK
from skydive_agent.api.skydive_session import SkydiveAppSession
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ScreenFrame


@pytest.mark.parametrize("goal,mode,plan", [
    ("查三家酒店，按价格排序，做成表格", "deep", True),
    ("打开浏览器查天气，把结果发给我", "deep", True),
    ("打开记事本", "speed", False),
    ("什么是 Excel？", "speed", False),
    ("解释一下什么是数据分析", "speed", False),
    ("读取上次的报告", "standard", False),
])
def test_route(goal, mode, plan):
    p = TaskPolicy("auto", goal, complex_request(goal))
    assert p.key == mode and p.plan == plan


def test_expiry_and_privacy(tmp_path):
    path = tmp_path/"jobs.sqlite3"
    s = TaskShelf(path)
    job = s.make("测试", "deep")
    p = Plan("测试")
    p.facts = ["结果A", "密码 123456"]
    p.pending = ("777", object())
    s.snapshot(p, None)
    s.before("保存文件")
    s.close()
    s = TaskShelf(path)
    row, = s.available()
    assert row["id"] == job["id"] and row["inflight"] == "保存文件"
    assert "123456" not in str(row) and "pending" not in row and "结果A" in str(row)
    s.db.execute("UPDATE jobs SET stamp=?", (time.time()-WEEK-1,))
    assert not s.available()
    s.close()


def test_expanding_budget(monkeypatch):
    async def run():
        from skydive_agent import windows_skills as skills
        item = next(s for s in skills.discover()[0] if s.manifest.id == "ocr")
        from dataclasses import replace
        monkeypatch.setattr(skills, "discover", lambda: ([replace(item, enabled=True)], []))
        calls = []
        async def tool(match, llm, confirmed):
            calls.append(match[1])
            return "data " + match[1], []
        monkeypatch.setattr(skills, "run_skill", tool)

        async def reflect(messages):
            return LLMCallResult(json.dumps(dict(steps=["读取","验证"],completed=0,
                                                tool=int(len(calls)<65),query=str(len(calls)))))
        rt = NS(llm=NS(reflect_low_thinking=reflect), _resume_event=asyncio.Event(),
                policy=TaskPolicy("autonomous","读取",True), _emit=AsyncMock())
        rt._resume_event.set()
        p = Plan("读取")
        await p.advance(rt)
        assert p.calls == 65 and not p.denied and rt.policy.tool_limit > 60
        calls.clear()
        monkeypatch.setattr(skills, "run_skill", AsyncMock(return_value=("same", [])))
        p = Plan("读取")
        rt.llm.reflect_low_thinking = AsyncMock(side_effect=[
            LLMCallResult(json.dumps(dict(steps=["读"], completed=0, tool=1, query=str(n)))) for n in range(9)])
        await p.advance(rt)
        assert p.denied and p.calls == 4
    asyncio.run(run())


class Fake:
    last_usage = {}
    last_ttft_ms = 0

    def __init__(self):
        self.waiting = asyncio.Event()
        self.allow = asyncio.Event()
        self.prompts = []

    async def reflect_low_thinking(self, messages):
        if messages[0]["content"].startswith("Plan a desktop"):
            self.prompts.append(str(messages))
            return LLMCallResult('{"steps":["查酒店","排序"],"completed":0,"facts":["已有A酒店"]}')
        return LLMCallResult('{"task_completed":true,"should_continue":false,"next_action_plan":""}')

    async def stream_fast_action(self, messages):
        self.waiting.set()
        await self.allow.wait()
        yield 'say "ok"\ndone "ok"\n'


async def session(tmp_path, model):
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.context.runs_dir = str(tmp_path)
    cfg.agent.device_target = "windows"
    cfg.agent.auto_capture_screen = False
    base = SkyDiveRuntime(cfg, llm=model, asr=MockASR(), executor=DryRunExecutor())
    ws = AsyncMock()
    ws.client, ws.headers = NS(host="127.0.0.1"), {}
    s = SkydiveAppSession(ws, base)
    s.runtime.executor = DryRunExecutor()
    s.runtime._frame_provider = None
    s.runtime._fresh_frame_provider = lambda seq: ScreenFrame(b"synthetic", 2, 2, seq)
    await s.handle_json(json.dumps({"type":"session.create", "data":{
        "mode":"drive","capabilities":["windows_skills_v1","task_plan_v1","task_shelf_v1"]}}))
    return s


def test_reconnect_requires_permission(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA",str(tmp_path))
    async def run():
        model = Fake()
        s = await session(tmp_path,model)
        await s._start_task("查三家酒店，按价格排序，做成表格",source="text")
        await asyncio.wait_for(model.waiting.wait(),4)
        rt = s.runtime
        rt.plan.supplement("预算500")
        rt.shelf.snapshot(rt.plan, rt.policy)
        rt.shelf.before("保存")
        await rt.aclose()
        model = Fake()
        s = await session(tmp_path,model)
        assert len(s.saved_tasks) == 1 and not model.prompts and s.runtime.is_idle
        await s._route_final_voice("恢复任务一")
        assert s.runtime.is_idle
        model.allow.set()
        await s._route_final_voice("已核对，恢复任务一")
        result = await asyncio.wait_for(s.runtime._active_task,5)
        assert result["status"] == "completed"
        assert "预算500" in model.prompts[0] and "已有A酒店" in model.prompts[0]
        assert not s.runtime.shelf.available()
        await s.runtime.aclose()
    asyncio.run(run())


def test_serial_queue(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA",str(tmp_path))
    async def run():
        model = Fake()
        s = await session(tmp_path,model)
        await s._start_task("对比两家酒店",source="text")
        await asyncio.wait_for(model.waiting.wait(),4)
        first = s.runtime._active_task
        await s._route_final_voice("排队，对比两家餐厅")
        assert len(s.runtime.shelf.queue) == 1 and s.runtime._active_task is first
        model.allow.set()
        await asyncio.wait_for(first,4)
        for _ in range(100):
            if s.runtime._active_task is not first and s.runtime.is_idle:
                break
            await asyncio.sleep(.02)
        assert len(model.prompts) == 2 and "餐厅" in model.prompts[1]
        assert not s.runtime.shelf.queue and not s.runtime.shelf.available()
        await s.runtime.aclose()
    asyncio.run(run())



def test_pause_cancel_and_restart_queue(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    async def run():
        m = Fake()
        s = await session(tmp_path, m)
        await s._start_task("对比两家餐厅", source="text")
        await asyncio.wait_for(m.waiting.wait(), 4)
        await s._route_final_voice("加入队列，打开记事本")
        await s.handle_json(json.dumps({"type":"task.checkpoint","data":{"task_id":s._active_task_id}}))
        assert s.runtime.is_idle and len(s.saved_tasks) == 2
        assert not s.runtime.shelf.queue
        await s.runtime.aclose()
        m = Fake()
        s = await session(tmp_path, m)
        assert not m.prompts and s.runtime.is_idle
        job = next(j for j in s.saved_tasks if "餐厅" in j["goal"])
        await s.handle_json(json.dumps({"type":"task.resume","data":{"id":job["id"]}}))
        await asyncio.wait_for(m.waiting.wait(), 4)
        await s.handle_json('{"type":"computer.input.nack","data":{"scope":"user"}}')
        assert [j["goal"] for j in s.saved_tasks] == ["打开记事本"]
        await s.handle_json(json.dumps({"type":"task.discard","data":{"id":s.saved_tasks[0]["id"]}}))
        assert s.saved_tasks == []
        await s.runtime.aclose()
    asyncio.run(run())


def test_priority_rechecks_focus(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    class TwoSteps(Fake):
        calls = 0
        async def stream_fast_action(self, messages):
            self.calls += 1
            if self.calls == 1:
                self.waiting.set()
                await self.allow.wait()
                yield "click 1 1\n"
            else:
                assert "changed focus" in str(messages[-1])
                yield 'done "finished"\n'
    async def run():
        m = TwoSteps()
        s = await session(tmp_path, m)
        rt = s.runtime
        executed = []
        async def execute(cmd, frame):
            executed.append(cmd.verb)
            return await DryRunExecutor().execute(cmd, frame)
        rt.executor.execute = execute
        await s._start_task("整理报告", source="text")
        await asyncio.wait_for(m.waiting.wait(), 4)
        await s._route_final_voice("插队，打开记事本")
        m.allow.set()
        result = await asyncio.wait_for(rt._active_task, 5)
        assert result["status"] == "completed", result.get("error")
        assert executed == ["click", "open_app", "done"]
        assert not rt.shelf.queue
        await rt.aclose()
    asyncio.run(run())


def test_automatic_upgrade(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    class Escalation(Fake):
        async def stream_fast_action(self, messages):
            if not self.prompts:
                yield 'escalate "need plan"\n'
            else:
                yield 'done "ok"\n'
        async def reflect_low_thinking(self, messages):
            if messages[0]["content"].startswith("Plan a desktop") or self.prompts:
                return await super().reflect_low_thinking(messages)
            return LLMCallResult('{"task_completed":false,"should_continue":true,"next_action_plan":"verify"}')
    async def run():
        s = await session(tmp_path, Escalation())
        await s._start_task("点击蓝色图标", source="text")
        rt = s.runtime
        assert rt.policy.key == "speed"
        result = await asyncio.wait_for(rt._active_task, 5)
        assert result["status"] == "completed" and rt.policy.key == "standard"
        assert rt.policy.steps == 2 and rt.memory.effective_max_tokens == 65536
        await rt.aclose()
    asyncio.run(run())
