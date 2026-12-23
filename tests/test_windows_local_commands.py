"""Windows local routing tests use stubs only. Never launch apps or inject keys."""
from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from starlette.testclient import TestClient

from skydive_agent.actions import windows_executor
from skydive_agent.actions.executor import DryRunExecutor
from skydive_agent.actions.local_windows import defer_windows_partial, match_windows_command
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.server import create_app
from skydive_agent.api.skydive_session import SkydiveAppSession
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig
from skydive_agent.types import ActionResult


@pytest.mark.parametrize(("text", "expected"), [
    ("请帮我打开一下记事本。", 'open_app "Notepad"'),
    ("帮我打开文件资源管理器", 'open_app "Explorer"'),
    ("打开 VS Code！", 'open_app "Visual Studio Code"'),
    ("打开计算器吧，谢谢。", 'open_app "Calculator"'),
    ("打开 系统 设置", 'open_app "Settings"'),
    ("打开任务管理器", 'open_app "Task Manager"'),
    ("启动画图", 'open_app "Paint"'),
    ("打开微信", 'open_app "WeChat"'),
    ("Please open the calculator.", 'open_app "Calculator"'),
    ("打开ＧｉｔＨｕｂ。", 'open_url "https://github.com"'),
    ("打开 B 站", 'open_url "https://www.bilibili.com"'),
    ("请调高音量", "press volume_up"),
    ("把音量调小一点", "press volume_down"),
    ("切换静音", "press volume_mute"),
    ("下一首", "press media_next"),
    ("previous track", "press media_prev"),
])
def test_allowlist(text, expected):
    cmd = match_windows_command(text)
    assert cmd and cmd.raw == expected
    assert defer_windows_partial(text)
    if cmd.verb == "press":
        assert windows_executor.resolve_windows_vk(cmd.args["keys"][0]) is not None
    if cmd.verb == "open_app":
        assert cmd.args["text"].lower() in windows_executor.WINDOWS_APP_ALIASES


@pytest.mark.parametrize("text", [
    "不要打开记事本", "怎么打开计算器", "打开记事本？", "打开记事本然后写入hello",
    "打开计算器和画图", "打开浏览器搜索股票", "打开百度.com", "打开百度;关闭窗口",
    "打开记事本\n按回车", "打开 C:\\Test.exe", "打开 cmd", "关闭所有窗口", "调高音量到100%",
    "Please don't open notepad", "open firefox --private-window", "volume up and next track",
])
def test_not_a_local_command(text):
    assert match_windows_command(text) is None


def runtime(tmp_path, executor):
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.device_target = "windows"
    cfg.context.runs_dir = str(tmp_path)
    cfg.context.persistent_desktop_memory = False
    cfg.agent.reflect_mode = "always"
    return SkyDiveRuntime(cfg, executor=executor, asr=MockASR("打开记事本"), llm=object(),
                          frame_provider=lambda _: pytest.fail("unexpected screenshot"))


def test_local_command_skips_inference_capture_and_reflection(tmp_path):
    async def run():
        executor = DryRunExecutor()
        rt = runtime(tmp_path, executor)
        for source in ("voice", "text", "ws_text"):
            result = await rt.submit_text("打开记事本", source=source)
            assert result["local"] and result["status"] == "completed"
            assert result["steps"][0]["actions"][0]["simulated"] and rt.is_idle
        assert [c.verb for c in executor.executed] == ["open_app"] * 3
        events = [json.loads(s) for s in rt.history.events_path.read_text(encoding="utf8").splitlines()]
        assert sum(e.get("outcome") == "local_finished" for e in events) == 3
        assert not any(e["kind"] in ("reflection", "screenshot") for e in events)
        rt._run_goal = AsyncMock(return_value={"status": "model"})
        for text in ("打开记事本然后写入hello", "不要打开画图"):
            assert (await rt.submit_text(text))["status"] == "model"
        rt.cfg.agent.device_target = "android"
        assert (await rt.submit_text("打开记事本"))["status"] == "model"
        rt.cfg.agent.device_target = "windows"
        rt.cfg.agent.windows_local_commands = False
        assert (await rt.submit_text("打开记事本"))["status"] == "model"
        assert rt._run_goal.await_count == 4
        await rt.aclose()

    asyncio.run(run())


def test_failure_not_repeated_by_model(tmp_path):
    async def run():
        executor = AsyncMock()
        executor.execute.return_value = ActionResult(match_windows_command("打开微信"), ok=False, error="not installed")
        rt = runtime(tmp_path, executor)
        result = await rt.submit_text("打开微信")
        assert result["status"] == "error" and result["local"]
        executor.execute.assert_awaited_once()
        assert rt.is_idle
        await rt.aclose()

    asyncio.run(run())


def test_voice_partial_then_final_and_consent(tmp_path):
    async def run():
        base = runtime(tmp_path, DryRunExecutor())
        session = SkydiveAppSession(AsyncMock(), base)
        rt = session.runtime
        fake = DryRunExecutor()
        session._wire_executor._local_executor = Mock(return_value=fake)
        rt.vad = SimpleNamespace(in_speech=True)
        rt.submit_partial_speech = AsyncMock()
        await session.handle_json(json.dumps({"type": "session.create", "data": {"mode": "drive", "drive_consent": True}}))
        session._spawn_partial_asr_job(b"\x00\x00", session._utterance_gen)
        await session._partial_asr_task
        rt.submit_partial_speech.assert_not_called()
        rt.vad.in_speech = False
        session._spawn_asr_job(b"\x00\x00")
        await asyncio.gather(*session._asr_tasks)
        result = await rt._active_task
        assert result["local"] and [c.raw for c in fake.executed] == ['open_app "Notepad"']
        events = [json.loads(call.args[0]) for call in session.ws.send_text.await_args_list]
        assert [e["data"]["text"] for e in events if e["type"] == "say"] == ["本地执行 · 记事本"]
        assert session._active_task_id is None
        await session.handle_json(json.dumps({"type": "client.state", "data": {"drive_consent": False}}))
        await session._start_task("音量加", source="text")
        dry = await rt._active_task
        assert dry["steps"][0]["actions"][0]["simulated"]
        await session.handle_json(json.dumps({"type": "session.create", "data": {"mode": "drive", "drive_consent": False}}))
        await session.handle_json(json.dumps({"type": "input.text.append", "data": {"text": "打开计算器"}}))
        denied = await rt._active_task
        assert denied["steps"][0]["actions"][0]["simulated"]
        assert len(fake.executed) == 1
        await rt.aclose()
        await base.aclose()

    asyncio.run(run())


def test_windows_shell_dispatch_without_post_action_wait(monkeypatch):
    monkeypatch.setattr(windows_executor, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(windows_executor.shutil, "which", lambda name: name)
    shell = Mock()
    monkeypatch.setattr(os, "startfile", shell, raising=False)

    async def run():
        executor = windows_executor.WindowsExecutor(app_open_wait_ms=5000)
        for text in ("打开记事本", "打开百度"):
            result = await asyncio.wait_for(executor.execute(match_windows_command(text), None), 1)
            assert result.ok
        assert [x.args[0] for x in shell.call_args_list] == ["notepad.exe", "https://www.baidu.com"]

    asyncio.run(run())


def test_local_shortcut_uses_exact_localized_name(tmp_path, monkeypatch):
    monkeypatch.setattr(windows_executor, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(windows_executor.shutil, "which", lambda name: None)
    for var in ("APPDATA", "PROGRAMDATA", "USERPROFILE"):
        monkeypatch.setenv(var, str(tmp_path))
    desktop = tmp_path / "Desktop"
    desktop.mkdir()
    (desktop / "WeChat Uninstall.lnk").touch()
    assert windows_executor._find_windows_shortcut("WeChat", exact=True) is None
    shortcut = desktop / "微信.lnk"
    shortcut.touch()
    shell = Mock()
    monkeypatch.setattr(os, "startfile", shell, raising=False)
    executor = windows_executor.WindowsExecutor()
    result = asyncio.run(executor.execute(match_windows_command("打开微信"), None))
    assert result.ok
    shell.assert_called_once_with(str(shortcut))


@pytest.mark.parametrize(("text", "vk"), [
    ("调高音量", 0xAF), ("调低音量", 0xAE), ("切换静音", 0xAD),
    ("下一首", 0xB0), ("上一首", 0xB1), ("切换播放暂停", 0xB3),
])
def test_media_keys_press_and_release_once(monkeypatch, text, vk):
    monkeypatch.setattr(windows_executor, "sys", SimpleNamespace(platform="win32"))
    for fn in ("enable_windows_dpi_awareness", "get_windows_primary_bounds", "get_windows_virtual_bounds"):
        monkeypatch.setattr(windows_executor, fn, lambda: None)
    monkeypatch.setattr(windows_executor, "check_windows_uipi_target", lambda *_: (True, ""))
    executor = windows_executor.WindowsExecutor()
    events = []
    monkeypatch.setattr(executor, "_send_inputs", events.extend)
    cmd = match_windows_command(text)
    assert cmd.display_name == text
    assert asyncio.run(executor.execute(cmd, None)).ok
    keys = [item.u.ki for item in events]
    assert [k.wVk for k in keys] == [vk, vk]
    assert [bool(k.dwFlags & windows_executor.KEYEVENTF_KEYUP) for k in keys] == [False, True]


def test_thinking_config_validates_before_mutating(tmp_path):
    rt = runtime(tmp_path, DryRunExecutor())
    with TestClient(create_app(runtime=rt)) as client:
        current = client.get("/v1/config").json()["llm"]
        assert current["thinking_mode"] == "auto"
        reply = client.post("/v1/config", json={"llm": {"thinking_mode": "off"}})
        assert reply.json()["llm"]["thinking_mode"] == "off"
        bad = client.post("/v1/config", json={"thinking_mode": True, "model": "should-not-apply"})
        assert bad.status_code == 400
        assert rt.cfg.llm.thinking_mode == "off" and rt.cfg.llm.model == current["model"]
