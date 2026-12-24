"""Realtime WebSocket sessions for OpenAI and Gemini Live with verified desktop tool calls."""
from __future__ import annotations

import asyncio
import base64
import importlib.util
import inspect
import json
import time
import urllib.request
from uuid import uuid4
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from ..actions.parser import match_instant_clear
from ..config import LLMConfig, sanitize_api_token, sanitize_ascii_field
from ..types import ActionCommand, ActionResult, ScreenFrame
from . import gemini_live
from .realtime_tools import INSTRUCTIONS, parse_tool_action

DEFAULT_OPENAI_MODEL = "gpt-realtime-2.1-mini"
DEFAULT_OPENAI_URL = "wss://api.openai.com/v1/realtime"


def resolve_realtime_provider(cfg: LLMConfig) -> str | None:
    """Return `'openai_realtime'`, `'gemini_live'`, or `None` (standard HTTP VLM mode)."""
    dialect = (cfg.dialect or "").strip().lower()
    model = (cfg.model or "").strip().lower()
    url = (cfg.base_url or "").strip().lower()

    if dialect in ("gemini_live", "gemini-live"):
        return "gemini_live"
    if dialect in ("openai_realtime", "openai-realtime", "realtime"):
        return "openai_realtime"

    if "bidigeneratecontent" in url or ("gemini" in model and ("-live" in model or "_live" in model or model.endswith("live"))):
        return "gemini_live"
    if (url.startswith(("ws://", "wss://")) and "/realtime" in url) or ("realtime" in model and "gemini" not in model):
        return "openai_realtime"
    return None


def _is_loopback_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def resolve_ws_proxy(ws_url: str) -> str | None:
    """Resolve system/env proxy for WebSocket connections safely on Windows, macOS & Linux.

    On Windows 10/11 (Registry Internet Settings from Clash/v2rayN) and macOS, `getproxies()`
    often returns BOTH `socks` and `https`/`http`. Default `websockets` `proxy=True` prefers
    `socks`, which crashes with `ImportError: python-socks is required` when `python-socks`
    is not installed. Preferring `wss` -> `https` -> `http` uses stdlib HTTP CONNECT cleanly!
    """
    if _is_loopback_url(ws_url):
        return None
    parsed = urlparse(ws_url)
    port = parsed.port or (443 if parsed.scheme == "wss" else 80)
    if parsed.hostname and urllib.request.proxy_bypass(f"{parsed.hostname}:{port}"):
        return None
    proxies = urllib.request.getproxies()
    for scheme in ("wss", "https", "http", "ws"):
        cand = (proxies.get(scheme) or "").strip()
        if cand:
            if cand.startswith("socks") and importlib.util.find_spec("python_socks") is None:
                continue
            return cand
    socks_cand = (proxies.get("socks") or "").strip()
    if socks_cand and importlib.util.find_spec("python_socks") is not None:
        if socks_cand.startswith("http://"):
            return "socks5h://" + socks_cand[7:]
        return socks_cand
    return None


_STALE_DEFAULT_URLS = {
    "",
    "http://127.0.0.1:8000",
    "http://127.0.0.1:8000/v1",
    "http://localhost:8000",
    "http://localhost:8000/v1",
    "https://api.deepseek.com",
    "https://api.deepseek.com/v1",
}


def _provider_url(cfg: LLMConfig, provider: str) -> str:
    raw = sanitize_ascii_field(cfg.base_url).rstrip("/")
    parsed = urlparse(raw)
    if provider == "gemini_live":
        if parsed.scheme not in ("ws", "wss") or "/v1/realtime" in parsed.path.lower():
            return gemini_live.DEFAULT_LIVE_URL
        if parsed.hostname == "generativelanguage.googleapis.com":
            return parsed._replace(scheme="wss").geturl()
        return raw

    if raw.lower() in _STALE_DEFAULT_URLS or parsed.hostname == "generativelanguage.googleapis.com":
        return DEFAULT_OPENAI_URL
    scheme = "ws" if parsed.scheme in ("ws", "http") else "wss"
    if parsed.hostname == "api.openai.com":
        scheme = "wss"
    path = parsed.path.rstrip("/")
    if path in ("", "/v1") or (parsed.scheme in ("http", "https") and not path.endswith("/realtime")):
        path = path.removesuffix("/v1") + "/v1/realtime"
    return parsed._replace(scheme=scheme, path=path).geturl()


def realtime_origin(cfg: LLMConfig) -> tuple[str, str, str] | None:
    """Identify the destination of a retained key, including model-based routing."""
    provider = resolve_realtime_provider(cfg)
    if not provider:
        return None
    url = urlparse(_provider_url(cfg, provider))
    return provider, url.scheme, url.netloc


def build_realtime_endpoint(cfg: LLMConfig, provider: str) -> tuple[str, dict[str, str]]:
    """Keep official API keys out of URLs and connection errors."""
    ws_url = _provider_url(cfg, provider)
    parsed = urlparse(ws_url)
    q = dict(parse_qsl(parsed.query, keep_blank_values=True))
    token = sanitize_api_token(cfg.api_key(endpoint=ws_url, gemini_live=provider == "gemini_live"))
    if provider == "gemini_live":
        if parsed.hostname == "generativelanguage.googleapis.com":
            legacy_key = q.pop("key", "")
            if not cfg.api_key_cleared:
                token = token or legacy_key
        elif token and "key" not in q:
            q["key"] = token  # legacy gateway compatibility
        headers = {"x-goog-api-key": token} if token else {}
    else:
        model = q.get("model") or sanitize_ascii_field(cfg.model)
        if model in ("", "your-vision-model", "gpt-4o-realtime-preview"):
            model = DEFAULT_OPENAI_MODEL
        q["model"] = model
        headers = {"Authorization": f"Bearer {token}"} if token else {}
    return urlunparse(parsed._replace(query=urlencode(q))), headers


def _openai_setup() -> dict[str, Any]:
    return {
        "type": "session.update",
        "session": {
            "type": "realtime",
            "output_modalities": ["text"],
            "instructions": INSTRUCTIONS,
            "audio": {"input": {
                "format": {"type": "audio/pcm", "rate": 24000},
                "transcription": {"model": "gpt-transcribe"},
                "turn_detection": {"type": "server_vad", "create_response": False, "interrupt_response": True},
            }},
            "tools": [{
                "type": "function", "name": "desktop_action",
                "description": "Execute one desktop command and observe the updated screen.",
                "parameters": {
                    "type": "object", "properties": {"command": {"type": "string"}},
                    "required": ["command"], "additionalProperties": False,
                },
            }],
        },
    }


def _convert_norm1000_cmd_to_session_space(
    cmd: ActionCommand,
    frame: ScreenFrame | None,
    session_coord_space: str,
) -> ActionCommand:
    """Convert `0..1000` normalized model coordinates to pixel coordinates when session uses `coord_space='pixel'`."""
    if session_coord_space != "pixel":
        return cmd
    w = frame.width if frame and frame.width > 0 else 1280
    h = frame.height if frame and frame.height > 0 else 800

    def _mx(v: Any) -> int:
        f = float(v)
        # If model already emitted >1000 raw pixel, clamp within frame width
        if f > 1000.0:
            return max(0, min(w - 1, int(round(f))))
        return max(0, min(w - 1, int(round((max(0.0, min(1000.0, f)) / 1000.0) * max(1, w - 1)))))

    def _my(v: Any) -> int:
        f = float(v)
        if f > 1000.0:
            return max(0, min(h - 1, int(round(f))))
        return max(0, min(h - 1, int(round((max(0.0, min(1000.0, f)) / 1000.0) * max(1, h - 1)))))

    args = dict(cmd.args)
    if "x" in args and "y" in args and args["x"] is not None and args["y"] is not None:
        args["x"], args["y"] = _mx(args["x"]), _my(args["y"])
    if "x1" in args and "y1" in args:
        args["x1"], args["y1"] = _mx(args["x1"]), _my(args["y1"])
    if "x2" in args and "y2" in args:
        args["x2"], args["y2"] = _mx(args["x2"]), _my(args["y2"])
    if "cx" in args and "cy" in args:
        args["cx"], args["cy"] = _mx(args["cx"]), _my(args["cy"])
        if "r" in args:
            args["r"] = max(2, int(round(float(args["r"]) / 1000.0 * min(w, h))))
        if "rx" in args:
            args["rx"] = max(2, int(round(float(args["rx"]) / 1000.0 * w)))
        if "ry" in args:
            args["ry"] = max(2, int(round(float(args["ry"]) / 1000.0 * h)))
    if "points" in args and isinstance(args["points"], list):
        args["points"] = [(_mx(px), _my(py)) for px, py in args["points"]]
    return ActionCommand(verb=cmd.verb, args=args, raw=cmd.raw)


class RealtimeSessionBridge:
    """Bidirectional WebSocket bridge connecting a `SkydiveAppSession` to OpenAI Realtime or Gemini Live."""

    def __init__(
        self,
        *,
        cfg_getter: Callable[[], LLMConfig],
        coord_space_getter: Callable[[], str],
        max_steps_getter: Callable[[], int],
        latest_frame_getter: Callable[[], ScreenFrame | None],
        fresh_frame_capturer: Callable[[int], Awaitable[ScreenFrame | None]],
        action_executor: Callable[[ActionCommand, ScreenFrame | None], Awaitable[ActionResult]],
        event_emitter: Callable[..., Awaitable[None]],
        label_setter: Callable[[str, str | None], Awaitable[None]],
        on_task_open: Callable[[str], Awaitable[None]],
        on_task_close: Callable[[str, str], Awaitable[None]],
        pcm24_to_16k: Callable[[bytes], bytes],
    ) -> None:
        self._get_cfg = cfg_getter
        self._get_coord_space = coord_space_getter
        self._get_max_steps = max_steps_getter
        self._get_latest_frame = latest_frame_getter
        self._capture_fresh = fresh_frame_capturer
        self._execute_action = action_executor
        self._emit = event_emitter
        self._set_label = label_setter
        self._open_task = on_task_open
        self._close_task = on_task_close
        self._pcm24_to_16k = pcm24_to_16k

        self.provider: str | None = None
        self._ws: Any = None
        self._conn_task: asyncio.Task[Any] | None = None
        self._ready = asyncio.Event()
        self._send_lock = asyncio.Lock()
        self._closed = False

        self._resume_handle: str | None = None
        self._retry_after = 0.0
        self._conn_sig: tuple[str, str, str, str] | None = None
        self._request_id: str | None = None
        self._speech_id: str | None = None
        self._last_video_sent_at: float = 0.0
        self._step_count: int = 0
        self._turn_cancelled: bool = False
        self._active_turn_opened_task: bool = False
        self._gemini_transcript_buf = ""
        self._output = ""
        self._video_lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()
        self._mic_active = False
        self._pending: dict[str, asyncio.Task[Any]] = {}
        self._seen_calls: set[str] = set()
        self._failure: str | None = None
        self._turn_t0: float = 0.0
        self.last_ttft_ms: float | None = None

    @property
    def busy(self) -> bool:
        return self._active_turn_opened_task or bool(self._speech_id or self._pending) or self._connect_lock.locked()

    def active_provider(self) -> str | None:
        return resolve_realtime_provider(self._get_cfg())

    def _config_signature(self, prov: str) -> tuple[str, str, str, str]:
        cfg = self._get_cfg()
        ws_url, headers = build_realtime_endpoint(cfg, prov)
        auth = headers.get("x-goog-api-key") or headers.get("Authorization", "")
        return (prov, ws_url, sanitize_ascii_field(cfg.model), auth)

    async def on_config_updated(self) -> None:
        prov = self.active_provider()
        if prov is None:
            await self._teardown_socket()
            self._conn_sig = None
            return
        if self._conn_sig is not None and self._config_signature(prov) != self._conn_sig:
            await self._teardown_socket()
            self._conn_sig = None

    async def ensure_connected(self) -> bool:
        prov = self.active_provider()
        if prov is None or self._closed:
            return False
        async with self._connect_lock:
            sig = self._config_signature(prov)
            if self._conn_sig == sig and time.monotonic() < self._retry_after:
                return False
            if self._conn_sig != sig or self._conn_task is None or self._conn_task.done():
                await self._teardown_socket()
                self.provider = prov
                self._conn_sig = sig
                self._conn_task = asyncio.create_task(self._connection_loop(prov, sig))
            try:
                await asyncio.wait_for(self._ready.wait(), timeout=12.0)
                return self._ws is not None and self._conn_sig == sig
            except TimeoutError:
                await self._teardown_socket()
                return False

    async def _teardown_socket(self) -> None:
        self._retry_after = 0.0
        self._mic_active = False
        self._turn_cancelled = True
        await self._cancel_tools()
        self._resume_handle = self._request_id = self._speech_id = None
        self._seen_calls.clear()
        ws = self._ws
        self._ws = None
        self._ready.clear()
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        if self._conn_task is not None and not self._conn_task.done():
            self._conn_task.cancel()
            await asyncio.gather(self._conn_task, return_exceptions=True)
        self._conn_task = None
        self._ready.clear()

    async def aclose(self) -> None:
        self._closed = True
        await self._teardown_socket()

    async def _ws_send(self, obj: dict[str, Any]) -> bool:
        ws = self._ws
        if ws is None:
            return False
        raw = json.dumps(obj, ensure_ascii=False)
        async with self._send_lock:
            try:
                await ws.send(raw)
                return True
            except Exception:
                return False

    def _reset_turn_state(self) -> None:
        self._turn_cancelled = False
        self._turn_t0 = time.perf_counter()
        self.last_ttft_ms = None
        self._step_count = 0
        self._request_id = self._speech_id = None
        self._output = self._gemini_transcript_buf = ""
        self._failure = None

    async def cancel_current(self, reason: str = "user_stop") -> None:
        self._turn_cancelled = True
        self._request_id = self._speech_id = None
        await self._cancel_tools()
        if self._active_turn_opened_task:
            self._active_turn_opened_task = False
            await self._close_task("cancelled", reason)
        self._output = self._gemini_transcript_buf = ""
        self._failure = None
        if reason != "barge_in":
            # Disconnect on explicit stop. Server VAD interrupts without losing new audio.
            await self._teardown_socket()

    async def push_audio_24k(self, pcm24k: bytes) -> None:
        if not pcm24k or not await self.ensure_connected():
            return
        if self.provider == "gemini_live":
            pcm16k = self._pcm24_to_16k(pcm24k)
            b64 = base64.b64encode(pcm16k).decode("ascii")
            self._mic_active = await self._ws_send(
                {
                    "realtimeInput": {
                        "audio": {
                            "mimeType": "audio/pcm;rate=16000",
                            "data": b64,
                        }
                    }
                }
            )
        elif self.provider == "openai_realtime":
            b64 = base64.b64encode(pcm24k).decode("ascii")
            self._mic_active = await self._ws_send({"type": "input_audio_buffer.append", "audio": b64})

    async def push_frame(self, frame: ScreenFrame, change_ratio: float = 0.0) -> None:
        if self.active_provider() != "gemini_live":
            return
        elapsed = time.monotonic() - self._last_video_sent_at
        if self._video_lock.locked() or elapsed < (3.0 if change_ratio < 0.015 else 1.0):
            return
        if await self.ensure_connected():
            await self._send_video(frame)

    async def _send_video(self, frame: ScreenFrame, *, required: bool = False) -> bool:
        async with self._video_lock:
            delay = 1.0 - (time.monotonic() - self._last_video_sent_at)
            if delay > 0:
                if not required:
                    return False
                await asyncio.sleep(delay)
            video = {"mimeType": "image/jpeg", "data": base64.b64encode(frame.jpeg_bytes).decode("ascii")}
            sent = await self._ws_send({"realtimeInput": {"video": video}})
            if sent:
                self._last_video_sent_at = time.monotonic()
            return sent

    async def _send_openai_input(self, frame: ScreenFrame | None, text: str = "") -> bool:
        content = []
        if frame is not None:
            data = base64.b64encode(frame.jpeg_bytes).decode("ascii")
            content.append({"type": "input_image", "image_url": f"data:image/jpeg;base64,{data}"})
        if text:
            content.append({"type": "input_text", "text": text})
        return not content or await self._ws_send({
            "type": "conversation.item.create",
            "item": {"type": "message", "role": "user", "content": content},
        })

    async def _request_openai_response(self) -> bool:
        # Bind each response (including tool follow-ups) to its own request.
        self._request_id = uuid4().hex
        return await self._ws_send({
            "type": "response.create",
            "response": {
                "metadata": {"request_id": self._request_id},
                "tool_choice": "none" if self._failure else "auto",
            },
        })

    async def submit_text(self, text: str) -> bool:
        goal = text.strip()
        if not goal:
            return False
        if self._active_turn_opened_task or self._speech_id or self._pending or self._output:
            await self.cancel_current(reason="superseded_by_new_input")
        if match_instant_clear(goal):
            await self._emit("ink.draw", shape="clear", params={})
            return True
        if not await self.ensure_connected():
            await self._emit(
                "error",
                code="realtime",
                message=f"Could not connect to {self.active_provider()} WebSocket endpoint.",
            )
            return False

        self._reset_turn_state()
        self._active_turn_opened_task = True
        await self._open_task(goal)
        await self._set_label("Working", "Action")

        frame = self._get_latest_frame()
        if self.provider == "openai_realtime":
            if await self._send_openai_input(frame, goal) and await self._request_openai_response():
                return True
        else:
            if frame is not None:
                await self._send_video(frame)
            if not self._turn_cancelled and await self._ws_send({"realtimeInput": {"text": goal}}):
                return True
        await self.cancel_current("send_failed")
        return False

    async def _connection_loop(self, provider: str, expected_sig: tuple[str, str, str, str]) -> None:
        import websockets

        conn_params = inspect.signature(websockets.connect).parameters
        while not self._closed and self.active_provider() == provider and self._config_signature(provider) == expected_sig:
            self._ready.clear()
            cfg = self._get_cfg()
            ws_url, headers = build_realtime_endpoint(cfg, provider)
            ws_kwargs: dict[str, Any] = {"max_size": 24 * 1024 * 1024}
            if "additional_headers" in conn_params:
                ws_kwargs["additional_headers"] = headers
            elif "extra_headers" in conn_params:
                ws_kwargs["extra_headers"] = headers
            if "proxy" in conn_params:
                ws_kwargs["proxy"] = resolve_ws_proxy(ws_url)
            try:
                async with websockets.connect(ws_url, **ws_kwargs) as ws:
                    self._ws = ws
                    if not self._resume_handle:
                        self._seen_calls.clear()
                    if provider == "openai_realtime":
                        await self._ws_send(_openai_setup())
                        await self._consume_openai_realtime(ws)
                    else:
                        self._last_video_sent_at = 0.0
                        await self._ws_send({"setup": gemini_live.build_setup(cfg.model, self._resume_handle)})
                        await self._consume_gemini_live(ws)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # A provider may echo the URL or key in the close reason.
                code = getattr(getattr(exc, "rcvd", None), "code", None)
                status = getattr(getattr(exc, "response", None), "status_code", None)
                message = f"{provider}: {type(exc).__name__} ({code or status or 'connection failed'})"
                if not self._closed:
                    await self._emit("error", code="realtime", message=message)
                if code in (1007, 1008) or status in (400, 401, 403, 429):
                    if self._resume_handle and not self._ready.is_set():
                        self._resume_handle = None
                    else:
                        # Do not retry a rejected credential on every microphone packet.
                        self._retry_after = time.monotonic() + 30
                        return
            finally:
                self._ws = None
                await self._cancel_tools()
                self._mic_active = False
                self._request_id = self._speech_id = None
                self._output = self._gemini_transcript_buf = ""
                self._failure = None
                if self._active_turn_opened_task:
                    self._active_turn_opened_task = False
                    self._resume_handle = None
                    await self._close_task("stopped", "disconnected")
                self._ready.set()
            if self._retry_after > time.monotonic():
                return
            if not self._closed:
                await asyncio.sleep(1.5)

    async def _consume_openai_realtime(self, ws: Any) -> None:
        async for raw in ws:
            ev = json.loads(raw)
            kind = ev.get("type")
            response = ev.get("response") or {}
            if kind == "error":
                # Never replay an old request or echo server messages containing credentials.
                await self._emit("error", code="realtime", message="OpenAI Realtime rejected the request. Check model, key and quota.")
                self._retry_after = time.monotonic() + 30
                return
            if kind == "session.updated":
                self._reset_turn_state()
                self._ready.set()
                continue
            if not self._ready.is_set() or self._turn_cancelled:
                continue
            if kind == "input_audio_buffer.speech_started" and self._mic_active and ev.get("item_id"):
                await self.cancel_current(reason="barge_in")
                self._reset_turn_state()
                self._speech_id = ev["item_id"]
                await self._emit("live.activity", who="user", active=True)
            elif kind == "input_audio_buffer.committed" and self._speech_id and ev.get("item_id") == self._speech_id:
                self._speech_id = None
                self._active_turn_opened_task = True
                await self._open_task("Realtime voice command")
                if not await self._send_openai_input(self._get_latest_frame()) or not await self._request_openai_response():
                    return
            elif kind == "input_audio_buffer.speech_stopped":
                await self._emit("live.activity", who="user", active=False)
                self._turn_t0 = time.perf_counter()
            elif kind == "conversation.item.input_audio_transcription.completed":
                transcript = (ev.get("transcript") or "").strip()
                if transcript:
                    await self._emit("live.transcript", role="user", text=transcript, final=True)
            elif kind in ("response.output_text.delta", "response.function_call_arguments.delta"):
                if self._request_id and self.last_ttft_ms is None:
                    self.last_ttft_ms = round((time.perf_counter() - self._turn_t0) * 1000, 1)
            elif kind == "response.done" and self._request_id and self._active_turn_opened_task:
                if (response.get("metadata") or {}).get("request_id") != self._request_id:
                    continue
                self._request_id = None
                await self._openai_done(response)

    async def _openai_done(self, response: dict[str, Any]) -> None:
        # Deltas and cancelled/incomplete responses may contain partial tool calls.
        if response.get("status") != "completed":
            self._failure = "cancelled" if response.get("status") == "cancelled" else "failed"
            await self._finish_turn()
            return
        output = response.get("output") or []
        calls = [item for item in output if item.get("type") == "function_call"]
        if not calls:
            self._output = "".join(
                part.get("text", "") for item in output if item.get("type") == "message"
                for part in item.get("content", []) if part.get("type") == "output_text"
            )
            await self._finish_turn()
            return
        call = calls[0]
        cid = call.get("call_id")
        if (len(calls) != 1 or not isinstance(cid, str) or not cid or cid in self._seen_calls
                or self._failure or any(not t.done() for t in self._pending.values())):
            self._failure = self._failure or "action_failed"
            await self._finish_turn()
            return
        try:
            args = json.loads(call.get("arguments", ""))
        except (TypeError, ValueError):
            args = None
        self._seen_calls.add(cid)
        self._schedule_tool({"id": cid, "name": call.get("name"), "args": args})

    def _schedule_tool(self, call: dict[str, Any]) -> None:
        cid = call["id"]
        task = asyncio.create_task(self._run_tool(call))
        self._pending[cid] = task
        task.add_done_callback(lambda _, key=cid: self._pending.pop(key, None))

    async def _cancel_tools(self, ids: list[str] | None = None) -> None:
        tasks = [t for key, t in self._pending.items() if ids is None or key in ids]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_tool(self, call: dict[str, Any]) -> None:
        # Keep the reader available for interruption while awaiting a desktop ACK.
        response: dict[str, Any] = {"ok": False}
        fresh = None
        action = parse_tool_action(call)
        if self._turn_cancelled:
            return
        if not self._active_turn_opened_task or self._failure:
            response["error"] = "No active request."
        elif action is None:
            response["error"] = "Invalid desktop action."
        elif self._step_count >= max(1, self._get_max_steps()):
            self._failure = "max_steps"
            response["error"] = "Step limit reached. Stop now."
        else:
            self._step_count += 1
            try:
                await self._set_label("Working", "Action")
                frame = self._get_latest_frame()
                mapped = _convert_norm1000_cmd_to_session_space(action, frame, self._get_coord_space())
                result = await self._execute_action(mapped, frame)
                if not result.ok:
                    response["error"] = "Action failed. Do not retry automatically."
                else:
                    fresh = await self._capture_fresh(frame.seq + 1 if frame else self._step_count)
                    response.update(ok=True, simulated=result.simulated, screenUpdated=fresh is not None)
                    if fresh is None and not result.simulated:
                        self._failure = "screen_unavailable"
                        response.update(ok=False, error="Action executed but screenshot unavailable. Stop now.")
            except Exception:
                response.update(ok=False, error="Desktop or screen capture unavailable.")
        if not response["ok"] and not self._failure:
            self._failure = "action_failed"
        if self.provider == "openai_realtime":
            item = {"type": "function_call_output", "call_id": call["id"], "output": json.dumps(response)}
            sent = await self._ws_send({"type": "conversation.item.create", "item": item})
            if not sent or not await self._send_openai_input(fresh) or not await self._request_openai_response():
                self._failure = "send_failed"
                await self._finish_turn()
            return
        reply = {"id": call["id"], "name": call["name"], "response": response}
        if fresh is not None:
            if gemini_live.resolve_model(self._get_cfg().model) in (gemini_live.DEFAULT_LIVE_MODEL, "gemini-4-live"):
                # Separate video frames can miss a blocking call's context.
                data = base64.b64encode(fresh.jpeg_bytes).decode("ascii")
                reply["parts"] = [{"inlineData": {"mimeType": "image/jpeg", "data": data}}]
            else:
                response["screenUpdated"] = await self._send_video(fresh, required=True)
        await self._ws_send({"toolResponse": {"functionResponses": [reply]}})

    async def _finish_turn(self) -> None:
        if self._turn_cancelled:
            return
        if self._gemini_transcript_buf.strip():
            await self._emit("live.transcript", role="user", text=self._gemini_transcript_buf.strip(), final=True)
        self._gemini_transcript_buf = ""
        text = self._output.strip()
        self._output = ""
        if text:
            # Deliver a caption directly. Never parse speech, thoughts or model text as actions.
            await self._execute_action(ActionCommand(verb="say", args={"text": text}, raw="say"), None)
        if self._active_turn_opened_task:
            self._active_turn_opened_task = False
            outcome = self._failure or "completed"
            await self._close_task(outcome, outcome)
        self._failure = None
        self._mic_active = False
        self._step_count = 0
        await self._set_label("Listening", None)

    async def _consume_gemini_live(self, ws: Any) -> None:
        async for raw in ws:
            ev = json.loads(raw)
            if "setupComplete" in ev:
                self._reset_turn_state()
                self._ready.set()
                continue
            if "error" in ev:
                await self._emit("error", code="realtime", message="Gemini Live rejected the request. Check model, key and quota.")
                self._retry_after = time.monotonic() + 30
                return
            if not self._ready.is_set():
                continue
            upd = ev.get("sessionResumptionUpdate")
            if isinstance(upd, dict):
                self._resume_handle = upd.get("newHandle") if upd.get("resumable") else None
            if "toolCallCancellation" in ev:
                ids = ev["toolCallCancellation"].get("ids", [])
                if any(cid in self._pending for cid in ids):
                    self._failure = "cancelled"
                await self._cancel_tools(ids)
            sc = ev.get("serverContent") or {}
            if sc.get("interrupted"):
                await self.cancel_current(reason="barge_in")
                self._reset_turn_state()
                continue
            if self._turn_cancelled:
                continue
            user = sc.get("inputTranscription") or {}
            speech = (user.get("text") or "").strip()
            voice_start = (ev.get("voiceActivity") or {}).get("type") == "ACTIVITY_START"
            # Background video alone must never authorize desktop input.
            if self._mic_active and (speech or voice_start) and not self._active_turn_opened_task:
                self._active_turn_opened_task = True
                await self._open_task(speech or "Realtime voice command")
            calls = (ev.get("toolCall") or {}).get("functionCalls") or []
            if (calls or sc.get("modelTurn") or sc.get("outputTranscription")) and self.last_ttft_ms is None:
                self.last_ttft_ms = round((time.perf_counter() - self._turn_t0) * 1000, 1)
            for call in calls:
                cid = call.get("id") if isinstance(call, dict) else None
                if not isinstance(cid, str) or not cid or cid in self._seen_calls:
                    continue
                self._seen_calls.add(cid)
                if not isinstance(call.get("name"), str):
                    continue
                # Check the turn before scheduling. A buffered voice event can arrive
                # before the task runs and must not authorize an earlier call.
                if not self._active_turn_opened_task or any(not t.done() for t in self._pending.values()):
                    reply = {"id": cid, "name": call["name"],
                             "response": {"ok": False, "error": "No active request or previous action still pending."}}
                    await self._ws_send({"toolResponse": {"functionResponses": [reply]}})
                    continue
                self._schedule_tool(call)

            if user:
                self._gemini_transcript_buf += user.get("text") or ""
                final = bool(user.get("finished"))
                if self._gemini_transcript_buf.strip():
                    await self._emit("live.transcript", role="user", text=self._gemini_transcript_buf.strip(), final=final)
                if final:
                    self._gemini_transcript_buf = ""
            out = sc.get("outputTranscription")
            if isinstance(out, dict):
                self._output += out.get("text") or ""
            if sc.get("turnComplete"):
                # Blocking calls must have finished before another turn is accepted.
                if any(not t.done() for t in self._pending.values()):
                    await self._cancel_tools()
                    self._failure = "cancelled"
                await self._finish_turn()
