"""Volcengine (Doubao Speech) SAUC v3 full-duplex WebSocket streaming ASR backend.

Optional plugin backend (`asr.mode = "volcengine"`) using only stdlib + existing `websockets`
dependency. Implements the SAUC v3 binary frame protocol (4-byte header + Gzip JSON/PCM payload),
single `X-Api-Key` authentication (with legacy `appid:token` fallback), system proxy support via
`resolve_ws_proxy`, and a lightweight handshake `verify()` helper for client UI activation.
"""
from __future__ import annotations

import asyncio
import gzip
import inspect
import json
import struct
import time
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from ..config import ASRConfig, sanitize_api_token, sanitize_ascii_field
from ..llm.realtime_bridge import resolve_ws_proxy
from .asr import ASREvent

DEFAULT_VOLCENGINE_ENDPOINT = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async"
DEFAULT_VOLCENGINE_RESOURCE_ID = "volc.seedasr.sauc.duration"
VOLCENGINE_CONSOLE_URL = "https://console.volcengine.com/speech"

# SAUC v3 4-byte binary header constants
PROTOCOL_VERSION = 0x1
HEADER_SIZE_WORDS = 0x1  # 1 * 4 = 4 bytes

MSG_FULL_CLIENT_REQUEST = 0x1
MSG_AUDIO_ONLY_REQUEST = 0x2
MSG_FULL_SERVER_RESPONSE = 0x9
MSG_ERROR_RESPONSE = 0xF

FLAG_NONE = 0x0
FLAG_POS_SEQUENCE = 0x1
FLAG_LAST_NO_SEQUENCE = 0x2
FLAG_NEG_SEQUENCE = 0x3

SERIAL_NONE = 0x0
SERIAL_JSON = 0x1

COMPRESS_NONE = 0x0
COMPRESS_GZIP = 0x1

# Default minimum positive confidence threshold when server provides non-zero confidence.
# Note: Volcengine bigmodel streaming often reports 0.0 when confidence is omitted; 0.0 is
# treated as "not provided" rather than low confidence.
DEFAULT_MIN_CONFIDENCE = 0.35


@dataclass(frozen=True)
class VolcengineServerFrame:
    msg_type: int
    flags: int
    sequence: int | None
    is_last: bool
    error_code: int | None
    error_message: str
    payload: dict[str, Any]
    text: str
    definite: bool
    confidence: float | None
    utterances: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class VolcengineTranscriptUpdate:
    text: str
    definite: bool
    is_last: bool = False
    confidence: float | None = None
    elapsed_ms: float = 0.0
    utterances: tuple[dict[str, Any], ...] = ()


def resolve_volcengine_endpoint(cfg: ASRConfig, override: str | None = None) -> str:
    raw = sanitize_ascii_field(override if override is not None else cfg.endpoint)
    if raw.startswith(("ws://", "wss://")):
        return raw
    return DEFAULT_VOLCENGINE_ENDPOINT


def resolve_volcengine_resource_id(cfg: ASRConfig, override: str | None = None) -> str:
    raw = sanitize_ascii_field(override if override is not None else cfg.model)
    if raw.startswith("volc."):
        return raw
    return DEFAULT_VOLCENGINE_RESOURCE_ID


def build_volcengine_headers(
    cfg: ASRConfig,
    *,
    api_key_override: str | None = None,
    resource_id_override: str | None = None,
    connect_id: str | None = None,
) -> dict[str, str]:
    """Build SAUC v3 WebSocket handshake headers.

    Supports modern Doubao Speech single `X-Api-Key` credentials by default, and transparently
    accepts legacy `appid:access_token` credentials via `X-Api-App-Key` + `X-Api-Access-Key`.
    """
    raw_key = api_key_override if api_key_override is not None else cfg.api_key()
    key = sanitize_api_token(raw_key)
    if not key:
        raise ValueError("Volcengine ASR requires an API key")

    headers: dict[str, str] = {
        "X-Api-Resource-Id": resolve_volcengine_resource_id(cfg, resource_id_override),
        "X-Api-Connect-Id": connect_id or str(uuid.uuid4()),
    }
    if ":" in key:
        app_key, access_key = key.split(":", 1)
        if app_key and access_key:
            headers["X-Api-App-Key"] = app_key
            headers["X-Api-Access-Key"] = access_key
            return headers
    headers["X-Api-Key"] = key
    return headers


def _pack_header(msg_type: int, flags: int, serialization: int, compression: int) -> bytes:
    b0 = ((PROTOCOL_VERSION & 0x0F) << 4) | (HEADER_SIZE_WORDS & 0x0F)
    b1 = ((msg_type & 0x0F) << 4) | (flags & 0x0F)
    b2 = ((serialization & 0x0F) << 4) | (compression & 0x0F)
    return bytes((b0, b1, b2, 0x00))


def build_full_client_request(
    cfg: ASRConfig,
    *,
    rate: int = 16000,
    end_window_size: int = 800,
    enable_nonstream: bool = True,
    compress: bool = True,
) -> bytes:
    """Encode the initial SAUC v3 `FullClientRequest` binary frame."""
    audio_sec: dict[str, Any] = {
        "format": "pcm",
        "codec": "raw",
        "rate": int(rate),
        "bits": 16,
        "channel": 1,
    }
    lang = (cfg.language or "").strip()
    if lang:
        audio_sec["language"] = lang

    req_obj: dict[str, Any] = {
        "user": {"uid": "miniskydive"},
        "audio": audio_sec,
        "request": {
            "model_name": "bigmodel",
            "enable_itn": True,
            "enable_punc": True,
            "enable_ddc": True,
            "show_utterances": True,
            "result_type": "full",
            "end_window_size": int(end_window_size),
            "enable_nonstream": bool(enable_nonstream),
        },
    }
    raw = json.dumps(req_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if compress:
        body = gzip.compress(raw)
        comp = COMPRESS_GZIP
    else:
        body = raw
        comp = COMPRESS_NONE
    header = _pack_header(MSG_FULL_CLIENT_REQUEST, FLAG_NONE, SERIAL_JSON, comp)
    return header + struct.pack(">I", len(body)) + body


def encode_audio_frame(pcm: bytes, *, is_last: bool = False, compress: bool = True) -> bytes:
    """Encode a SAUC v3 `AudioOnlyRequest` binary frame."""
    flags = FLAG_LAST_NO_SEQUENCE if is_last else FLAG_NONE
    if compress and pcm:
        body = gzip.compress(pcm)
        comp = COMPRESS_GZIP
    else:
        body = pcm
        comp = COMPRESS_NONE
    header = _pack_header(MSG_AUDIO_ONLY_REQUEST, flags, SERIAL_NONE, comp)
    return header + struct.pack(">I", len(body)) + body


def _extract_confidence(result: dict[str, Any], utterances: list[dict[str, Any]]) -> float | None:
    """Extract a normalized positive confidence score if present, else `None`."""
    candidates: list[float] = []
    if utterances:
        last_u = utterances[-1]
        c = last_u.get("confidence")
        if isinstance(c, (int, float)) and not isinstance(c, bool) and float(c) > 0.0:
            candidates.append(float(c))
        words = last_u.get("words")
        if not candidates and isinstance(words, list):
            w_scores = [
                float(w["confidence"])
                for w in words
                if isinstance(w, dict)
                and isinstance(w.get("confidence"), (int, float))
                and not isinstance(w.get("confidence"), bool)
                and float(w["confidence"]) > 0.0
            ]
            if w_scores:
                candidates.append(sum(w_scores) / len(w_scores))
    top_c = result.get("confidence")
    if not candidates and isinstance(top_c, (int, float)) and not isinstance(top_c, bool) and float(top_c) > 0.0:
        candidates.append(float(top_c))
    if not candidates:
        return None
    val = candidates[0]
    # Normalize percentage-style confidence (e.g. 92 -> 0.92) if > 1.0
    return val / 100.0 if val > 1.0 else val


def decode_server_frame(data: bytes) -> VolcengineServerFrame:
    """Decode a SAUC v3 server binary frame (`FullServerResponse` or `ErrorResponse`)."""
    if len(data) < 4:
        raise ValueError(f"SAUC frame too short ({len(data)} bytes)")
    header_bytes = (data[0] & 0x0F) * 4
    if header_bytes < 4 or len(data) < header_bytes:
        raise ValueError(f"Invalid SAUC header size ({header_bytes} bytes)")

    msg_type = (data[1] >> 4) & 0x0F
    flags = data[1] & 0x0F
    serialization = (data[2] >> 4) & 0x0F
    compression = data[2] & 0x0F

    offset = header_bytes

    if msg_type == MSG_ERROR_RESPONSE:
        if len(data) < offset + 8:
            raise ValueError("Truncated SAUC error frame")
        err_code, err_size = struct.unpack_from(">II", data, offset)
        offset += 8
        raw_err = data[offset : offset + err_size]
        if compression == COMPRESS_GZIP and raw_err:
            raw_err = gzip.decompress(raw_err)
        err_text = raw_err.decode("utf-8", errors="replace").strip()
        payload: dict[str, Any] = {}
        if err_text.startswith("{"):
            try:
                parsed = json.loads(err_text)
                if isinstance(parsed, dict):
                    payload = parsed
                    err_text = str(parsed.get("error") or parsed.get("message") or err_text)
            except json.JSONDecodeError:
                pass
        return VolcengineServerFrame(
            msg_type=msg_type,
            flags=flags,
            sequence=None,
            is_last=True,
            error_code=err_code,
            error_message=err_text or f"Volcengine ASR error code {err_code}",
            payload=payload,
            text="",
            definite=False,
            confidence=None,
            utterances=(),
        )

    sequence: int | None = None
    if flags in (FLAG_POS_SEQUENCE, FLAG_NEG_SEQUENCE):
        if len(data) < offset + 4:
            raise ValueError("Truncated SAUC sequence field")
        (sequence,) = struct.unpack_from(">i", data, offset)
        offset += 4

    if len(data) < offset + 4:
        raise ValueError("Truncated SAUC payload size")
    (payload_size,) = struct.unpack_from(">I", data, offset)
    offset += 4
    raw_payload = data[offset : offset + payload_size]
    if compression == COMPRESS_GZIP and raw_payload:
        raw_payload = gzip.decompress(raw_payload)

    payload_obj: dict[str, Any] = {}
    if serialization == SERIAL_JSON and raw_payload:
        parsed = json.loads(raw_payload.decode("utf-8"))
        if isinstance(parsed, dict):
            payload_obj = parsed

    is_last = (flags in (FLAG_LAST_NO_SEQUENCE, FLAG_NEG_SEQUENCE)) or (sequence is not None and sequence < 0)

    # Some Volcengine error responses arrive inside a FullServerResponse JSON with non-20000000 code
    resp_code = payload_obj.get("code")
    if isinstance(resp_code, int) and resp_code not in (0, 20000000):
        err_msg = str(payload_obj.get("message") or payload_obj.get("error") or f"code={resp_code}")
        return VolcengineServerFrame(
            msg_type=MSG_ERROR_RESPONSE,
            flags=flags,
            sequence=sequence,
            is_last=True,
            error_code=resp_code,
            error_message=err_msg,
            payload=payload_obj,
            text="",
            definite=False,
            confidence=None,
            utterances=(),
        )

    result = payload_obj.get("result")
    if not isinstance(result, dict):
        result = {}
    raw_utterances = result.get("utterances")
    utterances = [u for u in raw_utterances if isinstance(u, dict)] if isinstance(raw_utterances, list) else []

    text = str(result.get("text") or "").strip()
    if not text and utterances:
        text = "".join(str(u.get("text") or "") for u in utterances).strip()

    definite = False
    if utterances:
        definite = bool(utterances[-1].get("definite"))
    elif is_last and text:
        definite = True

    confidence = _extract_confidence(result, utterances)
    return VolcengineServerFrame(
        msg_type=msg_type,
        flags=flags,
        sequence=sequence,
        is_last=is_last,
        error_code=None,
        error_message="",
        payload=payload_obj,
        text=text,
        definite=definite,
        confidence=confidence,
        utterances=tuple(utterances),
    )


async def _default_ws_connect(url: str, headers: dict[str, str]) -> Any:
    import websockets

    proxy = resolve_ws_proxy(url)
    kwargs: dict[str, Any] = {"open_timeout": 10.0}
    sig = inspect.signature(websockets.connect)
    if "additional_headers" in sig.parameters:
        kwargs["additional_headers"] = headers
    elif "extra_headers" in sig.parameters:
        kwargs["extra_headers"] = headers
    if "proxy" in sig.parameters:
        kwargs["proxy"] = proxy
    return await websockets.connect(url, **kwargs)


class VolcengineStreamingSession:
    """Full-duplex per-utterance streaming session over one SAUC v3 WebSocket connection."""

    def __init__(
        self,
        cfg: ASRConfig,
        *,
        rate: int = 16000,
        connect: Callable[[str, dict[str, str]], Awaitable[Any]] = _default_ws_connect,
        on_update: Callable[[VolcengineTranscriptUpdate], Awaitable[None]] | None = None,
        on_error: Callable[[Exception], Awaitable[None]] | None = None,
        chunk_ms: int = 100,
        end_window_size: int = 800,
        enable_nonstream: bool = True,
        min_confidence: float = DEFAULT_MIN_CONFIDENCE,
    ) -> None:
        self.cfg = cfg
        self.rate = int(rate)
        self._connect = connect
        self._on_update = on_update
        self._on_error = on_error
        self._chunk_bytes = max(640, int(self.rate * 2 * (chunk_ms / 1000.0)))
        self._end_window_size = end_window_size
        self._enable_nonstream = enable_nonstream
        self._min_confidence = min_confidence

        self._t0 = time.perf_counter()
        self._audio_q: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=256)
        self._ws: Any = None
        self._runner_task: asyncio.Task[None] | None = None
        self._done_event = asyncio.Event()
        self._closed = False
        self._last_update: VolcengineTranscriptUpdate | None = None
        self._last_definite: VolcengineTranscriptUpdate | None = None
        self._error: Exception | None = None

    @property
    def last_update(self) -> VolcengineTranscriptUpdate | None:
        return self._last_update

    @property
    def last_definite(self) -> VolcengineTranscriptUpdate | None:
        return self._last_definite

    @property
    def error(self) -> Exception | None:
        return self._error

    def start(self, initial_pcm: bytes = b"") -> None:
        if self._runner_task is not None:
            return
        self._t0 = time.perf_counter()
        if initial_pcm:
            self.feed(initial_pcm)
        self._runner_task = asyncio.create_task(self._run())

    def feed(self, pcm: bytes) -> None:
        if self._closed or not pcm:
            return
        try:
            self._audio_q.put_nowait(pcm)
        except asyncio.QueueFull:
            # Drop oldest queued chunk to keep live latency bounded
            try:
                self._audio_q.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                self._audio_q.put_nowait(pcm)
            except asyncio.QueueFull:
                pass

    async def _run(self) -> None:
        send_task: asyncio.Task[None] | None = None
        try:
            url = resolve_volcengine_endpoint(self.cfg)
            headers = build_volcengine_headers(self.cfg)
            self._ws = await self._connect(url, headers)
            await self._ws.send(
                build_full_client_request(
                    self.cfg,
                    rate=self.rate,
                    end_window_size=self._end_window_size,
                    enable_nonstream=self._enable_nonstream,
                )
            )
            send_task = asyncio.create_task(self._sender_loop())
            await self._receiver_loop()
            if send_task is not None:
                await send_task
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._error = exc
            if self._on_error is not None:
                try:
                    await self._on_error(exc)
                except Exception:
                    pass
        finally:
            self._closed = True
            if send_task is not None and not send_task.done():
                send_task.cancel()
                await asyncio.gather(send_task, return_exceptions=True)
            if self._ws is not None:
                try:
                    await self._ws.close()
                except Exception:
                    pass
                self._ws = None
            self._done_event.set()

    async def _sender_loop(self) -> None:
        buf = bytearray()
        while True:
            chunk = await self._audio_q.get()
            if chunk is None:
                if buf:
                    await self._ws.send(encode_audio_frame(bytes(buf), is_last=True))
                    buf.clear()
                else:
                    await self._ws.send(encode_audio_frame(b"", is_last=True))
                return
            buf.extend(chunk)
            while len(buf) >= self._chunk_bytes:
                packet = bytes(buf[: self._chunk_bytes])
                del buf[: self._chunk_bytes]
                await self._ws.send(encode_audio_frame(packet, is_last=False))

    async def _receiver_loop(self) -> None:
        async for raw in self._ws:
            if not isinstance(raw, (bytes, bytearray)):
                continue
            frame = decode_server_frame(bytes(raw))
            if frame.msg_type == MSG_ERROR_RESPONSE:
                raise RuntimeError(f"Volcengine ASR error ({frame.error_code}): {frame.error_message}")
            if frame.text:
                elapsed_ms = (time.perf_counter() - self._t0) * 1000.0
                # Filter out low-confidence non-definite noise only when server explicitly reports a positive score
                if (
                    not frame.definite
                    and not frame.is_last
                    and frame.confidence is not None
                    and frame.confidence < self._min_confidence
                ):
                    if frame.is_last:
                        return
                    continue
                upd = VolcengineTranscriptUpdate(
                    text=frame.text,
                    definite=frame.definite,
                    is_last=frame.is_last,
                    confidence=frame.confidence,
                    elapsed_ms=elapsed_ms,
                    utterances=frame.utterances,
                )
                self._last_update = upd
                if upd.definite or upd.is_last:
                    self._last_definite = upd
                if self._on_update is not None:
                    await self._on_update(upd)
            if frame.is_last:
                return

    async def finish(self, *, timeout_s: float = 2.5) -> VolcengineTranscriptUpdate | None:
        """Signal end-of-utterance, await final server response (with timeout), and close cleanly."""
        if not self._closed:
            self._closed = True
            try:
                self._audio_q.put_nowait(None)
            except asyncio.QueueFull:
                try:
                    self._audio_q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    self._audio_q.put_nowait(None)
                except asyncio.QueueFull:
                    pass

        if self._runner_task is not None and not self._runner_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(self._runner_task), timeout=timeout_s)
            except TimeoutError:
                await self.cancel()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
        return self._last_definite or self._last_update

    async def cancel(self) -> None:
        self._closed = True
        task = self._runner_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
        self._done_event.set()


class VolcengineStreamingASR:
    """Volcengine Doubao Speech (SAUC v3) ASR client implementing `FastASR` + full-duplex streaming."""

    def __init__(
        self,
        cfg: ASRConfig,
        *,
        connect: Callable[[str, dict[str, str]], Awaitable[Any]] = _default_ws_connect,
    ) -> None:
        self.cfg = cfg
        self._connect = connect

    @property
    def name(self) -> str:
        return f"volcengine:{resolve_volcengine_resource_id(self.cfg)}"

    def open_stream(
        self,
        *,
        rate: int = 16000,
        on_update: Callable[[VolcengineTranscriptUpdate], Awaitable[None]] | None = None,
        on_error: Callable[[Exception], Awaitable[None]] | None = None,
        end_window_size: int = 800,
        enable_nonstream: bool = True,
    ) -> VolcengineStreamingSession:
        return VolcengineStreamingSession(
            self.cfg,
            rate=rate,
            connect=self._connect,
            on_update=on_update,
            on_error=on_error,
            end_window_size=end_window_size,
            enable_nonstream=enable_nonstream,
        )

    async def transcribe(self, pcm: bytes, rate: int) -> ASREvent:
        """One-shot streaming transcription fallback (used by PTT / `FastASR` protocol callers)."""
        t0 = time.perf_counter()
        if len(pcm) < 320:
            return ASREvent(text="", is_final=True, elapsed_ms=0.0)
        sess = self.open_stream(rate=rate)
        sess.start(pcm)
        final_upd = await sess.finish(timeout_s=max(3.0, min(self.cfg.timeout_s, 15.0)))
        if sess.error is not None and final_upd is None:
            raise sess.error
        text = final_upd.text.strip() if final_upd else ""
        return ASREvent(text=text, is_final=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)

    async def verify(
        self,
        *,
        api_key: str | None = None,
        endpoint: str | None = None,
        resource_id: str | None = None,
        timeout_s: float = 8.0,
    ) -> dict[str, Any]:
        """Verify Volcengine API key via real WebSocket handshake + `FullClientRequest` ACK (no audio billed)."""
        t0 = time.perf_counter()
        url = resolve_volcengine_endpoint(self.cfg, endpoint)
        rid = resolve_volcengine_resource_id(self.cfg, resource_id)
        try:
            headers = build_volcengine_headers(
                self.cfg,
                api_key_override=api_key,
                resource_id_override=rid,
            )
        except ValueError as exc:
            return {"ok": False, "provider": "volcengine", "error": str(exc)}

        ws: Any = None
        try:
            ws = await asyncio.wait_for(self._connect(url, headers), timeout=timeout_s)
            await asyncio.wait_for(
                ws.send(build_full_client_request(self.cfg, rate=16000)),
                timeout=timeout_s,
            )
            # Wait for the initial server ACK frame (or error frame)
            recv_fn = getattr(ws, "recv", None)
            raw: Any = None
            if callable(recv_fn):
                raw = await asyncio.wait_for(recv_fn(), timeout=timeout_s)
            else:
                async def _first_msg() -> Any:
                    async for item in ws:
                        return item
                    return None

                raw = await asyncio.wait_for(_first_msg(), timeout=timeout_s)

            if isinstance(raw, (bytes, bytearray)):
                frame = decode_server_frame(bytes(raw))
                if frame.msg_type == MSG_ERROR_RESPONSE:
                    return {
                        "ok": False,
                        "provider": "volcengine",
                        "endpoint": url,
                        "resource_id": rid,
                        "error_code": frame.error_code,
                        "error": frame.error_message,
                    }
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return {
                "ok": True,
                "provider": "volcengine",
                "endpoint": url,
                "resource_id": rid,
                "latency_ms": latency_ms,
            }
        except TimeoutError:
            return {
                "ok": False,
                "provider": "volcengine",
                "endpoint": url,
                "resource_id": rid,
                "error": f"Handshake timed out after {timeout_s:.0f}s",
            }
        except Exception as exc:
            return {
                "ok": False,
                "provider": "volcengine",
                "endpoint": url,
                "resource_id": rid,
                "error": str(exc)[:220],
            }
        finally:
            if ws is not None:
                try:
                    await ws.close()
                except Exception:
                    pass

    async def aclose(self) -> None:
        return None
