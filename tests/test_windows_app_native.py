"""Exercise launch attribution without launching a GUI or touching a real shortcut."""
from __future__ import annotations

import ctypes
import os
import sys
from types import SimpleNamespace

import pytest

from skydive_agent.actions import windows_app_native as native


_TARGET = r"D:\Apps\图形工具\launcher.exe"
_CHILD = r"D:\Apps\图形工具\bin\Studio.exe"


@pytest.fixture
def shell(monkeypatch):
    clock = SimpleNamespace(now=0.0)
    system = SimpleNamespace(
        clock=clock, closed=[], calls=[], parents={10: 1},
        paths={10: _TARGET}, births={10: 999}, windows={}, foreground=10, dialog_owner=12,
    )

    def dispatch(info):
        system.calls.append(info)
        info.hProcess = 0x100000006 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6

    def rect(hwnd, out):
        out._obj.right = 800
        out._obj.bottom = 600
        return True

    def pid_for_window(hwnd, pointer):
        pointer._obj.value = hwnd
        return 1

    def set_class(hwnd, buf, _):
        buf.value = system.windows[hwnd]

    user = SimpleNamespace(
        EnumWindows=lambda callback, _: all(callback(i, 0) for i in system.windows),
        GetForegroundWindow=lambda: system.foreground, GetWindowThreadProcessId=pid_for_window,
        GetWindowLongW=lambda *_: 0, GetClassNameW=set_class, GetWindowRect=rect,
        IsWindowVisible=lambda _: True, IsIconic=lambda _: False,
        GetWindow=lambda hwnd, kind: system.dialog_owner if kind == 4 else 0,
    )
    kernel = SimpleNamespace(GetProcessId=lambda _: 10, CloseHandle=system.closed.append)
    dwm = SimpleNamespace(DwmGetWindowAttribute=lambda *_: 0)
    system.kernel = kernel
    monkeypatch.setattr(native, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(native, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(native, "_launches", {})
    monkeypatch.setattr(native, "_execute", dispatch)
    monkeypatch.setattr(native, "_api", lambda: (user, kernel, dwm, lambda fn: fn))
    monkeypatch.setattr(native, "_started", lambda handle: 999)
    monkeypatch.setattr(native, "_process_start", lambda pid: system.births.get(pid, 0))
    monkeypatch.setattr(native, "_parents", lambda: dict(system.parents))
    monkeypatch.setattr(native, "_owner", lambda pid, _: (system.paths.get(pid, ""), ""))
    return system


def test_open_verb_and_opaque_arguments_no_shell_or_elevation(shell):
    args = '--profile "Default User"'
    folder = r"D:\Apps\图形工具"
    assert native.launch_executable(_TARGET, cwd=folder, arguments=args) == 10
    info, = shell.calls
    assert info.cbSize == ctypes.sizeof(native._ShellExecuteInfo)
    assert info.lpFile == _TARGET and info.lpDirectory == folder and info.lpParameters == args
    assert info.lpVerb == "open" and info.fMask == 0x540 and not info.hwnd
    assert shell.closed == [info.hProcess]
    assert args not in repr(native._launches)


@pytest.mark.parametrize("target,cwd,args", [
    ("notepad.exe", "", ""), ("https://example.org/test.exe", "", ""),
    (r"\\host\share\program.exe", "", ""), (r"D:\bad.lnk", "", ""),
    ('D:\\apps\\name.exe" -x "bad.exe', "", ""), (r"D:\foo:payload.exe", "", ""),
    (_TARGET, r"\\host\unc", ""), (_TARGET, "", "bad\narguments"),
    (_TARGET, "", "nul\0word"),
])
def test_unvalidated_paths_are_rejected(shell, target, cwd, args):
    with pytest.raises(ValueError):
        native.launch_executable(target, cwd=cwd, arguments=args)
    assert not shell.calls


def test_cancelled_shell_preserves_1223_and_closes_any_returned_handle(shell, monkeypatch):
    def cancel(info):
        info.hProcess = 33
        err = OSError("Cancelled")
        err.winerror = 1223
        raise err

    monkeypatch.setattr(native, "_execute", cancel)
    with pytest.raises(OSError) as error:
        native.launch_executable(_TARGET)
    assert error.value.winerror == 1223 and shell.closed == [33]
    assert not native._launches


def test_no_pid_for_shell_handoff_or_unknown_creation_time(shell, monkeypatch):
    monkeypatch.setattr(native, "_started", lambda handle: 0)
    assert native.launch_executable(_TARGET) == 0
    assert len(shell.closed) == 1
    monkeypatch.setattr(native, "_execute", lambda info: None)
    assert native.launch_executable(_TARGET) == 0
    assert len(shell.closed) == 1 and not native._launches


def test_disappeared_launcher_and_observed_grandchild(shell):
    pid = native.launch_executable(_TARGET)
    # Root exited before the first poll. Its child is a temporary relay.
    shell.parents = {20: pid, 30: 1}
    shell.births.update({20: 1020, 30: 900})
    shell.paths.update({20: r"D:\Apps\图形工具\relay.exe", 30: _CHILD})
    shell.windows = {30: "Main"}
    shell.foreground = 30
    assert native.find_launched_window(pid, _TARGET) is None
    shell.parents = {21: 20, 30: 1}
    shell.births[21] = 1021
    shell.paths[21] = _CHILD
    shell.windows[21] = "Main"
    shell.clock.now = 0.1
    assert native.find_launched_window(pid, _TARGET) is None
    shell.clock.now = 0.3
    win = native.find_launched_window(pid, _TARGET.swapcase())
    assert win and win.pid == 21 and win.exe == "Studio.exe"
    assert not win.foreground and not win.via_launcher
    assert native.find_launched_window(pid, r"C:\Unrelated\launcher.exe") is None
    assert native.find_launched_window(0, _TARGET) is None
    shell.clock.now = 100
    assert native.find_launched_window(pid, _TARGET) is None


def test_launch_time_snapshot_preserves_short_lived_relay(shell):
    shell.parents[12] = 10
    shell.births[12] = 1030
    pid = native.launch_executable(_TARGET)
    # The relay is gone before the very first window poll.
    shell.parents = {15: 12}
    shell.windows[15] = "Main"
    shell.paths[15] = _CHILD
    shell.births[15] = 1050
    assert native.find_launched_window(pid, _TARGET) is None
    shell.clock.now += 1
    assert native.find_launched_window(pid, _TARGET).pid == 15


def test_recycled_parent_cannot_claim_later_unrelated_children(shell):
    pid = native.launch_executable(_TARGET)
    shell.births[pid] = 1400
    assert native.find_launched_window(pid, _TARGET) is None
    shell.parents = {17: pid}
    shell.births[17] = 1500
    shell.paths[17] = _CHILD
    shell.windows[17] = "Main"
    assert native.find_launched_window(pid, _TARGET) is None
    shell.clock.now += 1
    assert native.find_launched_window(pid, _TARGET) is None


def test_dialog_based_main_window_beats_background_child(shell):
    shell.dialog_owner = 0
    shell.paths.update({10: _CHILD, 28: _TARGET})
    shell.parents[28] = 10
    shell.births[28] = 1030
    shell.windows = {28: "Helper", 10: "#32770"}
    pid = native.launch_executable(_CHILD)
    assert native.find_launched_window(pid, _CHILD) is None
    shell.clock.now += 0.2
    window = native.find_launched_window(pid, _CHILD)
    assert window.foreground and not window.via_launcher and window.pid == pid


@pytest.mark.parametrize("root_birth,child_birth", [(1200, 1201), (999, 998), (999, 0), (0, 1001)])
def test_reused_pid_older_process_or_inaccessible_parent_is_not_evidence(shell, root_birth, child_birth):
    pid = native.launch_executable(_TARGET)
    shell.parents[20] = pid
    shell.births.update({pid: root_birth, 20: child_birth})
    shell.paths[20] = _CHILD
    shell.windows[20] = "Main"
    assert native.find_launched_window(pid, _TARGET) is None
    shell.clock.now += 1
    assert native.find_launched_window(pid, _TARGET) is None


def test_launch_window_must_stabilize_and_not_be_a_splash(shell):
    shell.paths[10] = _CHILD
    pid = native.launch_executable(_CHILD)
    shell.windows[pid] = "SPLASHscreen"
    assert native.find_launched_window(pid, _CHILD) is None
    shell.clock.now += 1
    assert native.find_launched_window(pid, _CHILD) is None
    shell.windows[pid] = "Main"
    assert native.find_launched_window(pid, _CHILD) is None
    shell.clock.now += 0.05
    assert native.find_launched_window(pid, _CHILD) is None
    shell.windows.clear()
    assert native.find_launched_window(pid, _CHILD) is None
    shell.windows[pid] = "Main"
    shell.clock.now += 1
    assert native.find_launched_window(pid, _CHILD) is None
    shell.clock.now += 0.15
    win = native.find_launched_window(pid, _CHILD)
    assert win and win.foreground and not win.via_launcher


@pytest.mark.parametrize("path,cls,params", [
    (_TARGET, "Main", ""), (_CHILD, "#32770", ""), (_CHILD, "Main", "--dispatch"),
])
def test_launcher_only_modal_or_shared_host_is_partial(shell, path, cls, params):
    shell.paths[10] = path
    pid = native.launch_executable(path, arguments=params)
    shell.windows[pid] = cls
    assert native.find_launched_window(pid, path) is None
    shell.clock.now = 0.2
    assert native.find_launched_window(pid, path) is None
    shell.clock.now = 0.7
    win = native.find_launched_window(pid, path)
    assert win and win.foreground and win.via_launcher


def test_out_of_directory_broker_never_counts_as_target(shell):
    pid = native.launch_executable(_TARGET)
    shell.parents[20] = pid
    shell.births[20] = 1000
    shell.paths[20] = r"D:\Apps\图形工具辅助\Browser.exe"
    shell.windows[20] = "Main"
    assert native.find_launched_window(pid, _TARGET) is None
    shell.clock.now += 1
    assert native.find_launched_window(pid, _TARGET).via_launcher


def test_visible_launcher_not_mistaken_for_final_window_even_before_launch(shell):
    shell.windows[10] = "Main"
    assert native.find_window((_TARGET,)).via_launcher
    assert native.find_window((r"C:\OtherApp\launcher.exe",)) is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows native layout")
def test_win32_shell_layout_and_self_identity_without_launching_anything():
    wide = ctypes.sizeof(ctypes.c_void_p) == 8
    assert ctypes.sizeof(native._ShellExecuteInfo) == (112 if wide else 60)
    assert native._ShellExecuteInfo.hProcess.offset == (104 if wide else 56)
    pid = os.getpid()
    assert native._process_start(pid) > 0
    assert native._parents(pid)[pid] == os.getppid()
    assert native.find_launched_window(pid, _TARGET) is None


def test_verified_reactivation_requires_the_same_process_start_and_window(shell):
    shell.paths[10] = _CHILD
    shell.windows[10] = "Main"
    pid = native.launch_executable(_CHILD)
    assert native.find_launched_window(pid, _CHILD) is None
    shell.clock.now += 1
    active = native.find_launched_window(pid, _CHILD)
    assert active.process_start == 999
    shell.foreground = 50
    assert not native.find_verified_window(active).foreground
    shell.births[10] += 1
    assert native.find_verified_window(active) is None
    shell.births[10] -= 1
    shell.windows.clear()
    assert native.find_verified_window(active) is None


def test_product_directory_is_a_boundary_not_an_executable_prefix(shell):
    folder = r"D:\Library\studio"
    shell.foreground = 22
    shell.windows = {22: "Main", 27: "Main", 35: "SplashWindow"}
    shell.paths = {22: r"D:\Store\Steam.exe", 27: folder + r" Plus\Studio.exe", 35: folder + r"\Studio.exe"}
    assert native.find_window((), _directory=folder) is None
    shell.paths[27] = folder + r"\bin\Studio.exe"
    window = native.find_window((), _directory=folder.swapcase())
    assert window.pid == 27 and not window.foreground
