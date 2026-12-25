"""Windows voice controls and conservative, incremental local preparation."""
from __future__ import annotations

import re
import unicodedata

from .local_windows import LocalWindowsCommand, match_windows_command


def voice_control(text: str) -> str | None:
    compact = re.sub(r"[\s，。！？,.!?、]+", "", unicodedata.normalize("NFKC", text).casefold())
    if compact in {"停", "停止", "取消", "取消任务", "停止任务", "别做了", "算了", "不用了", "stop", "cancel", "cancelthetask"}:
        return "cancel"
    if compact in {"等等", "等一下", "等一等", "暂停", "暂停一下", "暂停任务", "先暂停", "先停一下", "先别动", "pause", "wait", "holdon"}:
        return "pause"
    if compact in {"继续", "继续吧", "继续执行", "继续做", "嗯继续", "好继续", "resume", "continue", "goahead"}:
        return "resume"
    return None


def preparation_commands(text: str) -> list[LocalWindowsCommand]:
    """Only allowlisted app/site openings may be issued before final ASR.

    A cumulative transcript may contain several complete clauses. Do not
    speculate on media keys, arbitrary URLs, destructive or corrected clauses.
    """
    if re.search(r"不要|别[打开启动]|不[要用是]|不对|改成|换成|取消|删除|关闭|\b(?:don't|not|instead|cancel)\b", text, re.I):
        return []
    out: list[LocalWindowsCommand] = []
    seen: set[str] = set()
    for part in re.split(r"[，,。；;]|然后|接着|并且|再(?=打开|启动|运行)|\band then\b|\bthen\b", text, flags=re.I):
        if not part.strip():
            continue
        cmd = match_windows_command(part.strip())
        # Stop at the first ambiguous or non-preparatory clause, rather than
        # interpreting a later phrase (possibly dictated content) as a command.
        if not cmd or cmd.verb not in ("open_app", "open_url"):
            break
        if cmd.raw not in seen:
            out.append(cmd)
            seen.add(cmd.raw)
    return out
