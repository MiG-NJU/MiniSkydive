"""Per-request Windows interaction limits. No platform API is loaded at import time."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..types import ActionCommand, ActionResult, ScreenFrame

# A streamed GUI command changes the scene. More input requires another observation.
GUI_VERBS = frozenset({
    "move", "click", "double_click", "right_click", "drag", "stroke", "circle", "ellipse",
    "mouse_down", "mouse_up", "scroll", "type", "press", "hotkey", "open_app", "open_url", "wait",
})
_POINTER = {"move", "click", "double_click", "right_click", "scroll", "mouse_down", "mouse_up"}
WECHAT_LOGIN_NOTICE = "已打开微信，请在微信窗口点击「进入微信」或扫码确认登录。"
_LAUNCHER = re.compile(r"(?i)^(?:cmd|command prompt|powershell(?:_ise)?|pwsh|wt|(?:windows )?terminal|终端|命令提示符|命令行)(?:\.exe)?$")
_VISIBLE = re.compile(
    r"(?i)(?:屏幕|截图|画面|图(?:片)?中|图片里|当前页|页面上|眼前|这里|这个视频|该视频|on (?:the )?screen|visible)"
    r"|(?:打开|播放|点开|点击).{0,100}视频"
)
_EXPLICIT_TERMINAL = re.compile(
    r"(?i)(?:使用|通过|请用|用|运行|执行|在)\s*(?:系统)?(?:终端|命令行|命令提示符|powershell|cmd\b|bash\b|shell\b)"
    r"|\b(?:run|execute|use)\s+(?:a |the )?(?:powershell|terminal|bash|cmd|shell)\b"
)
_HISTORY = re.compile(r"(?i)回忆|之前|刚才|上一[次轮]|历史记录|以前|昨天|前天|earlier|previous|recall|history")


def app_pause_notice(result: ActionResult) -> str:
    """Describe the confirmed stage without mistaking the launcher for its game."""
    if result.command.verb != "open_app":
        return ""
    name = str(result.command.args.get("text", ""))
    if not result.ok or result.simulated:
        if result.app_choices:
            intro = "匹配到多个入口" if (result.error or "").startswith("Several") else "没有完全匹配"
            options = "、".join(f"{n}. {label}" for n, label in enumerate(result.app_choices, 1))
            return f"「{name}」{intro}。{options}。请回复序号或完整应用名。"
        if result.error == "app_entry_changed":
            return f"「{name}」的快捷方式已更改，已停止。请核对后再试。"
        if result.error == "unsupported_app_entry":
            return f"「{name}」需要无法安全确认的启动参数，未尝试其他入口。"
        if result.error == "app_launch_cancelled":
            return f"Windows 已取消启动「{name}」，没有重试。"
        if result.error == "app_launch_denied":
            return f"Windows 未允许启动「{name}」，请检查系统权限。"
        if result.error == "app_handoff_unconfirmed":
            return f"已请求启动「{name}」，暂未确认目标窗口。请查看程序是否在等待确认。"
        if result.error == "wegame_handoff_unconfirmed":
            return f"已请求启动「{name}」，暂未确认游戏窗口。请查看 WeGame 的登录或更新提示。"
        if result.error == "app_launch_pending":
            return f"Windows 仍在处理「{name}」的启动请求。请查看权限提示，无需重复启动。"
        if (result.error or "").startswith("No matching installed Windows app"):
            return f"没有找到「{name}」的启动入口，请核对开始菜单里的名称。"
        if (result.error or "").startswith("Several installed applications"):
            return f"找到多个「{name}」的启动入口，请指定完整名称。"
        return f"没有确认 {name} 已在前台打开，已停止重试。"
    if result.app_stage in ("wegame_login", "wegame_launcher"):
        platform_only = name.casefold().removesuffix(".exe").strip() == "wegame"
        if result.app_stage == "wegame_login":
            target = "WeGame" if platform_only else f"「{name}」的 WeGame 启动器"
            return f"已打开{target}，请在 WeGame 中确认登录。"
        if not platform_only:
            return f"已打开「{name}」的 WeGame 启动器，暂未确认游戏客户端已启动。"
    if result.needs_user_confirmation:
        from ..actions.windows_apps import WINDOWS_APP_ALIASES
        if WINDOWS_APP_ALIASES.get(name.casefold().removesuffix(".exe").strip()) == "Weixin.exe":
            return WECHAT_LOGIN_NOTICE
        return f"已打开「{name}」，请在应用中完成确认。"
    if result.app_stage == "launcher_only":
        return f"「{name}」的启动器或确认窗口已出现，暂未确认目标应用已就绪。"
    return ""


def visible_title(goal: str) -> str:
    """Only an explicit, single target. This hint never authorizes a click."""
    if not _VISIBLE.search(goal) or not re.search(r"打开|播放|点开|点击|选择|\b(?:open|play|click|select)\b", goal, re.I):
        return ""
    if re.search(r"不要|别点|别开|不许|先别|然后|接着|并且|\b(?:don't|do not|then)\b", goal, re.I):
        return ""
    quoted = re.findall(r'[“「《"‘]([^”」》"’\n]*)[”」》"’]', goal)
    if quoted:
        return quoted[0].strip() if len(quoted) == 1 and 2 <= len(quoted[0].strip()) <= 96 else ""
    match = re.search(
        r"(?:点击|打开|播放|点开|选择)\s*(?:(?:当前)?(?:屏幕|截图|图片|图|画面|页面)(?:中|上|里)?的?)?"
        r"(?:那个|这个|那条|这条)?(?:标题为|名称为|名为|叫做|叫)?\s*"
        r"([^，,。；\\/\n]{2,80}?)(?:(?:这个|这条|的)?(?:视频|按钮|链接))?[。！! ]*$",
        goal,
    )
    if not match or match[1].strip() in {"视频", "按钮", "链接"}:
        return ""
    return match[1].strip()


@dataclass
class WindowsInteraction:
    goal: str
    allow_bash: bool = False
    allow_recall: bool = False
    visual_only: bool = False
    title: str = ""
    no_change: int = 0
    missed_frames: int = 0
    planning_rounds: int = 0
    tool_calls: list[str] = field(default_factory=list)
    actions: list[ActionCommand] = field(default_factory=list)
    selected_title: bool = False
    video_click_confirmed: bool = False
    paused: str = ""
    last_reply: str = ""

    @classmethod
    def for_goal(cls, goal: str, *, shell_enabled: bool) -> WindowsInteraction:
        visible = bool(
            _VISIBLE.search(goal) and re.search(r"打开|播放|点击|点开|选择|选中|定位|找出|\b(?:open|play|click|select)\b", goal, re.I)
        ) and not re.search(r"搜索|输入|键入|search for|type in", goal, re.I)
        return cls(
            goal, allow_bash=shell_enabled and bool(_EXPLICIT_TERMINAL.search(goal)) and not visible,
            allow_recall=bool(_HISTORY.search(goal)), visual_only=visible, title=visible_title(goal) if visible else "",
        )

    def prefer_app_lookup(self) -> bool:
        """A literal product label can itself contain '截图', '屏幕' or '视频'."""
        if not self.title:
            return True
        return bool(re.search(r"打开|启动|\bopen\b", self.goal, re.I)) and not re.search(
            r"(?:屏幕|截图|画面|图片|图|页面)(?:中|上|里|内|的)|"
            r"(?:那个|这个|这条|那条|标题为|叫做|名为|(?<!我)的|[”」》]).*视频|"
            r"播放|点开|点击|链接|网页|按[钮键]|当前页|on (?:the )?screen|visible", self.goal, re.I,
        )

    def single_video_request(self) -> bool:
        """Restrict direct OCR selection to a single, unqualified video title."""
        if not self.visual_only or not 3 <= len(self.title) <= 80:
            return False
        if re.search(r"支付|购买|删除|登录|发送|同意|授权|下载|安装|退出|然后|(?:开|启)动|[\\/:;；]", self.title):
            return False
        return bool(re.fullmatch(
            r"(?:呃[,， ]*)?(?:请)?(?:帮我|给我)?(?:打开|播放|点开|点击)(?:一下)?\s*"
            r"(?:(?:当前)?(?:屏幕|截图|图片|图|画面|页面)(?:中|上|里)?的?)?"
            r"(?:那个|这个|那条|这条)?(?:标题为|名称为|名为|叫做|叫)?\s*"
            r'[“「《"‘]?' + re.escape(self.title) + r'[”」》"’]?\s*(?:这个|这条|的)?视频[。！! ]*',
            self.goal,
        ))

    def before_input(self, command: ActionCommand, frame: ScreenFrame | None, *, pixels: bool) -> str:
        verb, args = command.verb, command.args
        if frame is None:
            return "没有拿到当前窗口的画面，已暂停操作。"
        if verb in {"press", "hotkey"}:
            keys = {str(k).lower() for k in args.get("keys", [])}
            if not self.allow_bash and keys & {"win", "windows", "meta", "super"} and "r" in keys:
                return "当前任务不需要打开运行窗口，已停止。"
        if verb == "open_app" and not self.allow_bash and _LAUNCHER.fullmatch(str(args.get("text", "")).strip()):
            return "当前任务没有要求使用终端，已停止。"
        if verb == "open_url" and not re.match(r"^https?://[^\s]+$", str(args.get("text", "")), re.I):
            return "没有可验证的网页地址，已停止。"
        if self.visual_only and verb in {"type", "press", "hotkey", "open_url", "open_app"}:
            return "没能在当前画面确认目标，已停止。请让目标完整显示后再试。"
        points: list[tuple[int, int]] = []
        if verb in _POINTER:
            points = [(args["x"], args["y"])]
        elif verb == "drag":
            points = [(args["x1"], args["y1"]), (args["x2"], args["y2"])]
        elif verb in {"circle", "ellipse"}:
            points = [(args["cx"], args["cy"])]
        elif verb == "stroke":
            points = args["points"]
        xmax, ymax = (frame.width - 1, frame.height - 1) if pixels else (1000, 1000)
        if any(not (0 <= x <= xmax and 0 <= y <= ymax) for x, y in points):
            return "模型给出的坐标在截图范围外，已停止。"
        if self.video_click_confirmed and verb in {"click", "right_click", "double_click"}:
            return "已点击匹配的标题，暂未确认播放，已停止再次点击。"
        if self.actions and self.no_change and verb not in {"scroll", "wait", "mouse_up"}:
            prev = self.actions[-1]
            repeated = prev.verb == verb and prev.args == args
            if verb in _POINTER and prev.verb == verb:
                repeated = abs(args["x"] - prev.args["x"]) <= 8 and abs(args["y"] - prev.args["y"]) <= 8
            if repeated:
                return "上一步没有看到变化，已停止重复操作。"
        return ""

    def observe(self, result: ActionResult, *, changed: bool) -> str:
        if notice := app_pause_notice(result):
            return notice
        if not result.ok:
            # An input with an uncertain acknowledgement could already have landed.
            if (result.error or "").startswith("stale_frame:") and "acknowledgement" not in (result.error or ""):
                self.missed_frames += 1
                if self.missed_frames == 1:
                    return ""
                return "前台窗口已变化，无法确认操作位置，已暂停。"
            return "没有确认操作成功，已停止，避免重复输入。"
        if self.single_video_request() and result.command.verb in {"click", "double_click"}:
            if not result.pointer_verified or not changed:
                return "未确认视频页面已打开，已停止重复点击。"
            self.video_click_confirmed = True
        self.actions.append(result.command)
        self.no_change = 0 if changed else self.no_change + 1
        if self.no_change >= 3:
            return "连续三步没有看到变化，已暂停。"
        if len(self.actions) >= 3 and all(a.verb == "wait" for a in self.actions[-3:]):
            return "等待后仍未确认目标，已暂停。"
        for length in (2, 3):
            if len(self.actions) >= 3 * length:
                tail = self.actions[-3 * length:]
                if all(a.verb == b.verb and a.args == b.args for a, b in zip(tail, tail[length:])):
                    return "发现操作在反复循环，已停止。"
        return ""


def describe_result(result: ActionResult) -> str:
    if not result.ok:
        return f"{result.command.raw} failed ({(result.error or 'unconfirmed')[:160]}). Recheck latest screen."
    if result.pointer_verified:
        status = "pointer position verified, check the UI outcome"
    elif result.command.verb == "open_app":
        status = "window activated, check the current application state"
    else:
        status = "dispatched, check the UI outcome"
    return f"{result.command.raw} ({status})"
