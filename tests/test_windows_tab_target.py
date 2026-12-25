import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from skydive_agent.actions import tab_target as guard
from skydive_agent.actions.local_windows import match_windows_command, tab_close_intent, defer_windows_partial


def test_close_intent():
    for text in ("帮我关闭此浏览器的标签页", "关掉当前标签页", "close this tab", "请关闭浏览器当前选项卡"):
        assert match_windows_command(text).verb == "close_current_tab"
        assert defer_windows_partial(text)
    for text in ("不要关闭标签页", "关闭所有标签页", "关闭当前标签页然后关闭窗口", "close two tabs"):
        assert tab_close_intent(text) == "ambiguous_tab_close"
        assert match_windows_command(text) is None


def node(kind, name, ident, *children):
    return SimpleNamespace(ControlTypeName=kind+"Control", Name=name, ProcessId=55,
                           IsOffscreen=False, IsEnabled=True, GetChildren=lambda: list(children),
                           GetRuntimeId=lambda: [ident], GetInvokePattern=Mock(),
                           GetSelectionItemPattern=lambda: SimpleNamespace(IsSelected=True))


@pytest.mark.parametrize("change", ["window", "tab", "cancel", "missing", "duplicate", "web", "closed"])
def test_only_pinned_tab_can_close(monkeypatch, change):
    target = (10, 55, 123, "Browser")
    btn = node("Button", "关闭标签页", 3)
    tab = node("TabItem", "Original", 2, btn)
    root = node("Window", "Browser", 1, tab)
    cancelled = threading.Event()
    foreground = Mock(side_effect=[target, None if change == "window" else target])
    monkeypatch.setattr(guard, "foreground_target", foreground)
    if change == "cancel":
        cancelled.set()
    elif change == "tab":
        root.GetChildren = Mock(side_effect=[[tab], [node("TabItem", "Original", 7, btn)]])
    elif change == "missing":
        tab.GetChildren = lambda: []
    elif change == "duplicate":
        root.GetChildren = lambda: [tab, tab]
    elif change == "web":
        root.GetChildren = lambda: [node("Document", "page", 8, tab)]
    monkeypatch.setattr(guard.ctypes, "windll", SimpleNamespace(user32=SimpleNamespace(IsWindow=lambda _: False)), raising=False)
    assert guard.close_bound_tab(target, root, cancelled) == (change == "closed")
    assert btn.GetInvokePattern.return_value.Invoke.call_count == int(change == "closed")


def test_no_browser_never_issues_input(monkeypatch):
    monkeypatch.setattr(guard, "foreground_target", lambda: None)
    assert not asyncio.run(guard.close_selected_tab())
