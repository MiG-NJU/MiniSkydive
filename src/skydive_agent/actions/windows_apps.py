"""Resolve local Windows application names, then verify the foreground window.

No shell command, arbitrary URL or user-supplied path is evaluated. Pinned taskbar
buttons are not required. Only registered, validated shortcut modes are
eligible. Raw paths, arguments and the full index remain on the user's PC.
"""
from __future__ import annotations

import asyncio
import ctypes
import ntpath
import os
import re
import shutil
import sys
import threading
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from .windows_app_catalog import (
    AppIndex, AppNotFound, AppSelectionError, Entry, key as _key, registry_names,
    shortcut_arguments, title_text, usable_label, useful_alias,
)
from .windows_app_metadata import executable_labels, local_path, metadata_session, shortcut_metadata, steam_install
from .windows_app_native import (
    WindowsAppWindow, activate_package, activate_window, find_window, launched_by, packaged_apps,
    find_launched_window, find_verified_window, launch_executable, shortcut_display_names,
)

# Each group starts with its executable (or the Settings URI). Alternate
# marketing names also match localized Start menu labels and .lnk files.
_NAMES = {
    "chrome.exe": ("chrome", "google chrome", "浏览器", "谷歌浏览器", "谷歌浏览器电脑版"),
    "msedge.exe": ("edge", "microsoft edge", "微软浏览器", "edge浏览器"),
    "firefox.exe": ("firefox", "mozilla firefox", "火狐", "火狐浏览器"),
    "notepad.exe": ("notepad", "记事本", "备忘录", "notes"),
    "calc.exe": ("calculator", "calc", "计算器"),
    "mspaint.exe": ("paint", "mspaint", "画图", "画板", "白板", "freeform"),
    "explorer.exe": ("explorer", "file explorer", "finder", "访达", "文件资源管理器", "文件管理器", "资源管理器"),
    "cmd.exe": ("cmd", "command prompt", "命令提示符"),
    "powershell.exe": ("powershell", "windows powershell"),
    "wt.exe": ("terminal", "windows terminal", "终端"),
    "Code.exe": ("vscode", "vs code", "visual studio code", "code"),
    "taskmgr.exe": ("task manager", "任务管理器"),
    "ms-settings:": ("settings", "system settings", "windows settings", "系统设置", "windows 设置", "设置"),
    "control.exe": ("control panel", "控制面板"),
    "LeagueClientUx.exe": ("英雄联盟", "英雄聯盟", "league of legends", "lol"),
    "Weixin.exe": ("wechat", "weixin", "微信", "微信电脑版", "电脑版微信", "微信客户端"),
    "WXWork.exe": ("企业微信", "wecom", "wxwork"),
    "QQ.exe": ("qq", "腾讯qq"),
    "QQMusic.exe": ("qq音乐", "qq music"),
    "Feishu.exe": ("feishu", "lark", "飞书"),
    "DingTalk.exe": ("dingtalk", "钉钉"),
    "cloudmusic.exe": ("网易云音乐", "netease music"),
    "wemeetapp.exe": ("腾讯会议", "tencent meeting"),
    "BaiduNetdisk.exe": ("百度网盘", "baidu netdisk"),
    "wps.exe": ("wps", "wps office"),
    "WINWORD.EXE": ("word", "microsoft word"),
    "EXCEL.EXE": ("excel", "microsoft excel"),
    "POWERPNT.EXE": ("powerpoint", "microsoft powerpoint", "ppt"),
}
WINDOWS_APP_ALIASES = {
    alias: target for target, aliases in _NAMES.items()
    for alias in (*aliases, ntpath.splitext(target)[0].casefold())
}
# Launcher stubs, legacy versions and packaged applications can have a
# different owner process from the executable used to start the app.
_OWNERS = {
    "LeagueClientUx.exe": ("LeagueClient.exe", "League of Legends.exe"),
    "Weixin.exe": ("WeChat.exe",),
    "Feishu.exe": ("Lark.exe",),
    "calc.exe": ("CalculatorApp.exe", "Calculator.exe"),
    "wt.exe": ("WindowsTerminal.exe",),
    "ms-settings:": ("SystemSettings.exe",),
    "control.exe": ("explorer.exe",),
}

_BAD_NAME = re.compile(r'[\x00-\x1f\x7f"<>|:*/\\?&^;$%\x60]|\.\.|(?:^|\s)-{1,2}\S')
_SETTINGS_PAGE = re.compile(r"ms-settings:[a-z0-9][a-z0-9-]{0,115}", re.ASCII | re.I)
_HELPERS = re.compile(
    r"(?:.*(?:卸载|uninstall).*|uninst?\d*|updater?|shutdown|regsvr32|rundll32|mshta|wscript|cscript)\.exe",
    re.I,
)
_PACKAGE_ID = re.compile(r"[\w.-]+_[a-zA-Z0-9]{13}![\w.-]+")


@dataclass(frozen=True)
class WindowsApp:
    target: str
    executables: tuple[str, ...]
    appid: str = ""
    wegame: bool = False
    arguments: str = field(default="", repr=False)
    cwd: str = field(default="", repr=False)
    link: str = field(default="", repr=False)
    install_dir: str = field(default="", repr=False)

    @property
    def identity(self) -> tuple[str, str, str]:
        return Entry("", self.target, cwd=self.cwd, arguments=self.arguments, appid=self.appid).identity


_WEGAME_LABEL = re.compile(r"(.+?)\s*(?:wegame\s*版|\(wegame\s*版\))")


def _identity(name: str) -> tuple[str, str, tuple[str, ...]]:
    key = _key(name)
    if not key or len(name) > 128 or (
        name.casefold() != "ms-settings:" and (_BAD_NAME.search(title_text(name)) or _BAD_NAME.search(key))
    ):
        raise ValueError("Unsafe Windows application name: use an installed name without arguments or paths")
    # Treat a publisher edition as a full label, never as an arbitrary
    # prefix. The unsuffixed game may already have its own running window.
    edition = _WEGAME_LABEL.fullmatch(key)
    primary = WINDOWS_APP_ALIASES.get(key, key + ".exe")
    if primary != "ms-settings:" and _BAD_NAME.search(primary):
        raise ValueError("Unsafe Windows application target")
    if edition and edition[1] in _NAMES["LeagueClientUx.exe"]:
        primary = "LeagueClientUx.exe"
    owners = ((primary,) if primary.casefold().endswith(".exe") else ()) + _OWNERS.get(primary, ())
    return key, primary, owners


def _local_exe(path: str) -> str | None:
    path = local_path(path.strip())
    if not path.casefold().endswith(".exe") or _HELPERS.fullmatch(ntpath.basename(path)):
        return None
    return path if os.path.isfile(path) else None


def _registered_exe(exe: str) -> str | None:
    if sys.platform != "win32":
        return None
    import winreg

    key = r"Software\Microsoft\Windows\CurrentVersion\App Paths" + "\\" + exe
    locations = [(key, "")]
    if exe in ("Weixin.exe", "WeChat.exe"):
        locations.append((r"Software\Tencent" + "\\" + exe[:-4], "InstallPath"))
    for subkey, value in locations:
        for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
                try:
                    with winreg.OpenKey(root, subkey, 0, winreg.KEY_READ | view) as handle:
                        path, _ = winreg.QueryValueEx(handle, value)
                    if isinstance(path, str):
                        target = ntpath.join(path.strip('"'), exe) if value else path
                        if result := _local_exe(target):
                            if ntpath.basename(result).casefold() == exe.casefold():
                                return result
                except OSError:
                    pass
    return None


def _folders() -> list[tuple[Path, bool]]:
    if sys.platform != "win32":
        return []
    # Respect redirected user and public desktops. Never recurse into personal
    # files on the desktop or depend on the process's current working directory.
    shell = ctypes.WinDLL("shell32")
    result: list[tuple[Path, bool]] = []
    for csidl in (2, 23, 16, 25):  # Programs, CommonPrograms, DesktopDirectory, CommonDesktopDirectory
        buf = ctypes.create_unicode_buffer(260)
        if shell.SHGetFolderPathW(None, csidl, None, 0, buf) == 0 and re.match(r"^[A-Za-z]:\\", buf.value):
            result.append((Path(buf.value), csidl in (2, 23)))
    return result


class _ShortcutNames(dict):
    def __init__(self):
        super().__init__()
        self.display: dict[str, str] = {}
        self.folders: set[Path] = set()


def _shortcuts() -> _ShortcutNames:
    catalog = _ShortcutNames()
    # Windows keeps many translated shortcut names in desktop.ini, e.g.
    # "Character Map.lnk" is displayed as "字符映射表" on zh-CN systems.
    localizable: dict[Path, bool] = {}
    paths: list[str] = []

    def add(name: str, path: str) -> None:
        stem = re.sub(r"\.lnk$", "", name, flags=re.I)
        stem = re.sub(r"\s+-\s+(?:快捷方式|Shortcut)$", "", stem, flags=re.I)
        catalog.display.setdefault(_key(stem), stem)
        existing = catalog.setdefault(_key(stem), [])
        if path not in existing:
            existing.append(path)

    for root, recurse in _folders():
        try:
            catalog.folders.add(root)
            for link in root.glob("**/*.lnk" if recurse else "*.lnk"):
                catalog.folders.add(link.parent)
                add(link.name, str(link))
                if link.parent not in localizable:
                    localizable[link.parent] = (link.parent / "desktop.ini").is_file()
                if localizable[link.parent]:
                    paths.append(str(link))
        except OSError:
            continue
    for path, label in shortcut_display_names(paths).items():
        add(label, path)
    return catalog


def _packages() -> dict[str, list[str]]:
    catalog: dict[str, list[str]] = {}
    for name, ident in packaged_apps():
        if name and _PACKAGE_ID.fullmatch(ident):
            catalog.setdefault(_key(name), []).append(ident)
    return catalog


@lru_cache(maxsize=1)
def prepare_windows_apps() -> None:
    """Start one non-blocking local catalogue lookup per Windows process.

    Build a local-only index. The selected shortcut is checked again at
    dispatch so changes cannot silently switch a program or its profile.
    """
    if sys.platform != "win32":
        return

    def warm() -> None:
        try:
            _index()
        except OSError:
            pass  # Discovery remains available on demand.

    threading.Thread(target=warm, name="MiniSkydive-AppNames", daemon=True).start()


def _link_entry(path: str, label: str) -> Entry | None:
    metadata = shortcut_metadata(path)
    if not metadata or not (target := _local_exe(metadata.target)):
        return None
    args = shortcut_arguments(target, metadata.arguments)
    if args is None:
        raise AppSelectionError("unsupported_app_entry")
    cwd = metadata.cwd or ntpath.dirname(target)
    if not local_path(cwd):
        return None
    if args and ntpath.basename(target).casefold() == "steam.exe":
        match = re.fullmatch(r"-applaunch\s+([1-9][0-9]{0,9})", args, re.I)
        game = steam_install(match[1]) if match else None
        if not game or ntpath.normcase(game.client) != ntpath.normcase(target):
            raise AppSelectionError("unsupported_app_entry")
        return Entry(label, target, path, cwd, "-applaunch " + match[1], install_dir=game.directory)
    return Entry(label, target, path, cwd, args)


def _build_index(links: dict[str, list[str]], packages: dict[str, list[str]]) -> AppIndex:
    index = AppIndex()
    paths, titles, game_ids = registry_names()
    by_link: dict[str, list[str]] = {}
    display = getattr(links, "display", {})
    for label, items in links.items():
        if not usable_label(label):
            continue
        for link in items:
            by_link.setdefault(link, []).append(display.get(label, label))
    versions: dict[str, tuple[str, ...]] = {}
    with metadata_session():
        for link, names in by_link.items():
            try:
                entry = _link_entry(link, names[-1])
            except AppSelectionError:
                index.blocked.update(_key(n) for n in names)
                continue
            if not entry:
                continue
            target = ntpath.normcase(entry.target)
            # Never associate a shared host's product name with one of its
            # many modes. Folder or display hints must point to a real entry.
            aliases: list[str] = []
            if not entry.mode or ntpath.basename(target) == "pwsh.exe":
                if target not in versions:
                    versions[target] = executable_labels(entry.target)
                aliases.extend(versions[target])
                aliases.extend(titles.get(target, ()))
                aliases.append(ntpath.basename(target)[:-4])
            if edition := _WEGAME_LABEL.fullmatch(_key(entry.label)):
                if not target.endswith(r"\wegamelauncher\launcher.exe"):
                    continue
                aliases.append(edition[1])
            index.add(entry, names, aliases)
    for path, names in paths.items():
        if not (target := _local_exe(path)):
            continue
        normalized = ntpath.normcase(target)
        if normalized in versions:
            continue
        entry = Entry(sorted(names)[0], target)
        index.add(entry, (), (*names, *executable_labels(target), *titles.get(normalized, ())))
    for label, identifiers in packages.items():
        if usable_label(label):
            for appid in identifiers:
                if _PACKAGE_ID.fullmatch(appid):
                    index.add(Entry(label, appid=appid), [label])
    for ident in sorted(game_ids):
        if installed := steam_install(ident):
            entry = Entry(installed.title, installed.client, cwd=ntpath.dirname(installed.client),
                          arguments="-applaunch " + ident, install_dir=installed.directory)
            index.add(entry, [installed.title, installed.alternate])
    index.qualify_duplicates()
    return index


def _stamp(folder: Path) -> int:
    try:
        return folder.stat().st_mtime_ns
    except OSError:
        return -1


@dataclass(frozen=True)
class _Snapshot:
    index: AppIndex
    built_at: float
    folders: dict[Path, int]

    @classmethod
    def read(cls) -> _Snapshot:
        links = _shortcuts()
        packages = _packages()
        folders = set(links.folders)
        if local := os.environ.get("LOCALAPPDATA"):
            folders.add(Path(local) / "Packages")
        stamps = {folder: _stamp(folder) for folder in folders}
        return cls(_build_index(links, packages), time.monotonic(), stamps)


_INDEX_LOCK = threading.Lock()
_snapshot: _Snapshot | None = None


def _refresh_index() -> None:
    global _snapshot
    try:
        _snapshot = _Snapshot.read()
    except OSError:
        pass  # Still use the last good snapshot. Dispatch re-reads the selected shortcut.
    finally:
        _INDEX_LOCK.release()


def _index(*, refresh_miss: bool = False) -> AppIndex:
    """Keep hot hits off the scanner. Never refresh on every partial or typo."""
    global _snapshot
    current = _snapshot
    if current is not None:
        age = time.monotonic() - current.built_at
        changed = refresh_miss and age >= 1 and (
            age > 120 or any(_stamp(path) != stamp for path, stamp in current.folders.items())
        )
        if not changed:
            if age > 120 and _INDEX_LOCK.acquire(blocking=False):
                try:
                    threading.Thread(target=_refresh_index, name="MiniSkydive-AppRefresh", daemon=True).start()
                except RuntimeError:
                    _INDEX_LOCK.release()
            return current.index
    # Initial prewarm or the first miss after a Start menu change.
    with _INDEX_LOCK:
        if _snapshot is None or _snapshot is current:
            _snapshot = _Snapshot.read()
        return _snapshot.index


def _invalidate_catalog() -> None:
    global _snapshot
    with _INDEX_LOCK:
        _snapshot = None


def _from_entry(entry: Entry, owners: tuple[str, ...]) -> WindowsApp:
    if entry.appid:
        return WindowsApp("", owners, appid=entry.appid)
    target = entry.target
    wegame = ntpath.normcase(target).endswith(r"\wegamelauncher\launcher.exe")
    # Process basenames from unrelated installations are not proof of identity.
    executables = owners if wegame else (target, *owners)
    return WindowsApp(target, executables, wegame=wegame, arguments=entry.arguments,
                      cwd=entry.cwd or ntpath.dirname(target), link=entry.link, install_dir=entry.install_dir)


def resolve_windows_app(name: str) -> WindowsApp | None:
    """Return one verified local entry or explicitly decline to guess."""
    key, primary, owners = _identity(name)
    if primary == "ms-settings:":
        return WindowsApp(primary, owners)
    # Preserve the built-in Windows commands and legacy registered aliases.
    # Unknown input never goes through PATH or an arbitrary shell command.
    candidates = (primary, "WeChat.exe") if primary == "Weixin.exe" else (primary,)
    if primary == "LeagueClientUx.exe":
        candidates = ()  # Never run a raw in-game executable.
    index = _index()
    aliases = _NAMES.get(primary, ())
    edition = _WEGAME_LABEL.fullmatch(key)
    if edition:
        aliases = tuple(n + "wegame版" for n in aliases)
    if entry := index.choose(key, aliases):
        return _from_entry(entry, owners if primary in _NAMES else ())
    # PATH is a fallback for fixed aliases only. Never let a generic command
    # override an installed shortcut's launch mode or working directory.
    if primary in _NAMES and not edition:
        for exe in candidates:
            if target := shutil.which(exe):
                if ntpath.basename(target).casefold() == exe.casefold() and (
                    target.casefold() == exe.casefold() or _local_exe(target)
                ):
                    return WindowsApp(target, owners)
    if not edition:
        for exe in candidates:
            if target := _registered_exe(exe):
                return WindowsApp(target, (*owners, target) if primary in _NAMES else (target,))
    return None


_VERIFIED: dict[tuple[str, str, str], WindowsAppWindow] = {}


def _resolved_window(app: WindowsApp) -> WindowsAppWindow | None:
    # Some apps are always started through a separate relay. Re-use a child
    # we verified for this exact launch mode, never another host's foreground.
    identity = app.identity
    with _PENDING_LOCK:
        previous = _VERIFIED.get(identity)
    if previous:
        if active := find_verified_window(previous):
            return active
        with _PENDING_LOCK:
            if _VERIFIED.get(identity) is previous:
                _VERIFIED.pop(identity, None)
    # A parameterized app may share an executable with another shortcut.
    # Never restore a different profile merely because its process is open.
    if app.install_dir:
        return find_window((), _directory=app.install_dir)
    if identity[1]:
        return None
    game = find_window(app.executables, app.appid) if app.executables or app.appid else None
    if game or not app.wegame:
        return game
    platform = find_window(("wegame.exe",))
    if platform and launched_by(platform.pid, app.target):
        return platform
    return None


def _running_only(owners: tuple[str, ...]) -> WindowsAppWindow | None:
    if not owners or not useful_alias(owners[0]):
        return None
    return find_window(owners)


def find_windows_app_window(name: str) -> WindowsAppWindow | None:
    """Inspect a window without opening it or changing focus."""
    _, primary, owners = _identity(name)
    if primary in _NAMES and (found := find_window(owners)):
        return found
    app = resolve_windows_app(name)
    return _resolved_window(app) if app else _running_only(owners)


def matches_display_name(name: str) -> bool:
    """An otherwise action-like word may be part of a real app label."""
    from .windows_app_catalog import compact
    if not usable_label(name):
        return False
    spelling = compact(name)
    return any(compact(label) == spelling for label in _index().labels)


def known_windows_app(name: str) -> bool:
    """A tie is also a local result. Never send ambiguity to the remote model."""
    try:
        key, _, owners = _identity(name)
        return key in WINDOWS_APP_ALIASES or bool(resolve_windows_app(name) or _running_only(owners))
    except AppSelectionError:
        return True
    except (ValueError, OSError):
        return False


_PENDING: set[str] = set()
_VERIFYING: set[tuple[str, str, str]] = set()
_PENDING_LOCK = threading.Lock()
_PERMISSION_TIMEOUT = 60.0


def _launch_once(app: WindowsApp) -> int:
    # ShellExecute may wait for UAC after our coroutine is cancelled. Keep the
    # reservation in the actual calling thread until Windows returns.
    key = (app.appid or app.target).casefold()
    with _PENDING_LOCK:
        if key in _PENDING:
            raise RuntimeError("app_launch_pending")
        _PENDING.add(key)
    try:
        return _launch(app)
    finally:
        with _PENDING_LOCK:
            _PENDING.discard(key)


def _launch(app: WindowsApp) -> int:
    if app.appid:
        activate_package(app.appid)
        return 0
    if app.target == "ms-settings:" or _SETTINGS_PAGE.fullmatch(app.target):
        os.startfile(app.target)  # type: ignore[attr-defined]
        return 0
    if app.install_dir:
        match = re.fullmatch(r"-applaunch ([1-9][0-9]{0,9})", app.arguments)
        current = steam_install(match[1]) if match else None
        if (not current or ntpath.normcase(current.client) != ntpath.normcase(app.target)
                or ntpath.normcase(current.directory) != ntpath.normcase(app.install_dir)):
            _invalidate_catalog()
            raise AppSelectionError("app_entry_changed")
    if app.link:
        try:
            actual = _link_entry(app.link, "")
        except AppSelectionError:
            actual = None
        if not actual or actual.identity != app.identity or actual.arguments != app.arguments:
            _invalidate_catalog()
            raise AppSelectionError("app_entry_changed")
    return launch_executable(app.target, cwd=app.cwd, arguments=app.arguments)


def _resolve_for_launch(name: str) -> WindowsApp | None:
    current = _snapshot
    app = resolve_windows_app(name)
    if not app and current is not None and _index(refresh_miss=True) is not current.index:
        return resolve_windows_app(name)
    return app


async def open_windows_app(raw_name: str, *, wait_ms: int = 200) -> WindowsAppWindow | None:
    """Activate or dispatch once. Confirm a new window, never just a shell return."""
    # A Settings page is a navigation request. Even an already focused
    # Settings window must receive the URI before we check the foreground.
    settings_page = _SETTINGS_PAGE.fullmatch(raw_name)
    _, primary, owners = _identity("ms-settings:" if settings_page else raw_name)
    window = None
    if not settings_page and primary in _NAMES and wait_ms > 0:
        window = await asyncio.to_thread(find_window, owners)
    app = WindowsApp("", owners)
    if settings_page:
        app = WindowsApp(raw_name.lower(), owners)
    elif window is None:
        resolved = await asyncio.to_thread(_resolve_for_launch, raw_name)
        if resolved:
            app = resolved
            if wait_ms > 0 and (app.wegame or app.appid or not set(app.executables).issubset(owners)):
                window = await asyncio.to_thread(_resolved_window, app)
        elif wait_ms > 0 and primary not in _NAMES:
            window = await asyncio.to_thread(_running_only, owners)
        if not resolved and not window:
            choices = await asyncio.to_thread(lambda: _index().suggestions(raw_name))
            raise AppNotFound(choices)
    if window is not None:
        return await _verify_foreground(app, window, 0, wait_ms)

    identity = app.identity
    with _PENDING_LOCK:
        if identity in _VERIFYING:
            raise RuntimeError("app_launch_pending")
        _VERIFYING.add(identity)
    try:
        try:
            pid = await asyncio.wait_for(asyncio.to_thread(_launch_once, app), timeout=_PERMISSION_TIMEOUT) or 0
        except TimeoutError as exc:
            raise RuntimeError("app_launch_pending") from exc
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1223:
                raise RuntimeError("app_launch_cancelled") from exc
            if getattr(exc, "winerror", None) in (5, 740):
                raise RuntimeError("app_launch_denied") from exc
            raise
        if wait_ms <= 0:
            return None
        result = await _verify_foreground(app, None, pid, wait_ms)
        if result.process_start and not result.via_launcher and not result.needs_user_confirmation:
            with _PENDING_LOCK:
                if len(_VERIFIED) >= 32 and identity not in _VERIFIED:
                    _VERIFIED.pop(next(iter(_VERIFIED)))
                _VERIFIED[identity] = result
        return result
    finally:
        with _PENDING_LOCK:
            _VERIFYING.discard(identity)


async def _verify_foreground(app: WindowsApp, window: WindowsAppWindow | None, pid: int, wait_ms: int) -> WindowsAppWindow:
    # A shell acknowledgement, a launcher window, and the final app are
    # three distinct states. A verified child wins over a transient stub.
    deadline = time.monotonic() + (8.0 if pid or app.wegame else min(5.0, max(2.5, wait_ms / 1000)))
    activated: set[tuple[int, bool]] = set()
    while True:
        if window and window.foreground and not window.minimized:
            if not window.via_launcher or window.needs_user_confirmation or time.monotonic() >= deadline:
                return window
        elif window and (window.hwnd, window.minimized) not in activated:
            await asyncio.to_thread(activate_window, window)
            activated.add((window.hwnd, window.minimized))
        if time.monotonic() >= deadline:
            if window is not None:
                raise RuntimeError("The app window exists, but Windows did not bring it to the foreground.")
            if app.wegame:
                raise RuntimeError("wegame_handoff_unconfirmed")
            if app.arguments:
                raise RuntimeError("app_handoff_unconfirmed")
            raise RuntimeError("The launch request was sent, but no visible application window was confirmed.")
        await asyncio.sleep(0.055)
        if pid and not app.install_dir:
            window = await asyncio.to_thread(find_launched_window, pid, app.target)
            if window:
                continue
        window = await asyncio.to_thread(_resolved_window, app)
        if window and window.pid == pid:
            # Let the bounded PID tracker establish stability before accepting it.
            window = None
