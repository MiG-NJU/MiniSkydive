"""Unified OpenAI-compatible Vision LLM client supporting fast chat & low-thinking modes.

Supports two execution modes against the SAME deployed model & shared KV-cache prefix:
1. `stream_fast_action(messages)`:
   - Disables CoT/thinking (`enable_thinking=False`) for sub-second token streaming.
   - Streams content deltas immediately so actions execute line-by-line without waiting for full generation.
2. `reflect_low_thinking(messages)`:
   - Enables thinking at `low` effort (`enable_thinking=True`, `reasoning_effort="low"`).
   - Requests JSON output (`response_format={"type": "json_object"}`) to decide whether to continue and plan the next step.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Protocol

import httpx

from ..config import LLMConfig, sanitize_api_token, sanitize_ascii_field


def _ensure_loopback_no_proxy() -> None:
    """Prevent macOS system proxies (e.g. ClashX/Surge) from intercepting local 127.0.0.1/localhost LLM tunnels."""
    for key in ("NO_PROXY", "no_proxy"):
        cur = os.environ.get(key, "")
        items = [x.strip() for x in cur.split(",") if x.strip()]
        changed = False
        for host in ("127.0.0.1", "localhost", "::1"):
            if host not in items:
                items.append(host)
                changed = True
        if changed:
            os.environ[key] = ",".join(items)


_RESPONSES_DIALECTS = ("openai_responses", "openai-responses", "responses")

_RESPONSES_COMPUTER_NOTE = (
    "\n\n[Responses API computer tool]\n"
    "This session also exposes OpenAI's Responses `computer` tool. You may call it for pure GUI actions "
    "(click / double_click / drag / move / scroll / keypress / type / wait); its action coordinates use the "
    "SAME screenshot pixel coordinates (X, Y) as the command lines above and are executed exactly like the "
    "equivalent commands. Keep emitting plain-text command lines for `say`, `done`, `escalate`, `noop`, "
    "overlay ink (`pen` / `marker` / `circle` / `ellipse` / `label` / `caption` / `clear`), `open_app`, "
    "`open_url`, `stroke` and `wait`.\n"
)


def _is_responses_dialect(dialect: str | None) -> bool:
    return (dialect or "").strip().lower() in _RESPONSES_DIALECTS


def _responses_input_from_messages(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """Convert OpenAI chat-completions messages -> Responses API `(instructions, input items)`."""
    instructions_parts: list[str] = []
    items: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").lower()
        content = msg.get("content")
        if role in ("system", "developer"):
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                text = "\n".join(str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") == "text")
            else:
                text = str(content or "")
            if text.strip():
                instructions_parts.append(text)
            continue
        if role == "assistant":
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                text = "\n".join(str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") == "text")
            else:
                text = str(content or "")
            items.append({"role": "assistant", "content": text})
            continue
        if isinstance(content, str):
            items.append({"role": "user", "content": [{"type": "input_text", "text": content}]})
            continue
        parts: list[dict[str, Any]] = []
        for p in content or []:
            if not isinstance(p, dict):
                continue
            ptype = p.get("type")
            if ptype in ("text", "input_text"):
                text = p.get("text")
                if isinstance(text, str) and text:
                    parts.append({"type": "input_text", "text": text})
            elif ptype in ("image_url", "input_image"):
                iu = p.get("image_url")
                url = iu.get("url") if isinstance(iu, dict) else iu
                if isinstance(url, str) and url:
                    parts.append({"type": "input_image", "image_url": url})
        if parts:
            items.append({"role": "user", "content": parts})
    return "\n\n".join(instructions_parts), items


def _computer_actions_to_command_lines(actions: Any) -> list[str]:
    """Translate OpenAI Responses `computer_call.actions[]` into MiniSkydive text command lines."""
    lines: list[str] = []
    if not isinstance(actions, list):
        return lines

    def _xy(obj: dict[str, Any]) -> tuple[int, int] | None:
        try:
            return int(round(float(obj.get("x")))), int(round(float(obj.get("y"))))
        except (TypeError, ValueError):
            return None

    for act in actions:
        if not isinstance(act, dict):
            continue
        atype = str(act.get("type") or "").lower()
        if atype == "click":
            xy = _xy(act)
            if xy is None:
                continue
            btn = str(act.get("button") or "left").lower()
            lines.append(f"click {xy[0]} {xy[1]} {btn}" if btn in ("right", "middle") else f"click {xy[0]} {xy[1]}")
        elif atype == "double_click":
            xy = _xy(act)
            if xy is not None:
                lines.append(f"double_click {xy[0]} {xy[1]}")
        elif atype == "move":
            xy = _xy(act)
            if xy is not None:
                lines.append(f"move {xy[0]} {xy[1]}")
        elif atype == "drag":
            pts: list[tuple[int, int]] = []
            for p in act.get("path") or []:
                if isinstance(p, dict) and (xy := _xy(p)) is not None:
                    pts.append(xy)
                elif isinstance(p, (list, tuple)) and len(p) >= 2:
                    try:
                        pts.append((int(round(float(p[0]))), int(round(float(p[1])))))
                    except (TypeError, ValueError):
                        pass
            if len(pts) >= 2:
                lines.append(f"drag {pts[0][0]} {pts[0][1]} {pts[-1][0]} {pts[-1][1]}")
        elif atype == "scroll":
            xy = _xy(act)
            if xy is None:
                continue
            try:
                sx = int(round(float(act.get("scroll_x") or 0)))
                sy = int(round(float(act.get("scroll_y") or 0)))
            except (TypeError, ValueError):
                continue
            lines.append(f"scroll {xy[0]} {xy[1]} {sx} {sy}")
        elif atype == "type":
            text = act.get("text")
            if isinstance(text, str) and text:
                lines.append("type " + json.dumps(text, ensure_ascii=False))
        elif atype == "keypress":
            keys = [str(k).strip().lower() for k in (act.get("keys") or []) if str(k).strip()]
            if len(keys) == 1:
                lines.append(f"press {keys[0]}")
            elif len(keys) > 1:
                lines.append("hotkey " + "+".join(keys))
        elif atype == "wait":
            lines.append("wait 500")
        elif atype == "screenshot":
            lines.append("noop")
    return lines


def _normalize_responses_usage(usage: Any) -> dict[str, Any]:
    """Map Responses API usage -> chat-completions-style keys used by memory.record_usage()."""
    if not isinstance(usage, dict):
        return {}
    out: dict[str, Any] = {}
    if isinstance(usage.get("input_tokens"), int):
        out["prompt_tokens"] = usage["input_tokens"]
    if isinstance(usage.get("output_tokens"), int):
        out["completion_tokens"] = usage["output_tokens"]
    if isinstance(usage.get("total_tokens"), int):
        out["total_tokens"] = usage["total_tokens"]
    itd = usage.get("input_tokens_details")
    if isinstance(itd, dict) and isinstance(itd.get("cached_tokens"), int):
        out["prompt_tokens_details"] = {"cached_tokens": itd["cached_tokens"]}
    otd = usage.get("output_tokens_details")
    if isinstance(otd, dict):
        out["completion_tokens_details"] = {"reasoning_tokens": otd.get("reasoning_tokens", 0)}
    return out


def _extract_responses_output(output: Any) -> tuple[str, str]:
    """Extract `(answer_text, reasoning_text)` from a Responses API `output` array."""
    texts: list[str] = []
    reasoning_parts: list[str] = []
    if not isinstance(output, list):
        return "", ""
    for item in output:
        if not isinstance(item, dict):
            continue
        itype = item.get("type")
        if itype == "message":
            for c in item.get("content") or []:
                if isinstance(c, dict) and c.get("type") in ("output_text", "text") and isinstance(c.get("text"), str):
                    texts.append(c["text"])
        elif itype == "reasoning":
            for s in item.get("summary") or []:
                if isinstance(s, dict) and isinstance(s.get("text"), str):
                    reasoning_parts.append(s["text"])
                elif isinstance(s, str):
                    reasoning_parts.append(s)
    return "".join(texts), "\n".join(reasoning_parts)


@dataclass
class LLMCallResult:
    content: str
    reasoning_content: str = ""
    elapsed_ms: float = 0.0
    ttft_ms: float | None = None
    usage: dict[str, Any] = field(default_factory=dict)


class DualModeLLM(Protocol):
    last_usage: dict[str, Any]
    last_ttft_ms: float | None

    def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]: ...
    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult: ...
    async def aclose(self) -> None: ...


class UnifiedDualModeLLM:
    def __init__(
        self,
        cfg: LLMConfig,
        *,
        http_client: httpx.AsyncClient | None = None,
        session_id: str | None = None,
    ):
        self.cfg = cfg
        self.session_id: str = session_id or f"s_{uuid.uuid4().hex[:16]}"
        _ensure_loopback_no_proxy()
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(cfg.timeout_s, connect=10.0),
        )
        self.last_usage: dict[str, Any] = {}
        self.last_ttft_ms: float | None = None
        self._dedup_checked: bool = False
        self._dedup_enabled: bool = False
        self._uploaded_img_keys: set[str] = set()
        self._fallback_active: bool = False

    def for_session(self, session_id: str) -> "UnifiedDualModeLLM":
        """Create a lightweight session-isolated client sharing the underlying HTTP pool."""
        child = UnifiedDualModeLLM(self.cfg, http_client=self._client, session_id=session_id)
        child._dedup_checked = self._dedup_checked
        child._dedup_enabled = self._dedup_enabled
        child._fallback_active = self._fallback_active
        return child

    def _can_fallback(self) -> bool:
        fb_url = (self.cfg.fallback_base_url or "").strip().rstrip("/")
        return bool(fb_url) and not self._fallback_active and fb_url != self.cfg.base_url.rstrip("/")

    def _activate_fallback(self, reason: str) -> bool:
        if not self._can_fallback():
            return False
        fb_url = self.cfg.fallback_base_url.strip().rstrip("/")
        if not fb_url.endswith("/v1"):
            fb_url = f"{fb_url}/v1"
        self.cfg.base_url = fb_url
        if self.cfg.fallback_model:
            self.cfg.model = self.cfg.fallback_model.strip()
        if self.cfg.fallback_api_key_value:
            self.cfg.api_key_value = self.cfg.fallback_api_key_value.strip()
            self.cfg.api_key_cleared = False
        self._fallback_active = True
        self._dedup_checked = True
        self._dedup_enabled = False
        self._uploaded_img_keys.clear()
        print(
            f"[LLM FALLBACK] Primary unreachable ({reason}) -> switched to {self.cfg.base_url} ({self.cfg.model})",
            flush=True,
        )
        return True

    def _base_root(self) -> str:
        b = self.cfg.base_url.rstrip("/")
        return b[:-3] if b.endswith("/v1") else b

    async def _ensure_dedup_probe(self) -> bool:
        if self._is_responses():
            self._dedup_checked = True
            self._dedup_enabled = False
            return False
        if self._dedup_checked:
            return self._dedup_enabled
        self._dedup_checked = True
        try:
            resp = await self._client.get(f"{self._base_root()}/_dedup_health", timeout=1.5)
            if resp.status_code == 200 and resp.json().get("image_dedup") is True:
                self._dedup_enabled = True
                print(f"[LLM] Image-dedup proxy detected at {self._base_root()} (1x upload per frame)", flush=True)
        except Exception:
            self._dedup_enabled = False
        return self._dedup_enabled

    def _compress_images(self, messages: list[dict[str, Any]], *, force_upload_keys: set[str] | None = None) -> tuple[list[dict[str, Any]], list[str]]:
        """Replace previously uploaded base64 screenshots with `cache://<sha256>` references."""
        if not self._dedup_enabled:
            return messages, []
        force = force_upload_keys or set()
        newly_sent: list[str] = []
        out_msgs: list[dict[str, Any]] = []
        for msg in messages:
            content = msg.get("content")
            if not isinstance(content, list):
                out_msgs.append(msg)
                continue
            new_parts: list[Any] = []
            changed = False
            for part in content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    iu = part.get("image_url")
                    url = iu.get("url") if isinstance(iu, dict) else None
                    if isinstance(url, str) and url.startswith("data:image/"):
                        key = hashlib.sha256(url.encode("ascii")).hexdigest()[:24]
                        changed = True
                        if key in self._uploaded_img_keys and key not in force:
                            new_parts.append({"type": "image_url", "image_url": {"url": f"cache://{key}"}})
                        else:
                            new_parts.append({"type": "image_url", "image_url": {"url": url, "cache_key": key}})
                            newly_sent.append(key)
                        continue
                new_parts.append(part)
            out_msgs.append({**msg, "content": new_parts} if changed else msg)
        return out_msgs, newly_sent

    def _is_opencode_endpoint(self) -> bool:
        u = (self.cfg.base_url or "").strip().lower()
        key = sanitize_api_token(self.cfg.api_key())
        return ("opencode.ai" in u) or key.startswith("oc_sk_")

    def _headers(self) -> dict[str, str]:
        safe_sid = sanitize_ascii_field(self.session_id) or "default"
        headers = {
            "Content-Type": "application/json",
            "X-SkyDive-Session-Id": safe_sid,
        }
        if key := sanitize_api_token(self.cfg.api_key()):
            headers["Authorization"] = f"Bearer {key}"
        if self._is_opencode_endpoint():
            headers["x-opencode-session"] = safe_sid if safe_sid.startswith("ses_") else f"ses_{safe_sid}"
        return headers

    def _endpoint(self) -> str:
        base = sanitize_ascii_field(self.cfg.base_url).rstrip("/")
        if _is_responses_dialect(self.cfg.dialect):
            return base if base.endswith("/responses") else f"{base}/responses"
        return f"{base}/chat/completions"

    def _is_responses(self) -> bool:
        return _is_responses_dialect(self.cfg.dialect)

    def _supports_template_kwargs(self) -> bool:
        d = (self.cfg.dialect or "").strip().lower()
        u = (self.cfg.base_url or "").strip().lower()
        if _is_responses_dialect(d):
            return False
        if d in ("openai", "gemini", "openai_realtime", "gemini_live"):
            return False
        if "api.openai.com" in u or "generativelanguage.googleapis.com" in u or self._is_opencode_endpoint():
            return False
        return True

    def _build_responses_payload(self, messages: list[dict[str, Any]], *, fast: bool) -> dict[str, Any]:
        """Build an OpenAI Responses API (`/v1/responses`) request body.

        Fast mode exposes the native `computer` tool so computer-use models (e.g. gpt-6.1-sol/terra)
        can return structured `computer_call.actions[]`; those actions are translated back into the
        existing line-command stream. Reflection mode asks for a JSON object with low reasoning effort.
        """
        instructions, input_items = _responses_input_from_messages(messages)
        if fast and instructions and _RESPONSES_COMPUTER_NOTE.strip() not in instructions:
            instructions = instructions + _RESPONSES_COMPUTER_NOTE
        payload: dict[str, Any] = {
            "model": self.cfg.model,
            "input": input_items,
        }
        if instructions:
            payload["instructions"] = instructions
        if fast:
            payload.update(
                {
                    "stream": True,
                    "max_output_tokens": self.cfg.action_max_tokens,
                    "tools": [{"type": "computer"}],
                }
            )
        else:
            payload.update(
                {
                    "stream": False,
                    "max_output_tokens": self.cfg.reflect_max_tokens,
                    "text": {"format": {"type": "json_object"}},
                    "reasoning": {"effort": self.cfg.reflect_reasoning_effort or "low"},
                }
            )
        return payload

    def build_fast_action_payload(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        if self._is_responses():
            return self._build_responses_payload(messages, fast=True)
        payload: dict[str, Any] = {
            "model": self.cfg.model,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
            "max_tokens": self.cfg.action_max_tokens,
            "temperature": 0.1,
        }
        if self._supports_template_kwargs():
            template_kwargs: dict[str, Any] = {"enable_thinking": False}
            if self.cfg.dialect.lower() == "deepseek":
                template_kwargs["thinking_mode"] = "chat"
            payload["chat_template_kwargs"] = template_kwargs
        return payload

    def build_low_reflect_payload(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        if self._is_responses():
            return self._build_responses_payload(messages, fast=False)
        payload: dict[str, Any] = {
            "model": self.cfg.model,
            "messages": messages,
            "stream": False,
            "temperature": 0.2,
            "max_tokens": self.cfg.reflect_max_tokens,
            "response_format": {"type": "json_object"},
        }
        if self._supports_template_kwargs():
            template_kwargs: dict[str, Any] = {
                "enable_thinking": True,
                "reasoning_effort": self.cfg.reflect_reasoning_effort,
            }
            if self.cfg.dialect.lower() == "deepseek":
                template_kwargs["thinking_mode"] = "thinking"
            else:
                payload["reasoning_effort"] = self.cfg.reflect_reasoning_effort
            payload["chat_template_kwargs"] = template_kwargs
        return payload

    async def _stream_responses_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        """Stream one OpenAI Responses API call; yields text deltas AND converted computer_call action lines."""
        self._dedup_checked = True
        self._dedup_enabled = False
        self.last_usage = {}
        self.last_ttft_ms = None
        t0 = time.perf_counter()
        for attempt in range(3):
            yielded_any = False
            payload = self.build_fast_action_payload(messages)
            try:
                async with self._client.stream("POST", self._endpoint(), headers=self._headers(), json=payload) as resp:
                    if resp.status_code in (502, 503, 504) and self._activate_fallback(f"HTTP {resp.status_code}"):
                        continue
                    if resp.status_code >= 400:
                        body = (await resp.aread()).decode("utf-8", errors="replace")[:300]
                        raise RuntimeError(f"Fast action LLM HTTP {resp.status_code}: {body}")
                    async for line in resp.aiter_lines():
                        if not line or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            ev = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(ev, dict):
                            continue
                        etype = ev.get("type")
                        if etype in ("error", "response.failed"):
                            raise RuntimeError("Fast action LLM stream error")
                        if etype == "response.output_text.delta":
                            delta = ev.get("delta")
                            if isinstance(delta, str) and delta:
                                if self.last_ttft_ms is None:
                                    self.last_ttft_ms = (time.perf_counter() - t0) * 1000.0
                                yielded_any = True
                                yield delta
                        elif etype == "response.output_item.done":
                            item = ev.get("item")
                            if isinstance(item, dict) and item.get("type") == "computer_call":
                                for cmd_line in _computer_actions_to_command_lines(item.get("actions")):
                                    if self.last_ttft_ms is None:
                                        self.last_ttft_ms = (time.perf_counter() - t0) * 1000.0
                                    yielded_any = True
                                    yield cmd_line + "\n"
                        elif etype == "response.completed":
                            resp_obj = ev.get("response")
                            if isinstance(resp_obj, dict):
                                self.last_usage = _normalize_responses_usage(resp_obj.get("usage"))
                    break
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError, httpx.ReadTimeout) as exc:
                if not yielded_any and self._activate_fallback(type(exc).__name__):
                    continue
                raise

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        if self._is_responses():
            async for chunk in self._stream_responses_fast_action(messages):
                yield chunk
            return
        await self._ensure_dedup_probe()
        self.last_usage = {}
        self.last_ttft_ms = None
        t0 = time.perf_counter()

        force_keys: set[str] | None = None
        for attempt in range(3):
            wire_msgs, newly_sent = self._compress_images(messages, force_upload_keys=force_keys)
            payload = self.build_fast_action_payload(wire_msgs)
            yielded_any = False
            try:
                async with self._client.stream("POST", self._endpoint(), headers=self._headers(), json=payload) as resp:
                    if resp.status_code == 409 and attempt == 0:
                        raw_err = await resp.aread()
                        try:
                            missing = set(json.loads(raw_err).get("missing_keys") or [])
                        except Exception:
                            missing = set(self._uploaded_img_keys)
                        self._uploaded_img_keys.difference_update(missing)
                        force_keys = missing or set(self._uploaded_img_keys)
                        continue
                    if resp.status_code in (502, 503, 504) and self._activate_fallback(f"HTTP {resp.status_code}"):
                        force_keys = None
                        continue
                    if resp.status_code >= 400:
                        body = (await resp.aread()).decode("utf-8", errors="replace")[:300]
                        raise RuntimeError(f"Fast action LLM HTTP {resp.status_code}: {body}")
                    self._uploaded_img_keys.update(newly_sent)
                    async for line in resp.aiter_lines():
                        if not line or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            ev = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        if ev.get("error") is not None:
                            # Normal stream completion would flush a potentially truncated action.
                            raise RuntimeError("Fast action LLM stream error")
                        if isinstance(ev.get("usage"), dict):
                            self.last_usage = ev["usage"]
                        choices = ev.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}
                        content = delta.get("content")
                        if content:
                            if self.last_ttft_ms is None:
                                self.last_ttft_ms = (time.perf_counter() - t0) * 1000.0
                            yielded_any = True
                            yield content
                    break
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError, httpx.ReadTimeout) as exc:
                if not yielded_any and self._activate_fallback(type(exc).__name__):
                    force_keys = None
                    continue
                raise

    async def _reflect_responses_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        """Non-streaming Responses API reflective call returning the JSON completion as LLMCallResult."""
        self._dedup_checked = True
        self._dedup_enabled = False
        t0 = time.perf_counter()
        resp: httpx.Response | None = None
        for attempt in range(3):
            payload = self.build_low_reflect_payload(messages)
            try:
                resp = await self._client.post(self._endpoint(), headers=self._headers(), json=payload)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError, httpx.ReadTimeout) as exc:
                if self._activate_fallback(type(exc).__name__):
                    continue
                raise
            if resp.status_code in (502, 503, 504) and self._activate_fallback(f"HTTP {resp.status_code}"):
                continue
            break
        assert resp is not None
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if resp.status_code >= 400:
            raise RuntimeError(f"Reflection LLM HTTP {resp.status_code}: {resp.text[:300]}")
        data = resp.json()
        usage = _normalize_responses_usage(data.get("usage"))
        self.last_usage = usage
        content, reasoning = _extract_responses_output(data.get("output"))
        content = content.strip()
        reasoning = reasoning.strip()
        if not content:
            # Reasoning may have consumed the whole budget; ask again for plain strict JSON.
            rescue_msgs = list(messages) + [
                {
                    "role": "user",
                    "content": (
                        f"[Completed reasoning excerpt]\n{reasoning[-2000:]}\n\n"
                        "Output ONLY the final valid JSON object with exact keys: "
                        "task_completed, should_continue, next_action_plan."
                    ),
                }
            ]
            rescue_payload = self.build_low_reflect_payload(rescue_msgs)
            r2 = await self._client.post(self._endpoint(), headers=self._headers(), json=rescue_payload)
            if r2.status_code < 400:
                d2 = r2.json()
                c2, r2_txt = _extract_responses_output(d2.get("output"))
                content = c2.strip()
                if not reasoning:
                    reasoning = r2_txt.strip()
                self.last_usage = _normalize_responses_usage(d2.get("usage")) or usage
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return LLMCallResult(
            content=content,
            reasoning_content=reasoning,
            elapsed_ms=elapsed_ms,
            usage=self.last_usage,
        )

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        if self._is_responses():
            return await self._reflect_responses_low_thinking(messages)
        await self._ensure_dedup_probe()
        t0 = time.perf_counter()
        force_keys: set[str] | None = None
        resp: httpx.Response | None = None
        for attempt in range(3):
            wire_msgs, newly_sent = self._compress_images(messages, force_upload_keys=force_keys)
            payload = self.build_low_reflect_payload(wire_msgs)
            try:
                resp = await self._client.post(self._endpoint(), headers=self._headers(), json=payload)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError, httpx.ReadTimeout) as exc:
                if self._activate_fallback(type(exc).__name__):
                    force_keys = None
                    continue
                raise
            if resp.status_code == 409 and attempt == 0:
                try:
                    missing = set(resp.json().get("missing_keys") or [])
                except Exception:
                    missing = set(self._uploaded_img_keys)
                self._uploaded_img_keys.difference_update(missing)
                force_keys = missing or set(self._uploaded_img_keys)
                continue
            if resp.status_code in (502, 503, 504) and self._activate_fallback(f"HTTP {resp.status_code}"):
                force_keys = None
                continue
            if resp.status_code < 400:
                self._uploaded_img_keys.update(newly_sent)
            break
        assert resp is not None
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if resp.status_code >= 400:
            raise RuntimeError(f"Reflection LLM HTTP {resp.status_code}: {resp.text[:300]}")
        data = resp.json()
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        self.last_usage = usage
        choices = data.get("choices") or []
        msg = choices[0].get("message") if choices else {}
        content = (msg.get("content") or "").strip() if isinstance(msg, dict) else ""
        reasoning = (msg.get("reasoning_content") or msg.get("reasoning") or "").strip() if isinstance(msg, dict) else ""
        if not content:
            # Reasoning hit reflect_max_tokens inside <think>; rescue strict JSON immediately with thinking disabled.
            rescue_msgs = list(wire_msgs) + [
                {
                    "role": "user",
                    "content": (
                        f"[Completed reasoning excerpt]\n{reasoning[-2000:]}\n\n"
                        "Output ONLY the final valid JSON object with exact keys: "
                        "task_completed, should_continue, next_action_plan."
                    ),
                }
            ]
            rescue_payload = self.build_fast_action_payload(rescue_msgs)
            rescue_payload["stream"] = False
            rescue_payload.pop("stream_options", None)
            rescue_payload["max_tokens"] = 512
            rescue_payload["response_format"] = {"type": "json_object"}
            r2 = await self._client.post(self._endpoint(), headers=self._headers(), json=rescue_payload)
            if r2.status_code < 400:
                c2 = r2.json().get("choices") or []
                m2 = c2[0].get("message") if c2 else {}
                content = (m2.get("content") or "").strip() if isinstance(m2, dict) else ""
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return LLMCallResult(
            content=content,
            reasoning_content=reasoning,
            elapsed_ms=elapsed_ms,
            usage=usage,
        )

    async def prefill_cache(self, messages: list[dict[str, Any]]) -> float:
        """Warm-up prefill request (max_tokens=1) to populate GPU KV cache after a window rollover.

        For dual-template endpoints where `chat` and `thinking` templates use distinct prefix headers,
        warms BOTH the fast (`chat`) and slow (`thinking/low`) prefix trees so the next fast AND
        slow calls both hit 100% of the rolled-over KV cache immediately.
        """
        import asyncio

        await self._ensure_dedup_probe()
        req_msgs = list(messages)
        if not req_msgs or req_msgs[-1].get("role") != "user":
            req_msgs.append({"role": "user", "content": "[PREFILL]"})
        if self._is_responses():
            payload = self.build_fast_action_payload(req_msgs)
            payload["stream"] = False
            payload["max_output_tokens"] = 1
            t0 = time.perf_counter()
            resp = await self._client.post(self._endpoint(), headers=self._headers(), json=payload)
            if resp.status_code >= 400:
                raise RuntimeError(f"Prefill HTTP {resp.status_code}: {resp.text[:200]}")
            return (time.perf_counter() - t0) * 1000.0
        req_msgs, newly_sent = self._compress_images(req_msgs)

        async def _send(payload: dict[str, Any]) -> None:
            resp = await self._client.post(self._endpoint(), headers=self._headers(), json=payload)
            if resp.status_code >= 400:
                raise RuntimeError(f"Prefill HTTP {resp.status_code}: {resp.text[:200]}")

        fast_payload = self.build_fast_action_payload(req_msgs)
        fast_payload["stream"] = False
        fast_payload.pop("stream_options", None)
        fast_payload["max_tokens"] = 1

        t0 = time.perf_counter()
        if self.cfg.dialect.lower() == "deepseek":
            slow_payload = self.build_low_reflect_payload(req_msgs)
            slow_payload.pop("response_format", None)
            slow_payload["max_tokens"] = 1
            await asyncio.gather(_send(fast_payload), _send(slow_payload))
        else:
            await _send(fast_payload)
        self._uploaded_img_keys.update(newly_sent)
        return (time.perf_counter() - t0) * 1000.0

    async def detect_max_model_len(self) -> int | None:
        """Query OpenAI-compatible `/v1/models` to read deployed server `max_model_len` (best-effort)."""
        try:
            url = f"{self.cfg.base_url.rstrip('/')}/models"
            resp = await self._client.get(url, headers=self._headers(), timeout=3.0)
            if resp.status_code >= 400:
                return None
            items = resp.json().get("data") or []
            for item in items:
                if isinstance(item, dict) and item.get("id") == self.cfg.model:
                    val = item.get("max_model_len")
                    if isinstance(val, int) and val > 0:
                        return val
            for item in items:
                if isinstance(item, dict) and isinstance(item.get("max_model_len"), int):
                    return int(item["max_model_len"])
        except Exception:
            return None
        return None

    async def release_remote_session(self) -> None:
        """Best-effort cleanup of this session's image-dedup bucket on the remote proxy."""
        if not self._dedup_enabled or not self._uploaded_img_keys:
            return
        try:
            await self._client.delete(
                f"{self._base_root()}/_dedup_session/{self.session_id}",
                headers=self._headers(),
                timeout=2.0,
            )
        except Exception:
            pass
        finally:
            self._uploaded_img_keys.clear()

    async def aclose(self) -> None:
        await self.release_remote_session()
        if self._owns_client:
            await self._client.aclose()
