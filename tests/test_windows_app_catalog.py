"""Adversarial and held-out Windows app names. No installed applications are opened."""
from __future__ import annotations

import asyncio
import ntpath
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from skydive_agent.actions import windows_app_metadata as metadata, windows_apps as apps
from skydive_agent.actions.parser import match_windows_app_request
from skydive_agent.actions.windows_app_catalog import (
    AppIndex, AppNotFound, AppSelectionError, Entry, compact, key, shortcut_arguments,
)
from skydive_agent.actions.windows_app_metadata import ShortcutMetadata
from skydive_agent.actions.windows_app_native import WindowsAppWindow


_REAL_INDEX = apps._index


@pytest.fixture
def machine(monkeypatch):
    local = SimpleNamespace(
        links={}, details={}, aliases={}, paths={}, titles={}, packages={}, launched=[], windows=[],
    )

    def link(name, target, args="", cwd=""):
        file = f"link{len(local.details)}"
        local.links.setdefault(name, []).append(file)
        local.details[file] = ShortcutMetadata(target, args, cwd)
        return file

    local.add = link
    monkeypatch.setattr(apps, "_snapshot", None)
    monkeypatch.setattr(apps, "_shortcuts", lambda: local.links)
    monkeypatch.setattr(apps, "_index", lambda **_: apps._build_index(local.links, local.packages))
    monkeypatch.setattr(apps, "_packages", lambda: local.packages)
    monkeypatch.setattr(apps, "registry_names", lambda: (local.paths, local.titles, set()))
    monkeypatch.setattr(apps, "metadata_session", nullcontext)
    monkeypatch.setattr(apps, "shortcut_metadata", local.details.get)
    monkeypatch.setattr(apps, "executable_labels", lambda p: local.aliases.get(p, ()))
    monkeypatch.setattr(metadata, "_drive_type", lambda: lambda _: 3)
    monkeypatch.setattr(apps.os.path, "isfile", lambda path: str(path).endswith(".exe"))
    monkeypatch.setattr(apps, "find_window", lambda names, *_: next((win for path, win in local.windows if path in names), None))
    monkeypatch.setattr(apps, "activate_window", lambda *_: pytest.fail("unexpected focus"))
    monkeypatch.setattr(apps, "_registered_exe", lambda *_: None)
    monkeypatch.setattr(apps.shutil, "which", lambda *_: None)
    monkeypatch.setattr(apps, "launch_executable", lambda *a, **k: local.launched.append((a, k)))
    monkeypatch.setattr(apps, "activate_package", lambda *_: pytest.fail("unexpected package launch"))
    monkeypatch.setattr(apps, "_VERIFIED", {})
    return local


def test_new_product_version_metadata_and_both_languages(machine):
    path = r"D:\Maker\bin\canvas23.exe"
    machine.add("岚图工作室 2027 (x64)", path)
    machine.aliases[path] = ("Mist-Canvas Desktop", "Mist Painter")
    machine.titles[ntpath.normcase(path)] = {"云画板 专业版"}
    machine.titles[r"d:\else\canvas23.exe"] = {"别的产品"}
    for phrase in ("打开我的岚图工作室", "open my MistCanvas", "拉起 Mist Painter", "启动 canvas23.exe",
                   "请帮我打开云画板", "把岚图工作室 2027打开", "打开Ｍｉｓｔ＿Ｃａｎｖａｓ"):
        cmd = match_windows_app_request(phrase)
        assert cmd and apps.resolve_windows_app(cmd.args["text"]).target == path, phrase
    assert not apps.resolve_windows_app("别的产品")
    assert not apps.resolve_windows_app("Mist")
    assert not apps.resolve_windows_app("Launcher")
    assert compact("C++") != compact("C#")
    assert "岚图工作室" not in apps.WINDOWS_APP_ALIASES


def test_local_registry_only_and_display_icon_is_not_a_launch_source(machine):
    path = r"C:\North\bin\north.exe"
    machine.paths[path] = {"north"}
    machine.aliases[path] = ("North Pole",)
    machine.titles[ntpath.normcase(path)] = {"北极星 4.0"}
    machine.titles[r"d:\random\bad.exe"] = {"不明工具"}
    machine.add("无关工具", r"C:\Else\utility.exe")
    for name in ("north", "North-Pole", "北极星"):
        assert apps.resolve_windows_app(name).target == path
    assert not apps.resolve_windows_app("不明工具")
    assert not machine.launched


@pytest.mark.parametrize("separate", ["drive", "version", "working_directory", "edition", "package"])
def test_clarification_choices_round_trip_to_unique_launch_without_path(machine, separate):
    a, b = r"C:\Vendor\App.exe", r"D:\Vendor\App.exe"
    if separate == "package":
        machine.packages["SkyMap"] = ["BlueMaps_00123456789ab!App", "RedMaps_00123456789ab!App"]
    elif separate == "edition":
        machine.add("SkyMap 3", a)
        machine.add("SkyMap 4", b)
    elif separate == "drive":
        machine.add("SkyMap", a)
        machine.add("SkyMap", b)
    else:
        machine.add("SkyMap", a, cwd=r"C:\Current")
        machine.add("SkyMap", a, cwd=r"C:\Build\4.2.1" if separate == "version" else "")
    with pytest.raises(AppSelectionError, match="Several") as info:
        asyncio.run(apps.open_windows_app("SkyMap"))
    options = info.value.choices
    assert len(options) == 2 and not machine.launched
    assert all(":" not in s and "\\" not in s for s in options)
    assert len({apps.resolve_windows_app(s).identity for s in options}) == 2


def test_typo_and_substring_never_choose_automatically(machine):
    machine.add("Map-Board Desktop", r"D:\North\map.exe")
    with pytest.raises(AppNotFound) as info:
        asyncio.run(apps.open_windows_app("MapBorad"))
    assert info.value.choices == ("Map-Board Desktop",)
    for phrase in ("MapB", "不存在的程序ABC"):
        with pytest.raises(AppNotFound):
            asyncio.run(apps.open_windows_app(phrase))
    assert not machine.launched


def test_priority_exact_compact_shorter_alias_and_distinct_product(machine):
    index = AppIndex()
    first = Entry("Dust-Pro", r"C:\Other\App.exe")
    second = Entry("Dust Pro 2025", r"D:\Other\App.exe")
    third = Entry("Pro Plus", r"C:\Else\pro.exe")
    for entry in (first, second, third):
        index.add(entry, [entry.label], ["Dust Pro", "Other Studio"])
    assert index.choose("Dust-Pro") == index.choose("DustPro") == first
    assert index.choose("Dust Pro 2025") == second
    assert index.choose("Dust") is None
    with pytest.raises(AppSelectionError) as info:
        index.choose("Other Studio")
    assert len(info.value.choices) == 3
    assert key("Ｄｕｓｔ.exe") == "dust"


def test_browser_metadata_duplicate_but_profiles_are_distinct(machine):
    path = r"C:\Browser\Base.exe"
    for origin in ("desktop", "start-menu"):
        machine.add("Air Browse", path, "--source-shortcut-location=" + origin)
    assert apps.resolve_windows_app("Air Browse").identity == Entry("", path).identity
    machine.add("Air Browse", path, '--profile-directory="Profile 2" --source-shortcut-location=desktop')
    with pytest.raises(AppSelectionError):
        apps.resolve_windows_app("Air Browse")
    assert not machine.launched


@pytest.mark.parametrize("name,exe,args", [
    ("Control", "cmd.exe", "/k local-script.bat"),
    ("Control", "python.exe", "-c invalid"),
    ("Control", "pwsh.exe", "-Command unsafe"),
    ("Control", "client.exe", "--game-id=one --delete"),
    ("Control", "client.exe", "--channel=red && other"),
    ("Control", "client.exe", "--channel=red\n--app-id=two"),
    ("Control", "client.exe", "--profile-directory=Other --source-shortcut-location=desktop"),
    ("Control", "client.exe", "https://example.invalid/"),
    ("Control", "client.exe", "--source-shortcut-location=unknown"),
])
def test_unsupported_mode_never_falls_back_to_unparameterized_command(machine, name, exe, args):
    machine.add(name, "D:\\Users\\" + exe, args)
    machine.add("Other", r"D:\Else\other.exe")
    machine.aliases[r"D:\Else\other.exe"] = (name,)
    with pytest.raises(AppSelectionError, match="unsupported_app_entry"):
        asyncio.run(apps.open_windows_app(name))
    assert not machine.launched


def test_registered_host_mode_is_preserved_and_revalidated_at_click(machine):
    target, cwd = r"D:\Suite\scene.exe", r"D:\Project"
    link = machine.add("Blue Puzzle", target, "--game-id=814 --channel=main", cwd)
    machine.add("Red Puzzle", target, "--game-id=815", cwd)
    blue = apps.resolve_windows_app("Blue Puzzle")
    assert blue.identity != apps.resolve_windows_app("Red Puzzle").identity
    assert not apps.resolve_windows_app("scene")
    assert "--game-id" not in repr(blue)
    apps._launch(blue)
    assert machine.launched == [((target,), {"cwd": cwd, "arguments": "--game-id=814 --channel=main"})]
    for altered in (ShortcutMetadata(target, "--game-id=815", cwd), ShortcutMetadata(target, "/cmd", cwd), None):
        machine.details[link] = altered
        with pytest.raises(AppSelectionError, match="app_entry_changed"):
            apps._launch(blue)
    assert len(machine.launched) == 1
    assert shortcut_arguments("perfmon.exe", "/res") == "/res"
    assert shortcut_arguments("perfmon.exe", "/res /other") is None


def test_refresh_after_install_is_bounded(machine, monkeypatch):
    clock = SimpleNamespace(now=1)
    calls = []

    def links():
        calls.append(True)
        result = apps._ShortcutNames()
        result.folders.add("menu")
        result.update(machine.links)
        return result

    monkeypatch.setattr(apps, "_index", _REAL_INDEX)
    monkeypatch.setattr(apps, "_shortcuts", links)
    monkeypatch.setattr(apps, "_stamp", lambda path: len(machine.links))
    monkeypatch.setattr(apps, "time", SimpleNamespace(monotonic=lambda: clock.now))
    assert apps.resolve_windows_app("NewLens") is None
    clock.now += 6
    machine.add("NewLens", r"C:\Editor\lens.exe")
    asyncio.run(apps.open_windows_app("NewLens", wait_ms=0))
    assert len(calls) == 2 and len(machine.launched) == 1
    for _ in range(2):
        with pytest.raises(AppNotFound):
            asyncio.run(apps.open_windows_app("Nonexistent"))
    assert len(calls) == 2


def test_duplicate_during_window_validation_dispatches_once_then_reuses_verified_child(machine, monkeypatch):
    target = r"D:\Green\launcher.exe"
    machine.add("Green Desk", target)
    child = WindowsAppWindow(111, 125, "workbench.exe", True, False, process_start=1027)
    verified = []

    async def run():
        started, ready = asyncio.Event(), asyncio.Event()

        async def validate(app, win, pid, wait_ms):
            if win is not None:
                return win
            started.set()
            await ready.wait()
            return child

        monkeypatch.setattr(apps, "_verify_foreground", validate)
        monkeypatch.setattr(apps, "find_verified_window", lambda w: verified.append(w) or child)
        first = asyncio.create_task(apps.open_windows_app("GreenDesk"))
        await asyncio.wait_for(started.wait(), timeout=2)
        with pytest.raises(RuntimeError, match="app_launch_pending"):
            await apps.open_windows_app("Green Desk")
        ready.set()
        assert await first == child
        assert await apps.open_windows_app("Green Desk") == child
        assert verified == [child]
        assert not apps._VERIFYING and not apps._PENDING

    asyncio.run(run())
    assert len(machine.launched) == 1


def test_different_profile_and_same_basename_do_not_count_as_success(machine):
    left, right = r"D:\One\work.exe", r"C:\Different\work.exe"
    machine.add("One", left, "--channel=one")
    machine.add("Two", right)
    other = WindowsAppWindow(10, 11, "work.exe", True, False)
    machine.windows = [(right, other)]
    assert apps.find_windows_app_window("One") is None
    assert apps.find_windows_app_window("Two") == other
    assert not machine.launched


def test_expired_catalog_refresh_does_not_block_a_known_app_or_start_duplicate_scans(machine, monkeypatch):
    from threading import Event

    path = r"C:\Office\App.exe"
    machine.add("NewCanvas", path)
    initial = apps._Snapshot(apps._index(), -1000, {})
    ready, release, finished = Event(), Event(), Event()
    calls = []

    def slow_build():
        try:
            calls.append(1)
            ready.set()
            assert release.wait(2)
            return apps._Snapshot(initial.index, 1e15, {})
        finally:
            finished.set()

    monkeypatch.setattr(apps, "_index", _REAL_INDEX)
    monkeypatch.setattr(apps, "_snapshot", initial)
    monkeypatch.setattr(apps._Snapshot, "read", staticmethod(slow_build))
    try:
        assert apps.resolve_windows_app("NewCanvas").target == path
        assert ready.wait(2)
        assert apps.resolve_windows_app("NewCanvas").target == path
        assert calls == [1] and not finished.is_set()
    finally:
        release.set()
    assert finished.wait(2)
    with apps._INDEX_LOCK:
        assert apps._snapshot is not initial


def test_installed_game_without_link_uses_registered_platform_and_bound_directory(machine, monkeypatch):
    root = r"D:\Library\steamapps\common\Orchard"
    info = metadata.GameInstall("果园之旅：新世界", "Orchard: New World", r"C:\Store\Steam.exe", root)
    monkeypatch.setattr(apps, "registry_names", lambda: ({}, {}, {"205", "206"}))
    monkeypatch.setattr(apps, "steam_install", lambda n: info if n == "205" else None)
    machine.add("Old title", info.client, "-applaunch 206")
    for phrase in ("打开我的果园之旅：新世界", "打开果园之旅新世界", "open Orchard: New World"):
        cmd = match_windows_app_request(phrase)
        assert cmd and cmd.verb == "open_app"
        game = apps.resolve_windows_app(cmd.args["text"])
        assert game.install_dir == root and game.arguments == "-applaunch 205"
        assert game.target == info.client
    with pytest.raises(AppSelectionError):
        apps.resolve_windows_app("Old title")
    for forbidden in ("steam://rungameid/205", r"C:\Store\Steam.exe", "ms-settings:privacy", "Steam -applaunch 205"):
        with pytest.raises(ValueError):
            apps.resolve_windows_app(forbidden)
    monkeypatch.setattr(apps, "find_window", lambda names, *, _directory: None if _directory == root else pytest.fail("storefront"))
    assert apps._resolved_window(game) is None
    apps._launch(game)
    assert machine.launched == [((info.client,), {"cwd": r"C:\Store", "arguments": "-applaunch 205"})]
    monkeypatch.setattr(apps, "steam_install", lambda n: None)
    with pytest.raises(AppSelectionError, match="app_entry_changed"):
        apps._launch(game)
    assert len(machine.launched) == 1


def test_suite_prompt_prefers_main_apps_without_disabling_an_exact_utility():
    index = AppIndex()
    for i, title in enumerate(("A 语言首选项", "B Telemetry", "三维建模", "手绘", "渲染", "A Diagnostic")):
        app = Entry(title, rf"D:\Tools\Program{i}.exe")
        index.add(app, [title], ["星图套件"])
    with pytest.raises(AppSelectionError) as info:
        index.choose("星图套件")
    assert set(info.value.choices) == {"三维建模", "手绘", "渲染"}
    assert index.choose("B Telemetry").target.endswith("Program1.exe")


def test_misspelled_candidate_preserves_similarity_over_alphabetical_order():
    index = AppIndex()
    for i, title in enumerate(("Art Wand Lite", "Art Wand", "Art Wand Studio")):
        app = Entry(title, rf"D:\Programs\Entry{i}.exe")
        index.add(app, [title])
    assert index.suggestions("ArtWan")[0] == "Art Wand"
