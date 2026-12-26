"""Windows end-to-end control invariants. No test drives the host computer."""
from __future__ import annotations

import asyncio
import io
import json
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image

from skydive_agent.actions import windows_visible_text
from skydive_agent.actions.bash_tool import check_bash_safety
from skydive_agent.actions.executor import CallbackExecutor
from skydive_agent.actions.parser import parse_action_line
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.agent.windows_interaction import WindowsInteraction
from skydive_agent.api.skydive_session import SkydiveAppSession, translate_command_to_skydive
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ActionResult, ScreenFrame


def frame(index=1, *, color=None, size=(320, 180)):
    buf = io.BytesIO()
    level = (index * 63) % 256 if color is None else color
    Image.new("RGB", size, (level,) * 3).save(buf, "JPEG")
    return ScreenFrame(buf.getvalue(), *size, seq=index, source_seq=index,
                       capture_bounds=(-2560, 0, 2560, 1600), capture_hwnd=22)


def images(messages):
    return [part["image_url"]["url"] for m in messages if isinstance(m["content"], list)
            for part in m["content"] if part.get("type") == "image_url"]


class Script:
    last_usage = {}
    last_ttft_ms = 1.0
    prefers_normalized_coordinates = False

    def __init__(self, fast, slow):
        self.fast, self.slow = iter(fast), iter(slow)
        self.sent = []
        self.lookups = 0

    async def detect_max_model_len(self):
        self.lookups += 1
        return 32768

    async def stream_fast_action(self, messages):
        self.sent.append(("fast", messages))
        yield next(self.fast) + "\n"

    async def reflect_low_thinking(self, messages):
        self.sent.append(("slow", messages))
        return LLMCallResult(content=json.dumps(dict(
            task_completed=False, should_continue=True, next_action_plan=next(self.slow),
        )))


def make_runtime(tmp_path, fast=(), slow=(), *, fresh=None, execute=None):
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.device_target = "windows"
    cfg.agent.post_action_settle_ms = 0
    cfg.agent.reflect_mode = "always"
    cfg.agent.dry_run = False
    cfg.context.persistent_desktop_memory = False
    cfg.context.restore_recent_memory = False
    cfg.context.runs_dir = str(tmp_path)
    calls = []

    async def record(cmd, image):
        calls.append((cmd, image))
        return execute(cmd, image) if execute else ActionResult(command=cmd, pointer_verified=cmd.verb == "click")

    llm = Script(fast, slow)
    rt = SkyDiveRuntime(
        cfg, llm=llm, asr=MockASR(), executor=CallbackExecutor(record),
        history=HistoryStore(tmp_path, session_id="interactive"), fresh_frame_provider=fresh or frame,
        frame_provider=lambda _: pytest.fail("unexpected cached screenshot"),
    )
    rt.bound_frame_client = True
    return rt, llm, calls


@pytest.mark.parametrize("name,confirm,ok,outcome", [
    ("微信", True, True, "paused"), ("计算器", False, True, "completed"), ("记事本", False, False, "paused"),
])
def test_native_app_bypasses_capture_and_model(tmp_path, name, confirm, ok, outcome):
    rt, llm, calls = make_runtime(
        tmp_path, fresh=lambda _: pytest.fail("unexpected capture"),
        execute=lambda cmd, _: ActionResult(command=cmd, ok=ok, needs_user_confirmation=confirm),
    )
    res = asyncio.run(rt.submit_text("打开我的" + name))
    assert res["status"] == outcome and rt.is_idle and not llm.sent and not llm.lookups
    assert [cmd.verb for cmd, _ in calls] == ["open_app", "say"]
    assert all(img is None for _, img in calls)
    assert calls[0][0].args["text"] == name
    if confirm:
        assert "确认登录" in calls[1][0].args["text"] and "进入微信" in calls[1][0].args["text"]


def test_partial_voice_is_not_a_second_user_command(tmp_path):
    rt, llm, calls = make_runtime(tmp_path)
    assert asyncio.run(rt.submit_partial_speech("打开微信"))["status"] == "skipped"
    assert not calls and not llm.sent


@pytest.mark.parametrize("bad", [
    lambda i: None, lambda i: replace(frame(i), ts=1), lambda i: replace(frame(i), source_seq=None),
])
def test_no_initial_frame_no_dispatch_even_with_old_cache(tmp_path, bad):
    rt, llm, calls = make_runtime(tmp_path, fresh=bad)
    rt._latest_frame = replace(frame(100), ts=1)
    result = asyncio.run(rt.submit_text("点击继续"))
    assert result["status"] == "paused" and rt.is_idle
    assert not llm.sent and [cmd.verb for cmd, _ in calls] == ["say"]


def test_single_input_and_verified_followup_do_not_replay_history(tmp_path):
    rt, llm, calls = make_runtime(tmp_path, [
        'click 20 40\ntype "forbidden suffix"\ndone "fake"', 'done "已选择一项"', 'say "三项"\ndone "answered"',
    ])
    rt.memory.append_user("stale", frame=frame(90), extra_frames=[frame(91)] * 44, pinned=True)
    rt.memory.append_assistant("old failed plan")
    first = asyncio.run(rt.submit_text("选择第一项"))
    second = asyncio.run(rt.submit_text("有几项"))
    assert first["status"] == second["status"] == "completed"
    assert [kind for kind, _ in llm.sent] == ["fast"] * 3
    assert [cmd.verb for cmd, _ in calls] == ["click", "done", "say", "say", "done"]
    assert calls[0][1].source_seq == 1
    for i, (_, messages) in enumerate(llm.sent, 1):
        assert images(messages) == [frame(i).data_url()]
        assert "old failed plan" not in str(messages) and "forbidden suffix" not in str(messages)
        assert "macOS" not in messages[0]["content"] and "crosshair" not in str(messages)
    assert "pointer position verified" in str(llm.sent[1])
    assert "已选择一项" in str(llm.sent[2]) and "click 20 40" not in str(llm.sent[2])
    assert second["context"]["attached_images"] == 1


def test_pull_again_after_planning_and_wait(tmp_path):
    rt, llm, calls = make_runtime(tmp_path, [
        'escalate "need help"', "wait 70", 'say "就绪"\ndone "answered"',
    ], ["inspect the current picture"])
    llm.prefers_normalized_coordinates = True
    result = asyncio.run(rt.submit_text("看看是否准备就绪"))
    assert result["status"] == "completed"
    assert [mode for mode, _ in llm.sent] == ["fast", "slow", "fast", "fast"]
    assert [images(msgs) for _, msgs in llm.sent] == [[frame(i).data_url()] for i in (1, 1, 2, 3)]
    assert all("0..1000" in msgs[0]["content"] and "run_bash" not in str(msgs) for _, msgs in llm.sent)


@pytest.mark.parametrize("blocked", [
    'type "search title"', 'hotkey ctrl+l', 'open_url "https://example.org"', 'open_app "PowerShell"',
])
def test_named_screen_item_cannot_turn_into_address_bar_search(tmp_path, blocked, monkeypatch):
    monkeypatch.setattr(windows_visible_text, "locate_visible_text", AsyncMock(return_value=None))
    rt, llm, calls = make_runtime(tmp_path, [blocked])
    assert asyncio.run(rt.submit_text("打开那个白色小猫的视频"))["status"] == "paused"
    assert [cmd.verb for cmd, _ in calls] == ["say"] and len(llm.sent) == 1


def test_exact_video_title_uses_one_verification_and_no_local_inventory(tmp_path, monkeypatch):
    locate = AsyncMock(return_value=(96, 70, 128, 90))
    monkeypatch.setattr(windows_visible_text, "locate_visible_text", locate)
    monkeypatch.setattr("skydive_agent.agent.runtime.match_windows_app_request", lambda _: pytest.fail("not an app"))
    rt, llm, calls = make_runtime(tmp_path, ['done "已开始播放"'])
    llm.prefers_normalized_coordinates = True
    result = asyncio.run(rt.submit_text("呃，打开那个白色小猫的视频。"))
    assert result["status"] == "completed"
    assert locate.await_args.args[1] == "白色小猫" and locate.await_args.kwargs["require_video"]
    assert calls[0][0].args == {"x": 351, "y": 447} and calls[0][1].source_seq == 1
    assert len(llm.sent) == 1 and images(llm.sent[0][1]) == [frame(2).data_url()]


@pytest.mark.parametrize("goal,title,local", [
    ("打开图片中的天边晚霞视频", "天边晚霞", True),
    ("请打开屏幕上的“天边晚霞”视频", "天边晚霞", True),
    ("点击屏幕上的确定", "确定", False),
    ("播放视频", "", False),
    ("不要打开图片中的“天边晚霞”视频", "", False),
    ("点击图中名为确定的按钮", "确定", False),
    ("打开图片中的“天边晚霞”视频然后评论", "", False),
    ("打开图片中的“确认支付”视频", "确认支付", False),
    ("打开图片中的“甲”和“乙乙”视频", "", False),
    ("打开图片中的“甲”和“第二个长标题”视频", "", False),
])
def test_title_intent(goal, title, local):
    d = WindowsInteraction.for_goal(goal, shell_enabled=True)
    assert d.title == title and d.single_video_request() is local


@pytest.mark.parametrize("script", [
    ["click 130 65", "click 131 68"], ["wait 80"] * 3, ["click 320 180"],
])
def test_no_repeat_or_clamp_when_page_stalls(tmp_path, script):
    rt, llm, calls = make_runtime(tmp_path, script, fresh=lambda i: frame(i, color=50))
    res = asyncio.run(rt.submit_text("选中蓝色项目"))
    assert res["status"] == "paused" and len(llm.sent) <= 3
    assert sum(cmd.verb == "click" for cmd, _ in calls) <= 1
    assert all(kind == "fast" for kind, _ in llm.sent)


def test_fresh_frame_after_stale_rejection_does_not_duplicate_ambiguous_input(tmp_path):
    def execute(cmd, f):
        if cmd.verb == "click":
            return ActionResult(command=cmd, ok=False, error=(
                "stale_frame: foreground changed" if f.source_seq == 1 else "stale_frame: acknowledgement mismatch"
            ))
        return ActionResult(command=cmd)
    rt, llm, calls = make_runtime(tmp_path, ["click 25 55", "click 75 95"], execute=execute)
    res = asyncio.run(rt.submit_text("选择红色按钮"))
    assert res["status"] == "paused"
    assert [f.source_seq for c, f in calls if c.verb == "click"] == [1, 2]


def test_cannot_confirm_with_pre_action_frame(tmp_path):
    rt, llm, calls = make_runtime(tmp_path, ["click 32 54"], fresh=lambda i: frame(i) if i == 1 else None)
    result = asyncio.run(rt.submit_text("点击继续"))
    assert result["status"] == "paused" and len(llm.sent) == 1
    assert [c.verb for c, _ in calls] == ["click", "say"]


def test_generic_gui_does_not_authorize_even_a_model_planned_shell(tmp_path, monkeypatch):
    never = AsyncMock(side_effect=AssertionError("unexpected shell"))
    monkeypatch.setattr("skydive_agent.agent.runtime.run_safe_bash", never)
    rt, llm, calls = make_runtime(tmp_path, ['escalate "switch app"'], ["run_bash echo unsafe"])
    assert asyncio.run(rt.submit_text("切换到窗口后告诉我进度"))["status"] == "paused"
    never.assert_not_awaited()
    assert not [c for c, _ in calls if c.verb in ("type", "hotkey", "open_app")]
    assert check_bash_safety("powershell -Command \"Stop-Process -Name fixture -Force\"", platform="win32")
    assert check_bash_safety("taskkill /PID 9001 /F", platform="win32")


def test_unproductive_plan_terminates(tmp_path):
    rt, llm, calls = make_runtime(tmp_path, ['escalate "cannot see"'] * 3, ["try again"] * 2)
    res = asyncio.run(rt.submit_text("找到没有出现的按钮"))
    assert res["status"] == "paused" and rt.is_idle
    assert sum(m == "slow" for m, _ in llm.sent) == 2
    assert calls[-1][0].verb == "say" and "规划" in calls[-1][0].args["text"]


def test_normalized_frame_binding_and_acknowledgement(tmp_path):
    async def run():
        rt, llm, _ = make_runtime(tmp_path)
        session = SkydiveAppSession(Mock(), rt)
        session.mode = "drive"
        session.client_capabilities = {"bound_frame", "fresh_frame", "virtual_cursor"}
        session.runtime.bound_frame_client = True
        session.runtime._normalized_windows = True
        session.latest_app_frame = frame(130)
        session.latest_app_seq = 130
        session.emit = AsyncMock()
        session.request_cmd = AsyncMock(return_value={"ok": True, "frame_seq": 17, "pointer_verified": True})
        session._wire_executor._local_executor = Mock(side_effect=AssertionError("no local fallback"))
        raw = frame(17, size=(1600, 1000))
        scaled = session.runtime._downscale_frame(raw, 800)
        archived = session.runtime._store_captured_frame(scaled, "source")
        assert archived.source_seq == 17 and archived.seq != 17 and archived.capture_bounds == raw.capture_bounds
        click = parse_action_line("click 700 600")
        ok = await session._wire_executor.execute(click, archived)
        sent = session.request_cmd.await_args.args[1]
        assert sent["line"] == "click 559 299" and sent["frame_seq"] == sent["seq"] == 17
        assert [sent[k] for k in ("frame_width", "frame_height")] == [800, 500]
        assert ok.ok and ok.pointer_verified
        assert not any(args.args[0] == "cursor.move" for args in session.emit.await_args_list)
        for reply in ({"ok": True, "frame_seq": 130}, {"ok": False, "error": "no_frame_mapping"}):
            session.request_cmd.return_value = reply
            assert not (await session._wire_executor.execute(click, archived)).ok
        session.request_cmd.return_value = {"ok": True, "needs_user_confirmation": True}
        launched = await session._wire_executor.execute(parse_action_line('open_app "微信"'), None)
        assert launched.ok and launched.needs_user_confirmation
        assert session.request_cmd.await_args.args[1]["line"] == 'open_app "微信"'
        assert not (await session._wire_executor.execute(click, None)).ok
    asyncio.run(run())


@pytest.mark.parametrize("line", ["stroke 0 0 500 500", "circle 350 400 25", "ellipse 300 330 40 55 30", "mouse_down 35 50", "mouse_up 38 55"])
def test_bound_shapes_and_raw_mouse_convert_to_pixels(line):
    cmd = parse_action_line(line)
    translated, _ = translate_command_to_skydive(cmd, frame(), coord_space="normalized")
    parsed = parse_action_line(translated)
    assert parsed.verb == cmd.verb and parsed.args != cmd.args


def test_equal_clock_reading_requires_new_frame_identity(tmp_path):
    async def run():
        rt, _, _ = make_runtime(tmp_path, fresh=lambda i: replace(frame(18), ts=100.0))
        rt._latest_frame = replace(frame(17), ts=100.0)
        f, ok = await rt._capture_post_action_frame("same_tick", fresh_after=100.0)
        assert ok and f.source_seq == 18
        assert await rt._capture_post_action_frame("reused", fresh_after=100.0) == (None, False)
    asyncio.run(run())


def test_explicit_desktop_memory_budget_applies_to_watch_and_reflection(tmp_path):
    rt, _, _ = make_runtime(tmp_path)
    m = rt.memory
    m.begin_desktop_task()
    for i in range(1, 50):
        m.append_user(str(i), frame=frame(i), extra_frames=[frame(i + 1), frame(i + 2)], pinned=True)
        m.append_assistant("ack")
    assert len(m.messages()) <= 13
    assert images(m.messages()) == [frame(51).data_url()]
    assert images(m.messages_with_ephemeral_user("watch", frame=frame(90))) == [frame(90).data_url()]
    assert images(m.messages()) == [frame(51).data_url()]


def test_stop_during_pending_capture_cannot_reactivate_task(tmp_path):
    async def run():
        started = asyncio.Event()
        async def pull(_):
            started.set()
            await asyncio.Event().wait()
        rt, llm, calls = make_runtime(tmp_path, fresh=pull)
        await rt.submit_text("查看进度", wait=False)
        await asyncio.wait_for(started.wait(), timeout=2)
        await rt.stop_current("user_stop")
        assert rt.is_idle and not calls and not llm.sent
    asyncio.run(run())


def test_video_page_needs_an_independent_label():
    rows = [[["测试视频", 25, 15, 176, 40]]]
    assert not windows_visible_text._video_context([500, 400, rows], "测试视频")
    rows.append([["搜索视频", 25, 100, 190, 40]])
    assert windows_visible_text._video_context([500, 400, rows], "测试视频")

@pytest.mark.parametrize("reply", [
    'done "播放成功"', 'say "已开始播放"\ndone "播放成功"', 'escalate "check"',
])
def test_video_requires_verified_selection_before_completion(tmp_path, monkeypatch, reply):
    monkeypatch.setattr(windows_visible_text, "locate_visible_text", AsyncMock(return_value=None))
    rt, llm, calls = make_runtime(tmp_path, [reply])
    llm.reflect_low_thinking = AsyncMock(return_value=LLMCallResult(content=json.dumps(dict(
        task_completed=True, should_continue=False, next_action_plan='say "已开始播放"',
    ))))
    result = asyncio.run(rt.submit_text("打开图片中的“天边晚霞”视频"))
    assert result["status"] == "paused"
    notices = [c.args["text"] for c, _ in calls if c.verb == "say"]
    assert len(notices) == 1 and "没有确认" in notices[0]


@pytest.mark.parametrize("late_change", [True, False])
def test_delayed_video_navigation_recaptures_without_reclick(tmp_path, monkeypatch, late_change):
    monkeypatch.setattr(windows_visible_text, "locate_visible_text", AsyncMock(return_value=(96, 70, 128, 90)))
    rt, llm, calls = make_runtime(tmp_path, ['done "已播放"'], fresh=lambda i: frame(
        i, color=160 if late_change and i >= 3 else 30,
    ))
    res = asyncio.run(rt.submit_text("打开图片中的“天边晚霞”视频"))
    assert res["status"] == ("completed" if late_change else "paused")
    assert [c.verb for c, _ in calls].count("click") == 1
    assert len(llm.sent) == int(late_change)
    if late_change:
        assert images(llm.sent[0][1]) == [frame(3, color=160).data_url()]


def test_windows_visual_feedback_observes_bottom_controls():
    before = frame(color=20)
    image = Image.open(io.BytesIO(before.jpeg_bytes))
    image.paste((255, 255, 255), (110, 152, 210, 173))
    buf = io.BytesIO()
    image.save(buf, "JPEG")
    assert SkyDiveRuntime._visual_diff_ratio(before.jpeg_bytes, buf.getvalue()) < 0.001
    assert SkyDiveRuntime._visual_diff_ratio(before.jpeg_bytes, buf.getvalue(), mask_overlays=False) > 0.001

@pytest.mark.parametrize("point,expected", [
    ([0.25, 0.5], (0.25, 0.5)), (None, None), ([1.1, 0.4], None), (["NaN", 0], None), ([True, 0], None),
])
def test_ocr_hint_belongs_only_to_the_requested_frame(tmp_path, point, expected):
    async def run():
        rt, _, _ = make_runtime(tmp_path)
        session = SkydiveAppSession(Mock(), rt)
        session.mode = "drive"
        session.client_capabilities = {"bound_frame", "fresh_frame", "local_ocr"}
        session.runtime.bound_frame_client = True

        async def emit(kind, **data):
            if kind == "media.frame.request":
                assert data["find_label"] == "星空夜话" and data["require_video"] is True
                session._app_frames_by_seq[5] = frame(5)
                session.latest_app_frame = frame(6)
                session.latest_app_seq = 6
                await session.handle_json(json.dumps({"type": "media.frame.result", "data": dict(
                    request_id=data["request_id"], ok=True, seq=5, label_center=point,
                )}))

        session.emit = emit
        pulled = await session._capture_fresh_frame(3, "星空夜话", True)
        assert pulled.source_seq == 5 and pulled.label_checked and pulled.label_center == expected
        assert not session.latest_app_frame.label_checked and session.latest_app_frame.label_center is None

    asyncio.run(run())


def test_client_label_is_consumed_once_even_when_missed(tmp_path, monkeypatch):
    monkeypatch.setattr(windows_visible_text, "locate_visible_text", AsyncMock(side_effect=AssertionError("duplicate OCR")))
    for hit in (False, True):
        rt, llm, calls = make_runtime(tmp_path / str(hit), ['done "已打开"'] if hit else ['click 80 90', 'done "已打开"'])
        provider = AsyncMock(side_effect=lambda *_: replace(
            frame(), label_checked=True, label_center=(.25, .5) if hit else None,
        ))
        rt._text_frame_provider = provider
        result = asyncio.run(rt.submit_text("打开图片中的“星空夜话”视频"))
        assert result["status"] == "completed"
        assert calls[0][0].args == {"x": 80, "y": 90}
        provider.assert_awaited_once_with(1, "星空夜话", True)
        assert len(llm.sent) == (1 if hit else 2)


@pytest.mark.parametrize("stage,err,word", [
    ("wegame_login", None, "确认登录"),
    ("wegame_launcher", None, "暂未确认游戏客户端"),
    ("", "app_launch_cancelled", "取消启动"),
    ("", "app_launch_denied", "系统权限"),
    ("", "wegame_handoff_unconfirmed", "暂未确认游戏窗口"),
    ("", "app_launch_pending", "无需重复启动"),
    ("", None, "已打开 英雄联盟"),
])
def test_league_intent_uses_native_entry_and_accurate_result(tmp_path, stage, err, word):
    rt, llm, calls = make_runtime(
        tmp_path, fresh=lambda _: pytest.fail("unexpected capture"),
        execute=lambda cmd, _: ActionResult(command=cmd, ok=not err, error=err, app_stage=stage,
                                           needs_user_confirmation=stage == "wegame_login"),
    )
    result = asyncio.run(rt.submit_text("打开我的英雄联盟"))
    assert result["status"] == ("paused" if stage or err else "completed")
    assert rt.is_idle and not llm.sent and not llm.lookups
    assert [cmd.verb for cmd, _ in calls] == ["open_app", "say"]
    assert all(img is None for _, img in calls)
    assert calls[0][0].args["text"] == "英雄联盟"
    assert word in calls[-1][0].args["text"] and "微信" not in calls[-1][0].args["text"]
    if stage or err:
        action = calls[0][0]
        feedback = ActionResult(command=action, ok=not err, error=err, app_stage=stage,
                                needs_user_confirmation=stage == "wegame_login")
        assert word in WindowsInteraction.for_goal("打开游戏", shell_enabled=False).observe(feedback, changed=True)


def test_launcher_acknowledgement_preserves_stage_and_normal_timeout(tmp_path):
    async def run():
        rt, _, _ = make_runtime(tmp_path)
        session = SkydiveAppSession(Mock(), rt)
        session.mode = "drive"
        session.client_capabilities = {"bound_frame", "fresh_frame"}
        session.runtime.bound_frame_client = True
        session.emit = AsyncMock()
        session.request_cmd = AsyncMock(return_value={"ok": True, "app_stage": "wegame_login",
                                                       "needs_user_confirmation": True})
        result = await session._wire_executor.execute(parse_action_line('open_app "英雄联盟"'), None)
        assert result.ok and result.needs_user_confirmation and result.app_stage == "wegame_login"
        assert session.request_cmd.await_args.kwargs["timeout"] == 6.0
        session.request_cmd.return_value = None
        pending = await session._wire_executor.execute(parse_action_line('open_app "LOL"'), None)
        assert not pending.ok and pending.error == "app_launch_pending"
        session.request_cmd.return_value = {"ok": True, "app_stage": "untrusted_extra_data"}
        result = await session._wire_executor.execute(parse_action_line('open_app "计算器"'), None)
        assert result.ok and not result.app_stage
        assert session.request_cmd.await_args.kwargs["timeout"] == 6.0

    asyncio.run(run())


def test_local_missing_ambiguity_and_one_step_followup(tmp_path, monkeypatch):
    from skydive_agent.actions import windows_apps

    monkeypatch.setattr(windows_apps, "known_windows_app", lambda _: False)
    options = ("Lens 2026", "Lens 2027")

    def execute(cmd, _):
        if cmd.args["text"] == "Lens":
            return ActionResult(cmd, ok=False, error="Several installed applications share this name", app_choices=options)
        if cmd.args["text"] == "NoSuchProduct":
            return ActionResult(cmd, ok=False, error="No matching installed Windows app was found.")
        return ActionResult(cmd)

    async def run():
        rt, llm, calls = make_runtime(tmp_path, execute=execute, fresh=lambda _: pytest.fail("unexpected capture"))
        first = await rt.submit_text("打开我的 Lens")
        assert first["status"] == "paused"
        assert calls[-1][0].args.get("clarification") is True
        assert "1. Lens 2026" in calls[-1][0].args["text"]
        assert "2. Lens 2027" in calls[-1][0].args["text"]
        assert "Lens 2026" not in str(rt.memory._recent_tasks)
        assert "app_choices" not in first["steps"][0]["actions"][0]
        assert (await rt.submit_text("第3个"))["reason"] == "invalid_choice"
        assert [c.args["text"] for c, _ in calls if c.verb == "open_app"] == ["Lens"]
        assert (await rt.submit_text("选第二个"))["status"] == "completed"
        assert not rt._app_choices
        await rt.submit_text("打开 Lens")
        assert (await rt.submit_text("Lens 2026"))["status"] == "completed"
        assert (await rt.submit_text("打开我的 NoSuchProduct"))["status"] == "paused"
        assert "没有找到" in calls[-1][0].args["text"]
        assert [c.args["text"] for c, _ in calls if c.verb == "open_app"] == [
            "Lens", "Lens 2027", "Lens", "Lens 2026", "NoSuchProduct",
        ]
        assert not llm.sent and llm.lookups == 0
        assert all(image is None for _, image in calls)
        assert not any("Lens 2027" in t.text for t in rt.memory._turns if t.tag == "windows_app_result")

    asyncio.run(run())


def test_stale_choices_or_explicit_stop_cannot_reuse_old_answer(tmp_path):
    async def run():
        rt, llm, calls = make_runtime(tmp_path, fresh=lambda _: pytest.fail("unexpected capture"))
        rt._app_choices = (0, ("Old Tool",))
        assert (await rt.submit_text("第一个"))["reason"] == "invalid_choice"
        assert [c.verb for c, _ in calls] == ["say"]
        assert "过期" in calls[0][0].args["text"] and not llm.sent
        rt._app_choices = (float("inf"), ("Old Tool",))
        await rt.stop_current()
        assert not rt._app_choices
        rt._app_choices = (float("inf"), ("Old Tool",))
        await rt.submit_text("打开计算器")
        assert not rt._app_choices and not llm.sent

    asyncio.run(run())


@pytest.mark.parametrize("goal", (
    "切换到窗口后告诉我进度", "打开浏览器然后播放音乐", "打开微信并发送文件", "打开图片中的视频",
    "打开我的工作文档", "打开第三个按钮", "打开百度官网", "打开音乐或视频", "打开一个文件夹",
    "open YouTube and play a video", "open the previous window", "open my cloud folder",
))
def test_no_unresolved_product_fallback_for_compounds_and_content(goal, monkeypatch):
    from skydive_agent.actions import windows_apps
    from skydive_agent.actions.parser import match_windows_app_request

    monkeypatch.setattr(windows_apps, "known_windows_app", lambda _: False)
    monkeypatch.setattr(windows_apps, "matches_display_name", lambda _: False)
    assert match_windows_app_request(goal, include_unresolved=True) is None


@pytest.mark.parametrize("name", ["截图工具", "星光视频", "屏幕助手"])
def test_registered_product_label_containing_visual_terms_is_an_app(tmp_path, monkeypatch, name):
    from skydive_agent.actions import windows_apps

    monkeypatch.setattr(windows_apps, "known_windows_app", lambda word: word == name)
    rt, llm, calls = make_runtime(tmp_path, fresh=lambda _: pytest.fail("unexpected capture"))
    assert asyncio.run(rt.submit_text("打开我的" + name))["status"] == "completed"
    assert not llm.sent and calls[0][0].verb == "open_app" and calls[0][0].args["text"] == name


@pytest.mark.parametrize("progress,line", [(True, 'open_app "New Product"'), (False, 'open_app "New Product"'),
                                            (True, "click 1 1")])
def test_extended_launch_wait_requires_progress_for_same_request(tmp_path, progress, line):
    async def run():
        rt, _, _ = make_runtime(tmp_path)
        session = SkydiveAppSession(Mock(), rt)
        sent = asyncio.Event()

        async def emit(kind, **payload):
            assert kind == "computer.commands"
            sent.set()

        async def event(name, **data):
            await session.handle_json(json.dumps({"type": "computer.command." + name, "data": data}))

        session.emit = emit
        item = {"cmd_id": "active", "line": line}
        job = asyncio.create_task(session.request_cmd("active", item, timeout=.045))
        await asyncio.wait_for(sent.wait(), timeout=2)
        await event("progress", cmd_id="stale")
        if progress:
            await event("progress", cmd_id="active")
            await event("progress", cmd_id="active")
        await asyncio.sleep(.1)
        extended = progress and line.startswith("open_app ")
        if extended:
            assert not job.done()
        reply = {"cmd_id": "active", "ok": True}
        await event("results", results=[reply])
        assert (await asyncio.wait_for(job, timeout=.5)) == (reply if extended else None)
        assert not session._pending and not session._launch_waits

    asyncio.run(run())


def test_native_client_handoff_and_clarification_are_validated(tmp_path):
    async def run():
        rt, _, _ = make_runtime(tmp_path)
        session = SkydiveAppSession(Mock(), rt)
        session.mode = "drive"
        session.client_capabilities = {"bound_frame", "fresh_frame"}
        session.runtime.bound_frame_client = True
        session.emit = AsyncMock()
        cmd = parse_action_line('open_app "Fresh Product"')
        session.request_cmd = AsyncMock(return_value={"ok": True, "app_stage": "launcher_only"})
        result = await session._wire_executor.execute(cmd, None)
        assert "暂未确认目标应用" in WindowsInteraction.for_goal("打开 Fresh Product", shell_enabled=False).observe(result, changed=True)
        for choices in [["A", "B"], "raw", [r"C:\Temp\App.exe"], ["one\nextra"], ["too"] * 4, [None]]:
            session.request_cmd.return_value = {"ok": False, "app_choices": choices}
            result = await session._wire_executor.execute(cmd, None)
            assert result.app_choices == (("A", "B") if choices == ["A", "B"] else ())
            assert "app_choices" not in result.to_dict()

    asyncio.run(run())


def test_declined_choice_is_a_local_stop(tmp_path):
    rt, llm, calls = make_runtime(tmp_path, fresh=lambda _: pytest.fail("unexpected capture"))
    rt._app_choices = (float("inf"), ("Old Tool",))
    result = asyncio.run(rt.submit_text("都不是"))
    assert result["reason"] == "choice_cancelled" and not rt._app_choices
    assert [cmd.verb for cmd, _ in calls] == ["say"] and not llm.sent


@pytest.mark.parametrize("options", [(), ("Lab 1", "Lab 2")])
def test_multi_step_launch_prompt_stops_before_capture_or_typing(tmp_path, options):
    grabs = []

    def fresh(reason):
        grabs.append(reason)
        if len(grabs) > 1:
            pytest.fail("login/selection prompt must not be captured")
        return frame()

    def execute(cmd, _):
        if cmd.verb == "open_app" and cmd.args["text"] == "Lab":
            return ActionResult(cmd, ok=not options, needs_user_confirmation=not options,
                                error="Several possible apps" if options else None, app_choices=options)
        return ActionResult(cmd)

    async def run():
        rt, llm, calls = make_runtime(tmp_path, ['open_app "Lab"\ntype "do not type"'], fresh=fresh, execute=execute)
        result = await rt.submit_text("打开 Lab 然后查看最近的文件")
        assert result["status"] == "paused"
        assert [c.verb for c, _ in calls] == ["open_app", "say"] and len(llm.sent) == len(grabs) == 1
        if options:
            assert (await rt.submit_text("2"))["status"] == "completed"
            assert calls[-2][0].args["text"] == "Lab 2" and len(llm.sent) == len(grabs) == 1
        else:
            assert "微信" not in calls[-1][0].args["text"] and "完成确认" in calls[-1][0].args["text"]

    asyncio.run(run())
