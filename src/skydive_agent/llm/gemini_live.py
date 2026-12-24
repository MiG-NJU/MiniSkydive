"""Wire format and validation for Google's Live BidiGenerateContent API."""
from __future__ import annotations

from typing import Any

from ..config import sanitize_ascii_field
from .realtime_tools import INSTRUCTIONS

DEFAULT_LIVE_MODEL = "gemini-live-1"
DEFAULT_LIVE_URL = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)


def resolve_model(model: str) -> str:
    value = sanitize_ascii_field(model).removeprefix("models/")
    if value in ("", "your-vision-model", "gemini-2.0-flash-live-001"):
        return DEFAULT_LIVE_MODEL
    return value


def build_setup(model: str, handle: str | None = None) -> dict[str, Any]:
    name = resolve_model(model)
    action: dict[str, Any] = {
        "name": "desktop_action",
        "description": "Execute one MiniSkydive desktop command and observe its result.",
        "parameters": {
            "type": "OBJECT",
            "properties": {"command": {"type": "STRING", "description": "One command in the specified syntax."}},
            "required": ["command"],
        },
    }
    # Older Live models already block by default and may reject explicit behavior.
    if name in (DEFAULT_LIVE_MODEL, "gemini-4-live"):
        action["behavior"] = "BLOCKING"
    return {
        "model": f"models/{name}",
        "generationConfig": {"responseModalities": ["AUDIO"]},
        "systemInstruction": {"parts": [{"text": INSTRUCTIONS}]},
        "tools": [{"functionDeclarations": [action]}],
        "inputAudioTranscription": {},
        "outputAudioTranscription": {},
        "contextWindowCompression": {"slidingWindow": {}},
        "sessionResumption": {"handle": handle} if handle else {},
    }
