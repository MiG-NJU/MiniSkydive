"""Windows app launch/activation coverage. No test starts a real process or reads personal UI."""
from __future__ import annotations

import asyncio
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest

from skydive_agent.actions import windows_apps as apps, windows_app_metadata as metadata
from skydive_agent.actions.parser import match_instant_partial_prep, match_windows_app_request, parse_action_line
from skydive_agent.actions.windows_app_native import WindowsAppWindow

_REAL_DISPATCH = apps._launch
_WEIXIN = WindowsAppWindow(53, 23, "Weixin.exe", True, False, "Qt51514QWindowIcon", 368, 484, 120)


@pytest.fixture(autouse=True)
def isolated_metadata(monkeypatch):
    monkeypatch.setattr(apps, "registry_names", lambda: ({}, {}, set()))
    monkeypatch.setattr(apps, "metadata_session", nullcontext)
    monkeypatch.setattr(apps, "executable_labels", lambda _: ())
    monkeypatch.setattr(metadata, "_drive_type", lambda: lambda _: 3)
    monkeypatch.setattr(apps, "_snapshot", None)
    monkeypatch.setattr(apps, "_index", lambda **_: apps._build_index(apps._shortcuts() or {}, apps._packages() or {}))
    monkeypatch.setattr(apps, "launch_executable", lambda *a, **kw: pytest.fail("Unexpected native launch"))
    monkeypatch.setattr(apps, "_packages", lambda: {})


def _stub_targets(monkeypatch, lookup):
    monkeypatch.setattr(apps, "shortcut_metadata", lambda link: metadata.ShortcutMetadata(lookup(link)))


@pytest.fixture
def sandbox(monkeypatch):
    """Isolate discovery even on developer workstations running the Windows UI."""
    monkeypatch.setattr(apps.shutil, "which", lambda _: None)
    monkeypatch.setattr(apps, "_registered_exe", lambda _: None)
    monkeypatch.setattr(apps, "_shortcuts", lambda: {})
    monkeypatch.setattr(apps, "_packages", lambda: {})
    monkeypatch.setattr(apps, "find_window", lambda *_: None)
    monkeypatch.setattr(apps, "activate_window", lambda *_: pytest.fail("Unexpected focus request"))
    monkeypatch.setattr(apps, "_launch", lambda *_: pytest.fail("Unexpected launch"))
    monkeypatch.setattr(apps.os.path, "isfile", lambda p: str(p).lower().endswith(".exe"))


def test_standalone_open_and_compound_intents(sandbox, monkeypatch):
    for text in (
        "打开微信", "请帮我打开一下我的微信。", "把微信打开", "切换到微信", "open WeChat", "Launch Weixin.exe",
        "打开微信 APP", "打开微信这个应用，谢谢", "帮我打开微信这款软件",
    ):
        cmd = match_windows_app_request(text)
        assert cmd and cmd.verb == "open_app"
        assert apps.WINDOWS_APP_ALIASES[cmd.args["text"].casefold().removesuffix(".exe")] == "Weixin.exe"
        assert parse_action_line(cmd.raw).args == cmd.args
    for text in (
        "不要打开微信", "我不想打开微信", "打开微信后进入文件传输助手", "帮我打开微信，搜索小王", "打开微信并发送消息",
        "用微信打开这个链接", "打开微信读书", "打开微信开发者工具", "把我的微信聊天记录打开",
        "打开微信中的视频", "打开浏览器然后播放视频", "open Chrome and go to GitHub",
        "open MS Edge with my work profile", "launch notepad.exe /A example", "open App.exe ; start another",
        "打开https://example.org", "打开微信或QQ", "清空画笔",
    ):
        assert match_windows_app_request(text) is None, text
    monkeypatch.setattr(apps, "_registered_exe", lambda n: r"D:\Apps\TinyEditor.exe" if n == "tiny editor.exe" else None)
    assert match_windows_app_request("Open Tiny Editor").args["text"] == "Tiny Editor"


def test_windows_partial_keeps_lookalikes_separate():
    for utterance, expected in (
        ("打开微信", "WeChat"), ("打开Weixin", "WeChat"), ("打开企业微信", "WeCom"),
        ("打开QQ", "QQ"), ("切换到Edge浏览器", "Microsoft Edge"), ("open Google Chrome", "Google Chrome"),
    ):
        assert match_instant_partial_prep(utterance, target="windows").args["text"] == expected
    for text in ("别打开微信", "不要打开QQ", "打开微信读书", "打开微信开发者工具", "请打开QQ音乐", "don't open Chrome"):
        assert match_instant_partial_prep(text, target="windows") is None


def test_exact_localized_shortcuts_not_fragments(sandbox, monkeypatch):
    # The executable in v4 is Weixin.exe. The shortcut displayed by Windows is 微信.
    links = {"微信": ["common", "desktop"], "卸载微信": ["uninstall"], "企业微信": ["work"]}
    monkeypatch.setattr(apps, "_shortcuts", lambda: links)
    targets = {"common": r"D:\微信\Weixin.exe", "desktop": r"d:\微信\weixin.exe", "work": r"C:\Apps\WXWork.exe"}
    _stub_targets(monkeypatch, targets.__getitem__)
    for label in ("微信", "WeChat", "weixin", "WeChat.exe"):
        target = apps.resolve_windows_app(label)
        assert target and target.target.lower() == r"d:\微信\weixin.exe"
        assert "WeChat.exe" in target.executables
    assert apps.resolve_windows_app("企业微信").target == targets["work"]
    assert apps.resolve_windows_app("微") is None
    links["微信"].append("other")
    targets["other"] = r"D:\其他\Weixin.exe"
    with pytest.raises(ValueError, match="Several"):
        apps.resolve_windows_app("微信")


def test_app_paths_exact_executable_and_packaged_identity(sandbox, monkeypatch):
    monkeypatch.setattr(apps, "_registered_exe", lambda name: r"C:\Apps\Tool.exe" if name == "tool.exe" else None)
    assert apps.resolve_windows_app("Tool").target == r"C:\Apps\Tool.exe"
    ident = "Microsoft.WindowsCamera_8wekyb3d8bbwe!App"
    monkeypatch.setattr(apps, "_packages", lambda: {"相机": [ident]})
    result = apps.resolve_windows_app("相机")
    assert result and result.appid == ident
    camera = replace(_WEIXIN, exe="WindowsCamera.exe")
    monkeypatch.setattr(apps, "find_window", lambda _, appid="": camera if appid == ident else None)
    assert apps.find_windows_app_window("相机") == camera


@pytest.mark.parametrize("name", [
    "", "../wechat.exe", r"C:\Apps\X.exe", r"\\host\folder\app.exe", "file://server/x.exe", "app.exe --arg",
    'a" & "b', "calc|more", "calc%TEMP%", "ms-settings:privacy", "powershell -Command", "test\nname",
])
def test_names_never_reach_command_interpreter(name, sandbox):
    with pytest.raises(ValueError):
        apps.resolve_windows_app(name)


def test_unsafe_mapped_target_is_rejected(sandbox, monkeypatch):
    monkeypatch.setitem(apps.WINDOWS_APP_ALIASES, "editor", "notepad.exe & calc")
    with pytest.raises(ValueError, match="Unsafe Windows application target"):
        asyncio.run(apps.open_windows_app("editor"))


def test_settings_subpage_is_dispatched_before_checking_existing_window(sandbox, monkeypatch):
    settings = replace(_WEIXIN, exe="SystemSettings.exe", class_name="ApplicationFrameWindow")
    events = []
    monkeypatch.setattr(apps, "_launch", _REAL_DISPATCH)
    monkeypatch.setattr(apps.os, "startfile", events.append, raising=False)

    def existing(owners, appid=""):
        events.append(owners)
        return settings

    monkeypatch.setattr(apps, "find_window", existing)
    assert asyncio.run(apps.open_windows_app("MS-SETTINGS:privacy-microphone")) == settings
    assert events == ["ms-settings:privacy-microphone", ("SystemSettings.exe",)]


def test_invalid_links_are_not_launched(sandbox, monkeypatch):
    monkeypatch.setattr(apps, "_shortcuts", lambda: {"editor": ["link"]})
    for value in (
        "", r"\\host\folder\app.exe", r"C:\app.cmd", r"C:\Uninstall.exe", r"C:\app.exe -x",
        r"C:\EditorUninstall.exe", r"C:\卸载编辑器.exe", r"C:\unins000.exe",
    ):
        _stub_targets(monkeypatch, lambda _, value=value: value)
        assert apps.resolve_windows_app("Editor") is None


def test_path_discovery_skips_network_and_supports_legacy_wechat(sandbox, monkeypatch):
    paths = {"Weixin.exe": r"\\host\folder\Weixin.exe", "WeChat.exe": r"D:\Apps\WeChat.exe"}
    monkeypatch.setattr(apps.shutil, "which", paths.get)
    assert apps.resolve_windows_app("微信").target == paths["WeChat.exe"]
    del paths["WeChat.exe"]
    assert apps.resolve_windows_app("微信") is None


def test_control_panel_does_not_activate_unrelated_explorer_windows(monkeypatch):
    from skydive_agent.actions import windows_app_native as native

    def rect(hwnd, out):
        out._obj.right, out._obj.bottom = 800, 600
        return True

    def set_class(hwnd, out, length):
        out.value = "CabinetWClass"

    windows = [30]
    user = SimpleNamespace(
        EnumWindows=lambda callback, _: all(callback(h, 0) for h in windows),
        GetForegroundWindow=lambda: 30, FindWindowW=lambda cls, label: 40 if label == "控制面板" else None,
        GetWindowThreadProcessId=lambda *_: 1, GetWindowLongW=lambda *_: 0,
        GetClassNameW=set_class, GetWindowRect=rect, IsWindowVisible=lambda _: True, IsIconic=lambda _: False,
    )
    dwm = SimpleNamespace(DwmGetWindowAttribute=lambda *_: 0)
    monkeypatch.setattr(native, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(native, "_api", lambda: (user, None, dwm, lambda fn: fn))
    monkeypatch.setattr(native, "_owner", lambda *_: ("explorer.exe", ""))
    assert native.find_window(("control.exe", "explorer.exe")) is None
    windows.append(40)
    assert native.find_window(("control.exe", "explorer.exe")).hwnd == 40
    assert native.find_window(("explorer.exe",)).hwnd == 30


def test_weixin_login_confirmation_is_only_a_hint():
    assert _WEIXIN.needs_user_confirmation
    assert replace(_WEIXIN, width=588, height=774, dpi=192).needs_user_confirmation
    assert replace(_WEIXIN, width=294, height=387, dpi=192).needs_user_confirmation
    assert replace(_WEIXIN, exe="WeChat.exe", class_name="WeChatLoginWndForPC").needs_user_confirmation
    assert not replace(_WEIXIN, width=1330, height=840).needs_user_confirmation
    assert not replace(_WEIXIN, class_name="WeChatMainWndForPC").needs_user_confirmation
    assert not replace(_WEIXIN, exe="WeChatAppEx.exe").needs_user_confirmation


def test_executor_returns_only_the_confirmation_flag(sandbox, monkeypatch):
    from skydive_agent.actions import windows_executor

    monkeypatch.setattr(windows_executor, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(apps, "find_window", lambda *_: _WEIXIN)
    cmd = match_windows_app_request("打开微信")
    result = asyncio.run(windows_executor.WindowsExecutor().execute(cmd, None))
    assert result.ok and result.to_dict()["needs_user_confirmation"]
    assert not ({"pid", "hwnd", "class_name", "exe"} & result.to_dict().keys())


def test_partial_and_final_launch_use_the_same_app_identity(sandbox):
    for text in ("打开微信", "打开企业微信", "打开Edge", "打开浏览器", "打开计算器", "打开QQ"):
        partial = match_instant_partial_prep(text, target="windows")
        final = match_windows_app_request(text)
        assert partial and final
        assert apps.WINDOWS_APP_ALIASES[partial.args["text"].casefold()] == apps.WINDOWS_APP_ALIASES[final.args["text"].casefold()]


def test_restores_existing_window_without_starting_again(sandbox, monkeypatch):
    minimized = replace(_WEIXIN, foreground=False, minimized=True)
    windows = iter([minimized, _WEIXIN])
    activated = []
    monkeypatch.setattr(apps, "find_window", lambda *_: next(windows))
    monkeypatch.setattr(apps, "activate_window", activated.append)
    result = asyncio.run(apps.open_windows_app("微信"))
    assert result == _WEIXIN and activated == [minimized]


def test_activation_timeout_is_not_reported_as_success(sandbox, monkeypatch):
    background = replace(_WEIXIN, foreground=False)
    monkeypatch.setattr(apps, "find_window", lambda *_: background)
    monkeypatch.setattr(apps, "activate_window", lambda *_: None)
    times = iter([0, 6])
    monkeypatch.setattr(apps, "time", SimpleNamespace(monotonic=lambda: next(times)))
    with pytest.raises(RuntimeError, match="foreground"):
        asyncio.run(apps.open_windows_app("WeChat"))


def test_tray_reopen_once_then_validate_foreground(sandbox, monkeypatch):
    target = apps.WindowsApp(r"D:\微信\Weixin.exe", ("Weixin.exe", "WeChat.exe"))
    starts = []
    windows = iter([None, _WEIXIN])
    monkeypatch.setattr(apps, "find_window", lambda *_: next(windows))
    monkeypatch.setattr(apps, "resolve_windows_app", lambda _: target)
    monkeypatch.setattr(apps, "_launch", starts.append)
    result = asyncio.run(apps.open_windows_app("WeChat"))
    assert starts == [target] and result.needs_user_confirmation


def test_missing_app_is_never_passed_to_cmd(sandbox):
    with pytest.raises(RuntimeError, match="No matching"):
        asyncio.run(apps.open_windows_app("not-installed"))


def test_dispatch_only_is_bounded_and_never_sends_parameters(sandbox, monkeypatch):
    seen = []
    monkeypatch.setattr(apps, "_launch", seen.append)
    monkeypatch.setattr(apps.shutil, "which", lambda name: name if name == "notepad.exe" else None)
    result = asyncio.run(apps.open_windows_app("记事本", wait_ms=0))
    assert result is None
    assert [a.target for a in seen] == ["notepad.exe"]

def test_translated_start_menu_name_maps_to_same_link_once(tmp_path, monkeypatch):
    links = tmp_path / "Windows Tools"
    links.mkdir()
    (links / "desktop.ini").touch()
    character_map = links / "Character Map.lnk"
    character_map.touch()
    plain = tmp_path / "Paint.lnk"
    plain.touch()
    original = links / "Example.lnk"
    original.touch()
    monkeypatch.setattr(apps, "_folders", lambda: [(tmp_path, True)])
    seen = []
    def names(paths):
        seen.extend(paths)
        return {str(character_map): "字符映射表.lnk", str(original): "Example"}
    monkeypatch.setattr(apps, "shortcut_display_names", names)
    catalog = apps._shortcuts()
    assert set(seen) == {str(character_map), str(original)}
    assert catalog["字符映射表"] == catalog["character map"] == [str(character_map)]
    assert catalog["paint"] == [str(plain)]
    assert catalog["example"] == [str(original)]
    monkeypatch.setattr(apps, "_shortcuts", lambda: catalog)
    _stub_targets(monkeypatch, lambda _: r"C:\Windows\System32\charmap.exe")
    monkeypatch.setattr(apps, "find_window", lambda *_: None)
    monkeypatch.setattr(apps, "_registered_exe", lambda *_: None)
    monkeypatch.setattr(apps.os.path, "isfile", lambda path: str(path).endswith("charmap.exe"))
    command = match_windows_app_request("打开字符映射表")
    assert command and command.args["text"] == "字符映射表"
    assert apps.resolve_windows_app("字符映射表").target.endswith("charmap.exe")

def test_exact_app_name_precedes_generic_suffix(sandbox, monkeypatch):
    monkeypatch.setattr(apps, "known_windows_app", lambda name: name in {"示例", "示例软件", "星空"})
    assert match_windows_app_request("打开示例软件").args["text"] == "示例软件"
    assert match_windows_app_request("打开星空这个应用").args["text"] == "星空"
    assert match_windows_app_request("打开星空阅读软件") is None


def test_catalog_prepare_is_async_once_and_does_not_resolve_targets(monkeypatch):
    jobs = []
    calls = []
    class Worker:
        def __init__(self, *, target, name, daemon):
            assert daemon
            self.target = target

        def start(self):
            jobs.append(self.target)

    monkeypatch.setattr(apps, "threading", SimpleNamespace(Thread=Worker))
    monkeypatch.setattr(apps, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(apps, "_shortcuts", lambda: calls.append("links"))
    monkeypatch.setattr(apps, "_packages", lambda: calls.append("packaged"))
    monkeypatch.setattr(apps, "shortcut_metadata", lambda _: pytest.fail("unexpected resolution"))
    apps.prepare_windows_apps.cache_clear()
    try:
        apps.prepare_windows_apps()
        apps.prepare_windows_apps()
        assert len(jobs) == 1 and not calls
        jobs[0]()
        assert calls == ["links", "packaged"]
    finally:
        apps.prepare_windows_apps.cache_clear()


def _installed_wegame(monkeypatch, label="英雄联盟wegame版"):
    # The Start menu and desktop expose the same installed entry.
    target = r"E:\Games\英雄联盟(26)\WeGameLauncher\launcher.exe"
    links = {label: ["menu", "desktop"], "英雄联盟卸载": ["uninstall"], "英雄联盟手游": ["mobile"]}
    paths = {"menu": target, "desktop": target, "uninstall": r"E:\Games\英雄联盟卸载.exe",
             "mobile": r"E:\Games\Mobile\launcher.exe"}
    monkeypatch.setattr(apps, "_shortcuts", lambda: links)
    _stub_targets(monkeypatch, paths.__getitem__)
    return target


def test_wegame_uses_registered_entry_not_raw_client_or_fragments(sandbox, monkeypatch):
    target = _installed_wegame(monkeypatch)
    monkeypatch.setattr(apps.shutil, "which", lambda _: r"E:\Games\LeagueClientUx.exe")
    for goal in ("打开我的英雄联盟", "打开英雄联盟", "打开英雄联盟WeGame版", "启动LOL",
                 "Open League of Legends", "请打开英雄聯盟。"):
        cmd = match_windows_app_request(goal)
        assert cmd and cmd.verb == "open_app"
        entry = apps.resolve_windows_app(cmd.args["text"])
        assert entry.wegame and entry.target == target
        assert "launcher.exe" not in entry.executables and "client.exe" not in entry.executables
        assert "LeagueClientUx.exe" in entry.executables
    assert apps.resolve_windows_app("英雄联盟手游").target.endswith(r"Mobile\launcher.exe")
    for text in ("英雄", "英雄联盟卸载", "英雄联盟助手", "英雄联盟手游版", "英雄联盟WeGame版卸载"):
        assert apps.resolve_windows_app(text) is None
    for goal in ("不要打开英雄联盟", "打开我的英雄联盟然后开始对局", "打开英雄联盟并登录", "打开我的英雄联盟卸载"):
        assert match_windows_app_request(goal) is None


def test_wegame_edition_requires_game_launcher_and_unambiguous_target(sandbox, monkeypatch):
    _installed_wegame(monkeypatch, label="另一个游戏 (wegame版)")
    assert apps.resolve_windows_app("另一个游戏").wegame
    _stub_targets(monkeypatch, lambda _: r"D:\Random\launcher.exe")
    assert apps.resolve_windows_app("另一个游戏") is None
    _stub_targets(monkeypatch, lambda key: rf"D:\{key}\WeGameLauncher\launcher.exe")
    with pytest.raises(ValueError, match="Several"):
        apps.resolve_windows_app("另一个游戏")


def test_game_handoff_requires_exact_parent_and_prefers_game(sandbox, monkeypatch):
    target = _installed_wegame(monkeypatch)
    game = replace(_WEIXIN, exe="LeagueClientUx.exe", class_name="RCLIENT")
    login = replace(_WEIXIN, exe="wegame.exe", class_name="TWINCONTROL", width=1513, height=850)
    foreground_game = []
    monkeypatch.setattr(apps, "find_window", lambda names, *_: login if "wegame.exe" in names else
                        (game if foreground_game else None))
    monkeypatch.setattr(apps, "launched_by", lambda pid, path: False)
    assert apps.find_windows_app_window("英雄联盟") is None
    monkeypatch.setattr(apps, "launched_by", lambda pid, path: pid == login.pid and path == target)
    window = asyncio.run(apps.open_windows_app("英雄联盟"))
    assert window == login and login.needs_user_confirmation
    assert replace(login, width=1210, height=680).needs_user_confirmation
    assert not replace(login, width=1600, height=900).needs_user_confirmation
    assert not replace(login, class_name="Chrome_WidgetWin_1").needs_user_confirmation
    foreground_game.append(True)
    assert asyncio.run(apps.open_windows_app("LOL")) == game


def test_wegame_dispatched_once_then_login_verified(sandbox, monkeypatch):
    target = _installed_wegame(monkeypatch)
    from skydive_agent.actions import windows_executor

    monkeypatch.setattr(windows_executor, "sys", SimpleNamespace(platform="win32"))
    login = replace(_WEIXIN, exe="wegame.exe", class_name="TWINCONTROL", width=1210, height=680)
    launches = []
    monkeypatch.setattr(apps, "find_window", lambda names, *_: login if launches and "wegame.exe" in names else None)
    monkeypatch.setattr(apps, "launched_by", lambda pid, path: pid == login.pid and path == target)
    monkeypatch.setattr(apps, "_launch", launches.append)
    cmd = match_windows_app_request("打开我的英雄联盟")
    result = asyncio.run(windows_executor.WindowsExecutor().execute(cmd, None))
    assert len(launches) == 1 and launches[0].target == target
    assert result.ok and result.needs_user_confirmation and result.app_stage == "wegame_login"
    assert target not in str(result.to_dict()) and "pid" not in result.to_dict()


@pytest.mark.parametrize("code,reason", [(1223, "app_launch_cancelled"), (5, "app_launch_denied"), (740, "app_launch_denied")])
def test_windows_permission_result_never_triggers_retry(sandbox, monkeypatch, code, reason):
    _installed_wegame(monkeypatch)
    launches = []

    def cancelled(app):
        launches.append(app)
        exc = OSError("Windows stopped the launch")
        exc.winerror = code
        raise exc

    monkeypatch.setattr(apps, "_launch", cancelled)
    with pytest.raises(RuntimeError, match=reason):
        asyncio.run(apps.open_windows_app("英雄联盟"))
    assert len(launches) == 1


def test_game_process_parent_requires_exact_path_and_releases_handle(monkeypatch):
    from skydive_agent.actions import windows_app_native as native

    closed = []
    def initial(handle, point):
        point._obj.th32ProcessID = 27
        point._obj.th32ParentProcessID = 64
        return True

    seen = []
    kernel = SimpleNamespace(CreateToolhelp32Snapshot=lambda *_: 75, Process32FirstW=initial,
                             Process32NextW=lambda *_: False, CloseHandle=closed.append)
    monkeypatch.setattr(native, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(native, "_api", lambda: (None, kernel, None, None))
    monkeypatch.setattr(native, "_owner", lambda pid, _: (seen.append(pid) or r"D:\游戏\WeGameLauncher\launcher.exe", ""))
    assert native.launched_by(27, r"d:\游戏\WEGAMELAUNCHER\Launcher.exe")
    assert not native.launched_by(27, r"D:\另一个游戏\WeGameLauncher\launcher.exe")
    assert not native.launched_by(28, r"D:\游戏\WeGameLauncher\launcher.exe")
    assert seen == [64, 64] and closed == [75, 75, 75]
    kernel.CreateToolhelp32Snapshot = lambda *_: native.c.c_void_p(-1).value
    assert not native.launched_by(27, r"D:\游戏\WeGameLauncher\launcher.exe")
    assert closed == [75, 75, 75]


def test_explicit_wegame_edition_never_uses_another_store(sandbox, monkeypatch):
    monkeypatch.setattr(apps, "_shortcuts", lambda: {"英雄联盟": ["other"]})
    _stub_targets(monkeypatch, lambda _: r"D:\Other\Client.exe")
    assert apps.resolve_windows_app("英雄联盟WeGame版") is None
    assert apps.resolve_windows_app("英雄联盟").target == r"D:\Other\Client.exe"


def test_timed_out_consent_does_not_queue_a_second_launch(sandbox, monkeypatch):
    import threading

    _installed_wegame(monkeypatch)
    monkeypatch.setattr(apps, "_PERMISSION_TIMEOUT", 0.1)
    entered = threading.Event()
    leave = threading.Event()
    starts = []

    def wait_for_confirmation(app):
        starts.append(app)
        entered.set()
        leave.wait(3.0)

    monkeypatch.setattr(apps, "_launch", wait_for_confirmation)

    async def run():
        try:
            first = asyncio.create_task(apps.open_windows_app("英雄联盟"))
            assert await asyncio.to_thread(entered.wait, 1)
            with pytest.raises(RuntimeError, match="app_launch_pending"):
                await first
            with pytest.raises(RuntimeError, match="app_launch_pending"):
                await apps.open_windows_app("League of Legends")
            assert len(starts) == 1
        finally:
            leave.set()

    asyncio.run(run())
    assert not apps._PENDING


def test_real_wegame_launch_uses_only_shortcut_target_and_working_dir(sandbox, monkeypatch):
    # Exercise the dispatch function using a fake shell, never request UAC.
    target = _installed_wegame(monkeypatch)
    received = []
    monkeypatch.setattr(apps, "launch_executable", lambda *args, **kwargs: received.append((args, kwargs)))
    assert apps.resolve_windows_app("英雄联盟").target == target
    _REAL_DISPATCH(apps.resolve_windows_app("英雄联盟"))
    assert received == [((target,), {"cwd": r"E:\Games\英雄联盟(26)\WeGameLauncher", "arguments": ""})]
