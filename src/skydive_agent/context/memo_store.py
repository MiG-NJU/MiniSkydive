"""Real-time silent Memo & Operation Note-Taking Engine (`MemoStore`).

Supports MiniSkydive's `memo` work mode ("listen / observe silently -> structured To-Dos & timeline"):
  - Zero pop-up replies, zero TTS interruptions, zero mouse/keyboard actions.
  - Persists structured state in `<memo_dir>/.state/YYYY-MM-DD.json` AND renders a clean,
    human-readable Markdown note at `<memo_dir>/YYYY-MM-DD.md` on every update.
  - Uses the configured Vision LLM (with optional live screenshot grounding) to distill spoken
    intentions & screen operations into deduplicated To-Do items and concise timeline notes,
    while gracefully falling back to deterministic local extraction if the LLM is offline.
"""
from __future__ import annotations

import base64
import json
import re
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from ..config import _default_user_data_dir
from ..types import ScreenFrame

_TODO_HINT_RE = re.compile(
    r"(我要|我想|我得|我需要|待会|待会儿|等下|等一下|接下来|下一步|先去|再去|顺便|记得|别忘了|"
    r"打算|准备|计划|需要把|要把|还得|还要|今天要|明天要|帮我记|记一下|待办|todo|need to|going to|plan to|will )",
    re.IGNORECASE,
)
_DONE_HINT_RE = re.compile(r"(做完了|搞定了|弄好了|完成了|解决了|已修复|已经发了|done|finished)", re.IGNORECASE)
_JSON_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_NORM_PUNCT_RE = re.compile(r"[\s，。！？、,.!?：:；;“”\"'‘’（）()\[\]【】\-—_]+")


def _norm_key(text: str) -> str:
    return _NORM_PUNCT_RE.sub("", (text or "").strip().lower())


def _extract_json_dict(raw: str) -> dict[str, Any] | None:
    s = (raw or "").strip()
    if not s:
        return None
    s = _JSON_FENCE_RE.sub("", s).strip()
    try:
        obj = json.loads(s)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    start = s.find("{")
    end = s.rfind("}")
    if start >= 0 and end > start:
        try:
            obj = json.loads(s[start : end + 1])
            if isinstance(obj, dict):
                return obj
        except Exception:
            return None
    return None


def _heuristic_split_todos(transcript: str) -> list[str]:
    """Offline fallback: extract concise actionable clauses when LLM is unavailable."""
    cleaned = transcript.strip().strip("。，！？,.!? ")
    if len(cleaned) < 3:
        return []
    if not _TODO_HINT_RE.search(cleaned) and len(cleaned) < 8:
        return []
    # Strip common conversational lead-ins
    item = re.sub(
        r"^(帮我记一下|记一下|首先|第一|第二|那我|我待会儿要|我待会要|我等下要|我接下来要|我要做的事情是|我要|我想|记得|别忘了)[，,：:\s]*",
        "",
        cleaned,
    ).strip()
    if not item:
        item = cleaned
    parts = re.split(r"(?:，|\s*,\s*|\s*；\s*|\s*;\s*|\s+)(?:然后|接着|再去|顺便|另外|还有|以及)\s*", item)
    out: list[str] = []
    for p in parts:
        p_clean = p.strip().strip("。，！？,.!? ")
        if len(p_clean) >= 3:
            out.append(p_clean)
    return out[:4] if out else ([item] if _TODO_HINT_RE.search(cleaned) else [])


@dataclass
class MemoTodo:
    id: str
    text: str
    done: bool = False
    ts: float = field(default_factory=time.time)
    ts_str: str = ""
    context: str = ""

    def __post_init__(self) -> None:
        if not self.ts_str:
            self.ts_str = datetime.fromtimestamp(self.ts).strftime("%H:%M")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MemoEntry:
    id: str
    summary: str
    source: str = "voice"  # "voice" | "text" | "screen"
    raw_text: str = ""
    context: str = ""
    ts: float = field(default_factory=time.time)
    ts_str: str = ""

    def __post_init__(self) -> None:
        if not self.ts_str:
            self.ts_str = datetime.fromtimestamp(self.ts).strftime("%H:%M:%S")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_VOICE_MEMO_SYSTEM_PROMPT = (
    "你是 MiniSkydive 的静默实时纪要助手。用户正在一边工作或思考，一边口述接下来要做的事情或关键操作记录。\n"
    "你的唯一职责是：安静地将用户的口述（结合当前屏幕截图上下文，如果截图中展示了用户提及的页面/代码/文档/报错）整理成结构化的待办事项与精炼纪要。\n"
    "绝对不要回答用户、不要寒暄、不要生成任何操作指令。只输出一个合法的 JSON 对象，包含以下固定字段：\n"
    "{\n"
    '  "ignore": boolean,              // 仅当输入纯粹是无意义的语气词/杂音时为 true，否则为 false\n'
    '  "note_summary": string,         // 1句话精炼纪要（保留具体模块名、文件名、接口、人名、数字或报错信息）\n'
    '  "screen_context": string,       // 可选：简短标注当前相关的软件/窗口/文件名（如 "VS Code · runtime.py"，无关或看不出则填空字符串 ""）\n'
    '  "new_todos": [string],          // 如果用户表达了待办/计划要做的事/下一步动作，拆分为1~4条简明可执行的待办短句（不要与已有未完成待办重复；若只是纯观察陈述无待办则填 []）\n'
    '  "completed_todo_ids": [string]  // 如果用户明确说某条已有待办已经做完/搞定了，填入对应的待办 id，否则填 []\n'
    "}"
)

_SCREEN_MEMO_SYSTEM_PROMPT = (
    "你是 MiniSkydive 的静默屏幕操作纪要助手。请观察最新屏幕截图，并与最近已记录的纪要对比。\n"
    "只记录有实质意义的【新工作流/新操作节点】（例如：切换到了新的代码文件编辑、运行了测试/构建命令、查阅了具体技术文档/PR、处理了某个表单或报错）。\n"
    "如果屏幕与最近一条纪要属于同一件事的微小滚动/停顿，或者只是桌面空闲，必须将 `skip` 设为 true！\n"
    "只输出一个合法的 JSON 对象：\n"
    "{\n"
    '  "skip": boolean,\n'
    '  "operation_summary": string,    // 简明客观的一句话操作纪要（如 "在终端运行 pytest 并排查失败用例"）\n'
    '  "screen_context": string        // 简短软件与窗口标识（如 "Terminal · pytest"）\n'
    "}"
)


class MemoStore:
    """Thread-safe daily Markdown + JSON memo store with LLM & offline-fallback extraction."""

    def __init__(self, memo_dir: str | Path = "~/Documents/MiniSkydive-Notes") -> None:
        self._lock = threading.RLock()
        self._root = self._resolve_writable_dir(memo_dir)
        self._state_dir = self._root / ".state"
        self._state_dir.mkdir(parents=True, exist_ok=True)
        self._loaded_date: str = ""
        self._todos: list[MemoTodo] = []
        self._entries: list[MemoEntry] = []
        self._ensure_today_loaded()

    @staticmethod
    def _resolve_writable_dir(memo_dir: str | Path) -> Path:
        raw = str(memo_dir or "~/Documents/MiniSkydive-Notes").strip()
        cand = Path(raw).expanduser()
        try:
            cand.mkdir(parents=True, exist_ok=True)
            probe = cand / ".write_probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
            return cand.resolve()
        except OSError:
            fallback = _default_user_data_dir() / "Notes"
            fallback.mkdir(parents=True, exist_ok=True)
            return fallback.resolve()

    def set_memo_dir(self, memo_dir: str | Path) -> Path:
        with self._lock:
            new_root = self._resolve_writable_dir(memo_dir)
            if new_root != self._root:
                self._root = new_root
                self._state_dir = self._root / ".state"
                self._state_dir.mkdir(parents=True, exist_ok=True)
                self._loaded_date = ""
                self._ensure_today_loaded()
            return self._root

    @property
    def root_dir(self) -> Path:
        return self._root

    @staticmethod
    def _today_str(now: float | None = None) -> str:
        dt = datetime.fromtimestamp(now) if now is not None else datetime.now()
        return dt.strftime("%Y-%m-%d")

    def markdown_path(self, date_str: str | None = None) -> Path:
        d = date_str or self._today_str()
        return self._root / f"{d}.md"

    def _state_path(self, date_str: str) -> Path:
        return self._state_dir / f"{date_str}.json"

    def _ensure_today_loaded(self, now: float | None = None) -> str:
        today = self._today_str(now)
        if self._loaded_date == today:
            return today
        self._loaded_date = today
        self._todos = []
        self._entries = []
        sp = self._state_path(today)
        if sp.is_file():
            try:
                raw = json.loads(sp.read_text(encoding="utf-8"))
                for t in raw.get("todos") or []:
                    if isinstance(t, dict) and t.get("text"):
                        self._todos.append(
                            MemoTodo(
                                id=str(t.get("id") or f"t_{uuid.uuid4().hex[:8]}"),
                                text=str(t["text"]),
                                done=bool(t.get("done", False)),
                                ts=float(t.get("ts") or time.time()),
                                ts_str=str(t.get("ts_str") or ""),
                                context=str(t.get("context") or ""),
                            )
                        )
                for e in raw.get("entries") or []:
                    if isinstance(e, dict) and e.get("summary"):
                        self._entries.append(
                            MemoEntry(
                                id=str(e.get("id") or f"m_{uuid.uuid4().hex[:8]}"),
                                summary=str(e["summary"]),
                                source=str(e.get("source") or "voice"),
                                raw_text=str(e.get("raw_text") or ""),
                                context=str(e.get("context") or ""),
                                ts=float(e.get("ts") or time.time()),
                                ts_str=str(e.get("ts_str") or ""),
                            )
                        )
            except Exception:
                pass
        if not self.markdown_path(today).exists() and (self._todos or self._entries):
            self._persist_locked(today)
        return today

    def render_markdown(self, date_str: str | None = None) -> str:
        with self._lock:
            today = self._ensure_today_loaded()
            target_date = date_str or today
            lines = [f"# MiniSkydive 实时纪要 — {target_date}", ""]
            lines.append("## 待办事项 (To-Do)")
            if not self._todos:
                lines.append("- *(暂无待办，直接开口说出你要做的事即可自动整理)*")
            else:
                for t in self._todos:
                    chk = "x" if t.done else " "
                    ctx = f" *({t.context})*" if t.context else ""
                    lines.append(f"- [{chk}] [{t.ts_str}] {t.text}{ctx}")
            lines.append("")
            lines.append("## 实时操作与口述纪要 (Timeline)")
            if not self._entries:
                lines.append("- *(暂无纪要记录)*")
            else:
                src_labels = {"voice": "语音", "text": "输入", "screen": "屏幕操作"}
                for e in self._entries:
                    tag = src_labels.get(e.source, e.source)
                    ctx = f" *({e.context})*" if e.context else ""
                    lines.append(f"- **{e.ts_str}** `[{tag}]` {e.summary}{ctx}")
            lines.append("")
            return "\n".join(lines)

    def _persist_locked(self, date_str: str) -> None:
        state_payload = {
            "date": date_str,
            "updated_at": round(time.time(), 3),
            "todos": [t.to_dict() for t in self._todos],
            "entries": [e.to_dict() for e in self._entries],
        }
        self._state_path(date_str).write_text(
            json.dumps(state_payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self.markdown_path(date_str).write_text(
            self.render_markdown(date_str),
            encoding="utf-8",
        )

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            today = self._ensure_today_loaded()
            md_path = self.markdown_path(today)
            pending = sum(1 for t in self._todos if not t.done)
            return {
                "date": today,
                "memo_dir": str(self._root),
                "markdown_path": str(md_path),
                "total_todos": len(self._todos),
                "pending_todos": pending,
                "total_entries": len(self._entries),
                "todos": [t.to_dict() for t in self._todos],
                "entries": [e.to_dict() for e in reversed(self._entries[-60:])],
                "markdown": self.render_markdown(today),
            }

    def apply_structured_update(
        self,
        *,
        note_summary: str,
        source: str = "voice",
        raw_text: str = "",
        screen_context: str = "",
        new_todos: list[str] | None = None,
        completed_todo_ids: list[str] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = now if now is not None else time.time()
        with self._lock:
            today = self._ensure_today_loaded(ts)
            ctx = (screen_context or "").strip()[:80]

            if completed_todo_ids:
                done_set = {str(cid).strip() for cid in completed_todo_ids if str(cid).strip()}
                for t in self._todos:
                    if t.id in done_set:
                        t.done = True

            existing_todo_keys = {_norm_key(t.text) for t in self._todos if not t.done}
            for raw_todo in new_todos or []:
                todo_txt = str(raw_todo or "").strip().strip("-•*[] ")
                key = _norm_key(todo_txt)
                if len(key) < 2 or key in existing_todo_keys:
                    continue
                existing_todo_keys.add(key)
                self._todos.append(
                    MemoTodo(
                        id=f"t_{uuid.uuid4().hex[:8]}",
                        text=todo_txt[:220],
                        done=False,
                        ts=ts,
                        context=ctx,
                    )
                )

            summary_clean = (note_summary or "").strip()
            if summary_clean:
                # Deduplicate consecutive identical timeline notes
                last_key = _norm_key(self._entries[-1].summary) if self._entries else ""
                if _norm_key(summary_clean) != last_key:
                    self._entries.append(
                        MemoEntry(
                            id=f"m_{uuid.uuid4().hex[:8]}",
                            summary=summary_clean[:320],
                            source=source,
                            raw_text=(raw_text or "").strip()[:400],
                            context=ctx,
                            ts=ts,
                        )
                    )

            self._persist_locked(today)
            return self.snapshot()

    def toggle_todo(self, todo_id: str, done: bool | None = None) -> dict[str, Any]:
        with self._lock:
            today = self._ensure_today_loaded()
            for t in self._todos:
                if t.id == todo_id:
                    t.done = (not t.done) if done is None else bool(done)
                    break
            self._persist_locked(today)
            return self.snapshot()

    def delete_todo(self, todo_id: str) -> dict[str, Any]:
        with self._lock:
            today = self._ensure_today_loaded()
            self._todos = [t for t in self._todos if t.id != todo_id]
            self._persist_locked(today)
            return self.snapshot()

    def clear_today(self) -> dict[str, Any]:
        with self._lock:
            today = self._ensure_today_loaded()
            self._todos.clear()
            self._entries.clear()
            self._persist_locked(today)
            return self.snapshot()

    @staticmethod
    def _llm_looks_configured(llm: Any) -> bool:
        if llm is None:
            return False
        cfg = getattr(llm, "cfg", None)
        if cfg is None:
            return hasattr(llm, "complete_json") or hasattr(llm, "reflect_low_thinking")
        model = (getattr(cfg, "model", "") or "").strip()
        base = (getattr(cfg, "base_url", "") or "").strip()
        if not base:
            return False
        if model in ("", "your-vision-model") and base.startswith(("http://127.0.0.1:8000", "http://localhost:8000")):
            # Allow if local vLLM might be running, otherwise will fail fast and hit fallback
            return True
        return True

    async def ingest_utterance(
        self,
        text: str,
        *,
        source: str = "voice",
        llm: Any = None,
        frame: ScreenFrame | None = None,
    ) -> dict[str, Any]:
        """Distill a spoken/typed utterance (+ optional screen frame) into structured To-Dos & memo entry."""
        cleaned = (text or "").strip()
        if not cleaned:
            return self.snapshot()

        with self._lock:
            self._ensure_today_loaded()
            active_todos = [{"id": t.id, "text": t.text} for t in self._todos if not t.done][-15:]
            recent_notes = [f"[{e.ts_str}] {e.summary}" for e in self._entries[-6:]]

        parsed: dict[str, Any] | None = None
        if self._llm_looks_configured(llm) and hasattr(llm, "complete_json"):
            user_prompt = (
                f"当前已有未完成待办：{json.dumps(active_todos, ensure_ascii=False)}\n"
                f"最近纪要流水：{json.dumps(recent_notes, ensure_ascii=False)}\n"
                f"用户最新{'语音口述' if source == 'voice' else '输入'}：{cleaned}\n"
                "请提取 JSON 纪要更新。"
            )
            content: Any
            if frame is not None and frame.jpeg_bytes:
                b64 = base64.b64encode(frame.jpeg_bytes).decode("ascii")
                content = [
                    {"type": "image_url", "image_url": {"url": f"data:{frame.mime_type};base64,{b64}"}},
                    {"type": "text", "text": user_prompt},
                ]
            else:
                content = user_prompt
            messages = [
                {"role": "system", "content": _VOICE_MEMO_SYSTEM_PROMPT},
                {"role": "user", "content": content},
            ]
            try:
                parsed = await llm.complete_json(messages, max_tokens=450, timeout_s=10.0)
            except Exception as exc:
                print(f"[MEMO] LLM extraction unavailable ({exc}); using instant local fallback", flush=True)
                parsed = None

        if isinstance(parsed, dict):
            if parsed.get("ignore") is True:
                return self.snapshot()
            note_summary = str(parsed.get("note_summary") or cleaned).strip()
            screen_ctx = str(parsed.get("screen_context") or "").strip()
            raw_new_todos = parsed.get("new_todos")
            new_todos = [str(x) for x in raw_new_todos if str(x).strip()] if isinstance(raw_new_todos, list) else []
            raw_done = parsed.get("completed_todo_ids")
            done_ids = [str(x) for x in raw_done if str(x).strip()] if isinstance(raw_done, list) else []
            return self.apply_structured_update(
                note_summary=note_summary,
                source=source,
                raw_text=cleaned,
                screen_context=screen_ctx,
                new_todos=new_todos,
                completed_todo_ids=done_ids,
            )

        # Deterministic offline fallback (zero data loss even without an LLM endpoint)
        fallback_todos = _heuristic_split_todos(cleaned)
        done_ids_fb: list[str] = []
        if _DONE_HINT_RE.search(cleaned):
            with self._lock:
                for t in self._todos:
                    if not t.done and len(t.text) >= 3 and any(tok in cleaned for tok in (t.text[:4], t.text[-4:])):
                        done_ids_fb.append(t.id)
        return self.apply_structured_update(
            note_summary=cleaned,
            source=source,
            raw_text=cleaned,
            new_todos=fallback_todos,
            completed_todo_ids=done_ids_fb,
        )

    async def ingest_screen_operation(
        self,
        frame: ScreenFrame,
        *,
        llm: Any,
    ) -> tuple[bool, dict[str, Any]]:
        """Passively summarize a major screen workflow milestone in Memo Mode when Screen Watch is ON."""
        if not frame.jpeg_bytes or not self._llm_looks_configured(llm) or not hasattr(llm, "complete_json"):
            return False, self.snapshot()

        with self._lock:
            self._ensure_today_loaded()
            recent_notes = [f"[{e.ts_str}] ({e.context}) {e.summary}" for e in self._entries[-6:]]

        b64 = base64.b64encode(frame.jpeg_bytes).decode("ascii")
        messages = [
            {"role": "system", "content": _SCREEN_MEMO_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": f"data:{frame.mime_type};base64,{b64}"}},
                    {
                        "type": "text",
                        "text": f"最近已记录的纪要：{json.dumps(recent_notes, ensure_ascii=False)}\n请判断是否有新的关键屏幕操作需要记入纪要。",
                    },
                ],
            },
        ]
        try:
            parsed = await llm.complete_json(messages, max_tokens=260, timeout_s=10.0)
        except Exception:
            return False, self.snapshot()

        if not isinstance(parsed, dict) or parsed.get("skip") is True:
            return False, self.snapshot()
        summary = str(parsed.get("operation_summary") or "").strip()
        if not summary:
            return False, self.snapshot()
        ctx = str(parsed.get("screen_context") or "").strip()
        before_count = len(self._entries)
        snap = self.apply_structured_update(
            note_summary=summary,
            source="screen",
            screen_context=ctx,
        )
        return len(self._entries) > before_count, snap
