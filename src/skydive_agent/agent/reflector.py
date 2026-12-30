"""Post-action low-thinking JSON reflector sharing 100% of the append-only 32K KV-cache prefix."""
from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass
from typing import Any, Iterator

from ..actions.bash_tool import BashExecResult
from ..context.history_store import HistoryRecallResult
from ..context.memory import SharedKVCacheMemory32K
from ..llm.client import DualModeLLM, LLMCallResult
from ..types import ActionResult, ReflectionDecision, ScreenFrame, format_ts

_FENCE_RE = re.compile(r"```[A-Za-z0-9_-]*")
_NESTED_KEYS = ("decision", "reflection", "result", "output", "data", "response", "reflection_result")
_REFLECTION_ALIASES: dict[str, tuple[str, ...]] = {
    "task_completed": (
        "task_completed", "completed", "is_completed", "task_done", "goal_completed", "finished",
    ),
    "should_continue": (
        "should_continue", "need_continue", "needs_continue", "continue", "should_proceed", "keep_going",
    ),
    "next_action_plan": (
        "next_action_plan", "next_step", "next_plan", "next_step_plan", "plan", "next_action",
        "next_actions", "action_plan",
    ),
}
_ALL_REFLECTION_KEYS = frozenset(k for aliases in _REFLECTION_ALIASES.values() for k in aliases)
_TRUE_STRINGS = frozenset({"true", "yes", "y", "1", "done", "complete", "completed", "finished", "success", "ok"})
_FALSE_STRINGS = frozenset({"false", "no", "n", "0", "incomplete", "not done", "not_done", "pending", ""})


def _balanced_object_spans(text: str) -> Iterator[tuple[int, int]]:
    """Yield `(start, end)` spans of top-level balanced `{...}` blocks, ignoring braces in strings."""
    n = len(text)
    for start, ch in enumerate(text):
        if ch != "{":
            continue
        depth = 0
        in_str = False
        escaped = False
        for idx in range(start, n):
            c = text[idx]
            if in_str:
                if escaped:
                    escaped = False
                elif c == "\\":
                    escaped = True
                elif c == '"':
                    in_str = False
                continue
            if c == '"':
                in_str = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    yield start, idx + 1
                    break


def _iter_json_dicts(raw: str) -> Iterator[dict[str, Any]]:
    """Yield candidate JSON objects from model text: strict JSON, fenced JSON, prose-wrapped JSON, Python literals."""
    text = (raw or "").strip()
    if not text:
        return
    cleaned = _FENCE_RE.sub("", text).strip()
    for candidate in (text, cleaned):
        try:
            obj = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            yield obj
    for start, end in _balanced_object_spans(cleaned):
        candidate = cleaned[start:end]
        try:
            obj = json.loads(candidate)
        except json.JSONDecodeError:
            try:
                obj = ast.literal_eval(candidate)
            except (ValueError, SyntaxError, MemoryError, RecursionError):
                continue
        if isinstance(obj, dict):
            yield obj
    try:
        obj = ast.literal_eval(cleaned)
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        return
    if isinstance(obj, dict):
        yield obj


def _extract_json_dict(raw: str) -> dict[str, Any]:
    for obj in _iter_json_dicts(raw):
        return obj
    raise ValueError(f"reflection did not return JSON: {(raw or '')[:200]!r}")


def _coerce_bool(value: Any, default: bool | None) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        s = value.strip().lower()
        if s in _TRUE_STRINGS:
            return True
        if s in _FALSE_STRINGS:
            return False
    return default


def _coerce_plan(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                if item.strip():
                    parts.append(item.strip())
            elif isinstance(item, dict):
                parts.append(json.dumps(item, ensure_ascii=False))
            elif item is not None:
                parts.append(str(item))
        return "\n".join(parts)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _normalize_reflection_fields(obj: dict[str, Any]) -> dict[str, Any]:
    """Unwrap nested envelopes and map common key aliases to the canonical 3-key schema."""
    current = obj
    for _ in range(2):
        lowered = {str(k).strip().lower(): v for k, v in current.items()}
        if any(k in lowered for k in _ALL_REFLECTION_KEYS):
            break
        nested = next((lowered[k] for k in _NESTED_KEYS if isinstance(lowered.get(k), dict)), None)
        if nested is None:
            break
        current = nested
    lowered = {str(k).strip().lower(): v for k, v in current.items()}
    fields: dict[str, Any] = {}
    for field, aliases in _REFLECTION_ALIASES.items():
        for alias in aliases:
            if alias in lowered and lowered[alias] is not None:
                fields[field] = lowered[alias]
                break
    return fields


def parse_reflection_json(raw: str) -> ReflectionDecision:
    """Tolerantly parse the slow reflector's JSON (lists, aliases, fences, prose, single quotes)."""
    last_error: Exception | None = None
    for obj in _iter_json_dicts(raw):
        fields = _normalize_reflection_fields(obj)
        if not fields:
            continue
        try:
            plan = _coerce_plan(fields.get("next_action_plan", ""))
            task_completed = _coerce_bool(fields.get("task_completed"), None)
            should_continue = _coerce_bool(fields.get("should_continue"), None)
            if task_completed is None and should_continue is None:
                task_completed = not plan
                should_continue = bool(plan) and not task_completed
            elif task_completed is None:
                task_completed = (not should_continue) and not plan
            elif should_continue is None:
                should_continue = (not task_completed) and bool(plan)
            return ReflectionDecision(
                task_completed=bool(task_completed),
                should_continue=bool(should_continue),
                next_action_plan=plan,
            )
        except Exception as exc:  # keep scanning other candidate objects before giving up
            last_error = exc
    if last_error is not None:
        raise last_error
    raise ValueError(f"reflection did not return JSON with task_completed/should_continue/next_action_plan: {(raw or '')[:200]!r}")


@dataclass
class ProactiveStateCleanup:
    resolved_items: list[str]
    remaining_active_watches: list[str]
    should_keep_watching: bool
    elapsed_ms: float = 0.0


def parse_proactive_cleanup_json(raw: str) -> ProactiveStateCleanup:
    obj = _extract_json_dict(raw)
    as_list = lambda v: [str(x).strip() for x in v if str(x).strip()] if isinstance(v, list) else ([v.strip()] if isinstance(v, str) and v.strip() else [])
    resolved = as_list(obj.get("resolved_items") or obj.get("completed_items"))
    remaining = as_list(obj.get("remaining_active_watches") or obj.get("remaining_tasks") or obj.get("active_watches"))
    keep = bool(obj["should_keep_watching"]) if "should_keep_watching" in obj else (True if remaining else not bool(obj.get("task_completed", True)))
    return ProactiveStateCleanup(resolved_items=resolved, remaining_active_watches=remaining, should_keep_watching=keep)


@dataclass
class ReflectionReport:
    decision: ReflectionDecision
    raw_content: str
    reasoning_content: str
    elapsed_ms: float
    usage: dict[str, Any]
    messages_sent: int
    evicted_before_call: bool
    parse_failed: bool = False


class PostActionReflector:
    def __init__(self, llm: DualModeLLM):
        self.llm = llm

    async def evaluate(
        self,
        *,
        goal: str,
        step: int,
        action_results: list[ActionResult],
        memory: SharedKVCacheMemory32K,
        post_action_frame: ScreenFrame | None,
        history_path: str,
        coord_space: str = "pixel",
        loop_note: str = "",
        history_bounds: tuple[str, str] | None = None,
        session_index: str = "",
        frame_warning: str = "",
    ) -> ReflectionReport:
        executed = "\n".join(
            f"- [{format_ts(r.finished_at)}] {r.command.raw} -> {'ok' if r.ok else 'error: ' + (r.error or 'unknown')}"
            for r in action_results
        ) or "- (no commands executed)"

        normalized = coord_space == "normalized"
        plan_coords = "normalized coordinates (0..1000 on each axis)" if normalized else "exact pixel coordinates"
        frame_coords = ""
        if post_action_frame is not None:
            frame_coords = (
                plan_coords if normalized else
                f"pixel coordinates X in 0..{post_action_frame.width}, Y in 0..{post_action_frame.height}"
            )
        frame_note = (
            f"Post-action screenshot seq={post_action_frame.seq} ({post_action_frame.width}x{post_action_frame.height} px; "
            f"use {frame_coords}) "
            f"captured at {post_action_frame.ts_str} (saved in {history_path})."
            if post_action_frame is not None
            else f"No new screenshot attached (full history archived in {history_path})."
        )
        if frame_warning:
            frame_note = f"{frame_note}\n{frame_warning.strip()}"
        if session_index:
            bounds_note = (
                f"\n{session_index}\n"
                "(Tools available via next_action_plan: `recall_history HH:MM:SS HH:MM:SS` | `recall_history last 5m` | "
                "`recall_history turns A-B` | `recall_history seq A-B` | `run_bash <cmd>`.)"
            )
        elif history_bounds is not None:
            bounds_note = (
                f"\nArchived history time range: {history_bounds[0]} .. {history_bounds[1]} "
                "(Tools: `recall_history HH:MM:SS HH:MM:SS`, `recall_history last 5m`, `recall_history turns A-B`, `run_bash <cmd>`.)"
            )
        else:
            bounds_note = ""
        loop_block = f"\nWARNING: {loop_note}\n" if loop_note else "\n"
        reflect_prompt = (
            f"[MODE: LOW_THINK_REFLECT]\n"
            f"Timestamp: {format_ts()}\n"
            f"Goal: {goal}\n"
            f"Completed step: {step}\n"
            f"Actions executed:\n{executed}\n"
            f"{frame_note}"
            f"{bounds_note}"
            f"{loop_block}"
            "Critically verify from the screenshot whether the ENTIRE goal (including visual quality and completeness) is truly achieved. "
            "If you need earlier interactions/screenshots or local shell info, invoke `recall_history ...` or `run_bash ...` in next_action_plan. "
            f"Otherwise write a clear ordered milestone plan in next_action_plan (with {plan_coords} for the immediate next step). "
            "Return strict JSON with exact keys: task_completed, should_continue, next_action_plan."
        )
        return await self._run_reflect_turn(
            prompt=reflect_prompt,
            memory=memory,
            frame=post_action_frame,
            extra_frames=None,
            tag_prefix=f"reflect_step_{step}",
        )

    async def evaluate_with_recall(
        self,
        *,
        goal: str,
        step: int,
        memory: SharedKVCacheMemory32K,
        recalled: HistoryRecallResult,
        history_path: str,
        recall_index: int = 1,
    ) -> ReflectionReport:
        """Feed recalled past actions AND screenshots from a requested interval back to the slow model."""
        recall_prompt = (
            f"[MODE: LOW_THINK_REFLECT]\n"
            f"Timestamp: {format_ts()}\n"
            f"Goal: {goal}\n"
            f"[RECALLED HISTORY FROM {history_path}]\n"
            f"{recalled.format_text()}\n"
            "Use the recalled operations and attached historical screenshots above to decide the actual task status, "
            "run another `recall_history ...` / `run_bash ...` if needed, or emit a concrete next_action_plan. "
            "Keep reasoning concise and emit strict JSON immediately with exact keys: task_completed, should_continue, next_action_plan."
        )
        primary = recalled.frames[0] if recalled.frames else None
        extras = recalled.frames[1:] if len(recalled.frames) > 1 else None
        return await self._run_reflect_turn(
            prompt=recall_prompt,
            memory=memory,
            frame=primary,
            extra_frames=extras,
            tag_prefix=f"reflect_recall_{recall_index}_step_{step}",
        )

    async def evaluate_with_bash(
        self,
        *,
        goal: str,
        step: int,
        memory: SharedKVCacheMemory32K,
        bash_result: BashExecResult,
        tool_index: int = 1,
    ) -> ReflectionReport:
        """Feed slow-model bash stdout/stderr/exit_code back into the shared append-only memory."""
        bash_prompt = (
            f"[MODE: LOW_THINK_REFLECT]\n"
            f"Timestamp: {format_ts()}\n"
            f"Goal: {goal}\n"
            f"[BASH TOOL RESULT]\n"
            f"{bash_result.format_text()}\n"
            "Use the command result above to decide whether the goal is now complete, invoke another `run_bash ...` / `recall_history ...`, "
            "or provide the next concrete action plan (including `say \"...\"` if the user needs the result shown on screen). "
            "Return strict JSON with exact keys: task_completed, should_continue, next_action_plan."
        )
        return await self._run_reflect_turn(
            prompt=bash_prompt,
            memory=memory,
            frame=None,
            extra_frames=None,
            tag_prefix=f"reflect_bash_{tool_index}_step_{step}",
        )

    async def cleanup_proactive_state(
        self,
        *,
        spoken_summary: str,
        current_watches: list[str],
        memory: SharedKVCacheMemory32K,
        step: int = 1,
    ) -> ProactiveStateCleanup:
        """Low-think System 2 cleanup after a proactive alert: drop only resolved items, keep outer watches."""
        watch_block = "\n".join(f"- {w}" for w in current_watches) or "(infer active monitoring/nested tasks from conversation)"
        prompt = (
            f"[MODE: LOW_THINK_STATE_CLEANUP]\nTimestamp: {format_ts()}\n"
            f"Proactive alert just delivered:\n{spoken_summary}\nPreviously tracked watches:\n{watch_block}\n"
            "1. Put ONLY the specific alert/request JUST fulfilled into `resolved_items`.\n"
            "2. Keep EVERY OTHER unfinished outer/nested user request or narration rule verbatim in `remaining_active_watches`.\n"
            "3. Set `should_keep_watching` to true iff at least one unfinished watch remains.\n"
            "Return strict JSON ONLY with keys: resolved_items, remaining_active_watches, should_keep_watching."
        )
        memory.append_user(prompt, frame=None, tag=f"state_cleanup_step_{step}_prompt")
        try:
            res: LLMCallResult = await self.llm.reflect_low_thinking(memory.messages())
        except BaseException:
            fallback = {"resolved_items": [], "remaining_active_watches": list(current_watches), "should_keep_watching": bool(current_watches)}
            memory.append_assistant(json.dumps(fallback, ensure_ascii=False), tag=f"state_cleanup_step_{step}_interrupted")
            raise
        memory.record_usage(res.usage)
        try:
            cleanup = parse_proactive_cleanup_json(res.content)
        except Exception:
            cleanup = ProactiveStateCleanup([], list(current_watches), bool(current_watches))
        cleanup.elapsed_ms = res.elapsed_ms
        reply = res.content.strip() or json.dumps(
            {"resolved_items": cleanup.resolved_items, "remaining_active_watches": cleanup.remaining_active_watches, "should_keep_watching": cleanup.should_keep_watching},
            ensure_ascii=False,
        )
        memory.append_assistant(reply, tag=f"state_cleanup_step_{step}_reply")
        return cleanup

    async def _run_reflect_turn(
        self,
        *,
        prompt: str,
        memory: SharedKVCacheMemory32K,
        frame: ScreenFrame | None,
        extra_frames: list[ScreenFrame] | None,
        tag_prefix: str,
    ) -> ReflectionReport:
        # Append directly onto the shared multi-turn memory -> 100% prefix hit with the preceding call!
        evicted = memory.append_user(
            prompt,
            frame=frame,
            extra_frames=extra_frames,
            tag=f"{tag_prefix}_prompt",
        )
        messages = memory.messages()
        try:
            res: LLMCallResult = await self.llm.reflect_low_thinking(messages)
        except BaseException:
            # Preserve strict alternation, JSON protocol consistency, and 100% KV-cache prefix alignment on cancel
            interrupted_json = json.dumps(
                {
                    "task_completed": False,
                    "should_continue": False,
                    "next_action_plan": "interrupted by user",
                }
            )
            memory.append_assistant(interrupted_json, tag=f"{tag_prefix}_interrupted")
            raise
        memory.record_usage(res.usage)

        parse_failed = False
        try:
            decision = parse_reflection_json(res.content)
        except Exception:
            # Never turn a formatting slip into a silent task abort: keep the task runnable with a
            # generic re-grounding plan, and store a valid JSON reply so the next turn stays in protocol.
            parse_failed = True
            if not res.content.strip() and res.reasoning_content:
                decision = ReflectionDecision(
                    task_completed=False,
                    should_continue=True,
                    next_action_plan="Inspect the latest live screenshot directly and execute the immediate next action now.",
                )
            else:
                decision = ReflectionDecision(
                    task_completed=False,
                    should_continue=True,
                    next_action_plan=(
                        "Your previous reflection output was not valid JSON. Inspect the latest screenshot: "
                        'if the goal is complete emit `done "brief summary"`, otherwise execute the immediate next action.'
                    ),
                )

        # Append the reflection JSON reply verbatim so the next fast-action call reuses 100% of this KV cache!
        reply_to_store = res.content.strip() if (res.content.strip() and not parse_failed) else decision.model_dump_json()
        memory.append_assistant(reply_to_store, tag=f"{tag_prefix}_reply")

        return ReflectionReport(
            decision=decision,
            raw_content=reply_to_store,
            reasoning_content=res.reasoning_content,
            elapsed_ms=res.elapsed_ms,
            usage=res.usage,
            messages_sent=len(messages),
            evicted_before_call=evicted,
            parse_failed=parse_failed,
        )
