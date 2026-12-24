"""Mandarin ASR post-correction tuned for desktop-command vocabulary.

SenseVoice-Small (int8) is fast but occasionally mis-recognizes short command
phrases (e.g. 点击 -> 单机). This module applies conservative, high-precision
fixes: whitespace/punctuation cleanup, ASCII app-name casing, and a curated
list of known homophone confusions for command words.
"""
from __future__ import annotations

import re

# Remove spaces that speech tokens sometimes leave between Chinese characters.
_CJK = r"\u4e00-\u9fff"
_CJK_SPACE_RE = re.compile(rf"(?<=[{_CJK}])\s+(?=[{_CJK}])")

_ASCII_CANON: dict[str, str] = {
    "excel": "Excel",
    "word": "Word",
    "wps": "WPS",
    "ppt": "PPT",
    "pdf": "PDF",
    "qq": "QQ",
    "vscode": "VS Code",
    "vs code": "VS Code",
    "chrome": "Chrome",
    "safari": "Safari",
}

# (wrong, right, skip_following_prefixes): if the characters right after `wrong`
# start with any skip prefix, leave the text untouched (it is likely a real word).
_GUARDED: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("单机", "点击", ("游戏", "版", "设备", "模式", "运行")),
    ("点机", "点击", ()),
    ("点级", "点击", ()),
    ("电击", "点击", ()),
    ("双机", "双击", ("游戏",)),
    ("又击", "双击", ()),
    ("书入", "输入", ()),
    ("输人", "输入", ()),
    ("粘帖", "粘贴", ()),
    ("粘铁", "粘贴", ()),
    ("复治", "复制", ()),
    ("删出", "删除", ()),
    ("光闭", "关闭", ()),
    ("滚懂", "滚动", ()),
    ("工作标", "工作表", ("准", "题", "志", "语", "识", "签", "明", "记", "本", "记")),
    ("工作布", "工作簿", ()),
    ("工作薄", "工作簿", ()),
    ("单元各", "单元格", ()),
    ("流览器", "浏览器", ()),
    ("浏览起", "浏览器", ()),
    ("被忘录", "备忘录", ()),
    ("备望录", "备忘录", ()),
    ("计算起", "计算器", ()),
    ("记算器", "计算器", ()),
    ("非书", "飞书", ()),
    ("截突", "截图", ()),
    ("结图", "截图", ()),
    ("表各", "表格", ()),
    ("表阁", "表格", ()),
    ("新件", "新建", ()),
    ("报存", "保存", ()),
    ("保村", "保存", ()),
    ("宝存", "保存", ()),
    ("令存为", "另存为", ()),
    ("另存位", "另存为", ()),
    ("撤消", "撤销", ()),
    ("数标", "鼠标", ()),
    ("文件加", "文件夹", ()),
    ("卓面", "桌面", ()),
    ("任物栏", "任务栏", ()),
    ("任务兰", "任务栏", ()),
    ("菜但栏", "菜单栏", ()),
    ("菜单兰", "菜单栏", ()),
    ("窗扣", "窗口", ()),
    ("最小画", "最小化", ()),
    ("最大画", "最大化", ()),
)


def _fix_confusions(text: str) -> str:
    for wrong, right, skip in _GUARDED:
        start = 0
        while True:
            idx = text.find(wrong, start)
            if idx < 0:
                break
            after = text[idx + len(wrong) : idx + len(wrong) + 2]
            if skip and any(after.startswith(p) for p in skip):
                start = idx + len(wrong)
                continue
            text = text[:idx] + right + text[idx + len(wrong) :]
            start = idx + len(right)
    return text


def correct_asr_text(text: str) -> str:
    """Apply conservative command-domain corrections to raw ASR output."""
    if not text:
        return text
    t = _CJK_SPACE_RE.sub("", text.strip())
    for low, canon in _ASCII_CANON.items():
        t = re.sub(
            rf"(?<![A-Za-z]){re.escape(low)}(?![A-Za-z])",
            canon,
            t,
            flags=re.IGNORECASE,
        )
    t = _fix_confusions(t)
    # Drop dangling separators commonly hallucinated at utterance edges.
    t = t.strip(" \t\r\n,，。.;；、")
    return t
