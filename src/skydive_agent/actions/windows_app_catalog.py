"""Local app names and launch identities. No model call, shell, or persistent inventory."""
from __future__ import annotations

import difflib
import ntpath
import os
import re
import sys
import unicodedata
from dataclasses import dataclass


def title_text(value: str) -> str:
    # Product subtitles often use a full-width colon or a colon + space.
    # Keep drive prefixes and URI schemes ineligible for execution.
    return re.sub(r"：|(?<=\w\w):(?=\s)", " ", value)


def key(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", title_text(value)).casefold().split()).removesuffix(".exe")


def compact(value: str) -> str:
    """Ignore separator spelling, but preserve meaningful symbols such as ++, #, and versions."""
    return re.sub(r"[\s_\-‐‑–—·]+", "", key(value))


# Only remove a complete, trailing qualifier. Never launch on a substring.
_QUALIFIER = re.compile(
    r"(?:\s*[\[(](?:x64|x86|arm64|amd64|(?:32|64)[ -]?bit|(?:32|64)位|windows|电脑版|中文版|"
    r"v?\d+(?:\.\d+){1,3})[\])]"
    r"|[\s_-]+(?:x64|x86|arm64|amd64|(?:32|64)[ -]?bit|v?\d{1,4}(?:\.\d+){0,3}|"
    r"desktop(?: app)?|for windows|launcher|file manager|client|edition)"
    r"|(?:桌面版|电脑版|客户端|启动器|中文版|正式版|国际版|专业版|社区版|windows版|pc版))$", re.I
)
_AUXILIARY = re.compile(
    r"卸载|安装向导|安装程序|移除程序|修复工具|重置工具|清理工具|更新程序|帮助文档|"
    r"(?:^|[\s_.()\-])(?:uninstall(?:er)?|unins\d*|uninst|setup|install(?:er)?|"
    r"repair|update[r]?|release notes|help|manuals?|documentation|readme|support center)(?:$|[\s_.()\-])", re.I
)
_NON_APP = re.compile(
    r"(?i)^(?:microsoft(?:[®©™Â ]+)?\s*)?(?:windows(?:[®©™Â ]+)?\s*(?:operating system|操作系统)?|"
    r"desktop|launcher|bootstrapper|helper|game|start|client|application|program|app|main|setup|"
    r"update|shell|host|service|tools?|uninstall|启动器|程序|客户端|软件|游戏|应用程序|工具|快捷方式)$"
)
# A shared ProductName often covers telemetry, preferences and language
# panels too. Keep those exact entries available, but prefer the suite's
# primary applications when we can only show a few alternatives.
_SUPPORT_ROLE = re.compile(
    r"遥测|首选项|语言设置|日志|诊断|配置工具|插件管理|设置助手|"
    r"(?:^|[\s_.()\-])(?:telemetry|logs?|preferences|configuration|settings|diagnostics?|"
    r"language tools?|helpers?|plugins?|support|options|maintenance)(?:$|[\s_.()\-])", re.I
)
_BAD_LABEL = re.compile(r'[\x00-\x1f\x7f"<>|:*/\\?&;$%\x60\u202a-\u202e\u2066-\u2069]')


def usable_label(value: str) -> bool:
    return bool(value.strip()) and len(value) <= 128 and not _BAD_LABEL.search(title_text(value)) and not _AUXILIARY.search(value)


def useful_alias(value: str) -> bool:
    label = key(value)
    return (usable_label(label) and not _NON_APP.fullmatch(label)
            and len(compact(label)) >= 2 and any(c.isalpha() for c in label))


def shorter_names(label: str):
    name = key(label)
    for _ in range(3):
        shortened = _QUALIFIER.sub("", name).strip()
        if shortened == name or not useful_alias(shortened):
            break
        # "Foo 2" should not become just a number or a single-letter guess.
        yield shortened
        name = shortened


def shortcut_arguments(target: str, raw: str) -> str | None:
    """Preserve only constrained launch modes, never command/script/data inputs.

    This accepts arguments read from a registered local .lnk only. A rejected
    argument list must not fall back to launching the bare executable.
    """
    args = raw.strip()
    if not args:
        return ""
    if len(raw) > 384 or any(ch in raw for ch in "\0\n\r;&|<>%$" + chr(96)):
        return None
    exe = ntpath.basename(target).casefold()
    if exe == "perfmon.exe":
        return args if re.fullmatch(r"/(?:res|rel|sys)", args, re.I) else None
    if exe in {"powershell.exe", "pwsh.exe"}:
        return args if re.fullmatch(r'-(?:workingdirectory\s+"?~"?|nologo|noprofile)', args, re.I) else None
    if exe in {"cmd.exe", "rundll32.exe", "explorer.exe", "wsl.exe", "bash.exe", "sh.exe", "java.exe",
               "javaw.exe", "node.exe", "python.exe", "pythonw.exe", "conhost.exe", "wt.exe"}:
        return None
    # Chromium-based browsers annotate links with their origin. This is
    # presentation metadata, not a profile. Only accept literal known origins.
    if re.fullmatch(r'(?:--profile-directory=(?:Default|"Default"|"Profile \d{1,3}") )?'
                    r'--source-shortcut-location=(?:start-menu|desktop|taskbar)', args):
        return args
    if exe in {"chrome_proxy.exe", "msedge_proxy.exe"}:
        if re.fullmatch(r'(?:--profile-directory=(?:Default|"Profile \d{1,3}") )?--app-id=[a-p]{32}', args):
            return args
        return None
    if exe == "steam.exe" and re.fullmatch(r"-applaunch\s+\d{1,10}", args, re.I):
        return args
    selector = (r"(?:--?)(?:game-?id|app-?id|channel|edition|launch-product|launch-patchline)"
                r"(?:=| )[a-z0-9][\w.-]{0,47}")
    if re.fullmatch(rf"{selector}(?: {selector}){{0,3}}", args, re.I | re.ASCII):
        return args
    return None


def registry_names():
    """App Paths are launch sources. Uninstall metadata only corroborates a known executable."""
    if sys.platform != "win32":
        return {}, {}, set()
    import winreg
    from .windows_app_metadata import local_path

    apps: dict[str, set[str]] = {}
    titles: dict[str, set[str]] = {}
    game_ids: set[str] = set()
    base = r"Software\Microsoft\Windows\CurrentVersion"
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            for kind in ("App Paths", "Uninstall"):
                try:
                    parent = winreg.OpenKey(root, base + "\\" + kind, 0, winreg.KEY_READ | view)
                except OSError:
                    continue
                with parent:
                    for n in range(4096):
                        try:
                            sub = winreg.EnumKey(parent, n)
                        except OSError:
                            break
                        if root == winreg.HKEY_LOCAL_MACHINE and kind == "Uninstall":
                            game = re.fullmatch(r"Steam App ([1-9][0-9]{0,9})", sub)
                            if game:
                                game_ids.add(game[1])
                                continue
                        try:
                            with winreg.OpenKey(parent, sub, 0, winreg.KEY_READ | view) as item:
                                if kind == "App Paths":
                                    value = winreg.QueryValueEx(item, "")[0]
                                    path = local_path(value)
                                    if (path.casefold().endswith(".exe") and sub.casefold() == ntpath.basename(path).casefold()
                                            and os.path.isfile(path) and useful_alias(sub)):
                                        apps.setdefault(path, set()).add(sub[:-4])
                                else:
                                    icon = winreg.QueryValueEx(item, "DisplayIcon")[0]
                                    title = winreg.QueryValueEx(item, "DisplayName")[0]
                                    if not isinstance(icon, str) or not isinstance(title, str) or not useful_alias(title):
                                        continue
                                    path = local_path(re.sub(r",\s*-?\d+\s*$", "", icon.strip()))
                                    if path.casefold().endswith(".exe"):
                                        titles.setdefault(ntpath.normcase(path), set()).add(title.strip())
                        except (OSError, ValueError, TypeError):
                            continue
    return apps, titles, game_ids


@dataclass(frozen=True, repr=False)
class Entry:
    label: str
    target: str = ""
    link: str = ""
    cwd: str = ""
    arguments: str = ""
    appid: str = ""
    install_dir: str = ""

    @property
    def mode(self) -> str:
        return re.sub(r"(?:^| )--source-shortcut-location=(?:start-menu|desktop|taskbar)$", "", self.arguments)

    @property
    def identity(self) -> tuple[str, str, str]:
        # One host can represent multiple apps. An empty Start-in directory
        # means the executable's directory, not the agent's current directory.
        return (ntpath.normcase(self.appid or self.target), self.mode,
                ntpath.normcase(self.cwd or ntpath.dirname(self.target)))


class AppSelectionError(ValueError):
    def __init__(self, reason: str, choices: tuple[str, ...] = ()):
        super().__init__(reason)
        self.choices = choices


class AppNotFound(RuntimeError):
    def __init__(self, choices: tuple[str, ...]):
        super().__init__("No matching installed Windows app was found.")
        self.choices = choices


class AppIndex:
    """Exact labels outrank aliases. A tie between different launches always stops."""
    def __init__(self) -> None:
        self.labels: dict[str, list[Entry]] = {}
        self.matches: dict[str, dict[tuple[str, str, str], tuple[int, Entry]]] = {}
        self.blocked: set[str] = set()
        self.display: dict[str, str] = {}

    def add(self, entry: Entry, names, aliases=()) -> None:
        def record(label, rank):
            k = compact(label)
            if not k:
                return
            row = self.matches.setdefault(k, {})
            if entry.identity not in row or rank < row[entry.identity][0]:
                row[entry.identity] = (rank, entry)
        for name in names:
            if usable_label(name):
                self.labels.setdefault(key(name), []).append(entry)
                self.display.setdefault(key(name), name)
                record(name, 0)
                for alias in shorter_names(name):
                    record(alias, 1)
        for name in aliases:
            if useful_alias(name):
                record(name, 2)
                for alias in shorter_names(name):
                    record(alias, 3)

    def qualify_duplicates(self) -> None:
        """Give same-name installs distinct, locally selectable names without exposing paths."""
        for label, entries in list(self.labels.items()):
            distinct = {item.identity: item for item in entries}
            if len(distinct) < 2:
                continue
            hints: dict[str, list[Entry]] = {}
            for item in distinct.values():
                if item.appid:
                    package = item.appid.partition("_")[0]
                    hint = f"商店版 {package}" if sum(bool(e.appid) for e in distinct.values()) > 1 else "商店版"
                else:
                    drive = ntpath.splitdrive(item.target)[0].removesuffix(":").upper()
                    hint = f"{drive} 盘"
                    if sum(other.identity[0] == item.identity[0] for other in distinct.values()) > 1:
                        standard = ntpath.normcase(ntpath.dirname(item.target)) == item.identity[2]
                        hint += " 程序目录" if standard else " 自定义目录"
                        version = re.search(r"\b\d{1,4}(?:\.\d{1,5}){1,3}\b", ntpath.basename(item.cwd))
                        if version and not standard:
                            hint += " " + version[0]
                hints.setdefault(hint, []).append(item)
            for hint, group in hints.items():
                name = f"{self.display[label]}（{hint}）"
                if len(group) == 1 and key(name) not in self.labels and key(name) not in self.blocked:
                    self.add(group[0], [name])

    def _choices(self, entries, *, by_similarity: bool = False) -> tuple[str, ...]:
        options = {}
        for item in entries:
            if item.identity in options:
                continue
            for name in (item.label, *self._labels_for(item)):
                if (len(name) <= 60 and usable_label(name)
                        and {e.identity for e in self.labels.get(key(name), [])} == {item.identity}):
                    options[item.identity] = name
                    break
        names = list(options.values())
        if not by_similarity:
            names.sort(key=lambda name: (bool(_SUPPORT_ROLE.search(name)), key(name)))
        return tuple(names[:3])

    def _labels_for(self, item: Entry):
        for name, group in self.labels.items():
            if group and group[0].identity == item.identity:
                yield self.display[name]

    def choose(self, name: str, aliases=()) -> Entry | None:
        exact = self.labels.get(key(name))
        if exact:
            options = {item.identity: item for item in exact}
        elif key(name) in self.blocked:
            raise AppSelectionError("unsupported_app_entry")
        else:
            ranked = self.matches.get(compact(name), {})
            if ranked:
                best = min(score for score, _ in ranked.values())
                options = {k: e for k, (score, e) in ranked.items() if score == best}
            else:
                options = {e.identity: e for v in aliases for e in self.labels.get(key(v), [])}
                if not options:
                    for v in aliases:
                        row = self.matches.get(compact(v), {})
                        if row:
                            rank = min(n for n, _ in row.values())
                            options.update({i: e for i, (n, e) in row.items() if n == rank})
        if len(options) > 1:
            raise AppSelectionError("Several installed applications share this name", self._choices(options.values()))
        return next(iter(options.values()), None)

    def suggestions(self, name: str) -> tuple[str, ...]:
        part = compact(name)
        if len(part) < 2:
            return ()
        candidates = []
        # Suggestions are never passed to the executor as an automatic match.
        for k, row in self.matches.items():
            # This also covers shorter product names and executable aliases.
            # The answer always shows unambiguous, user-facing labels.
            best = min(rank for rank, _ in row.values())
            labels = [e for score, e in row.values() if score == best]
            if not k or abs(len(k) - len(part)) > 24:
                continue
            score = difflib.SequenceMatcher(None, part, k).ratio()
            transposed = (len(k) == len(part) and len(k) >= 4 and any(
                k == part[:i] + part[i:i+2][::-1] + part[i+2:] for i in range(len(part)-1)
            ))
            if k.startswith(part) or score >= .78 or transposed:
                candidates.append((max(score, .92 if transposed else 0), k, labels))
        candidates.sort(key=lambda x: (-x[0], x[1]))
        return self._choices((e for _, _, group in candidates[:6] for e in group), by_similarity=True)
