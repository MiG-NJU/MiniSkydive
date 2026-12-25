"""Protocol presets shared by the Windows and Linux settings dialogs."""
from __future__ import annotations

from typing import Any

from .config import LLMConfig, split_live_key
from .llm.realtime_bridge import gemini_origin
from .llm.gemini_live import DEFAULT_LIVE_MODEL, DEFAULT_LIVE_URL, resolve_model

DIALECTS = {
    "deepseek": ("http://127.0.0.1:8000/v1", "your-vision-model"),
    "openai_realtime": ("wss://api.openai.com/v1/realtime", "gpt-4o-realtime-preview"),
    "gemini_live": (DEFAULT_LIVE_URL, DEFAULT_LIVE_MODEL),
}
_PRESET_URLS = {"", *(url for url, _ in DIALECTS.values())}
_PRESET_MODELS = {"", *(model for _, model in DIALECTS.values())}


def protocol_fields(dialect: str, url: str, model: str) -> tuple[str, str]:
    """Replace only built-in presets. Users may have their own gateway or model."""
    preset_url, preset_model = DIALECTS[dialect]
    if url.strip().rstrip("/") in _PRESET_URLS:
        url = preset_url
    # Leaving a Live model selected would trigger automatic Gemini routing in HTTP mode.
    live_model = resolve_model(model)
    if model.strip() in _PRESET_MODELS or live_model == DEFAULT_LIVE_MODEL or (
        dialect != "gemini_live" and live_model == "gemini-4-live"
    ):
        model = preset_model
    return url, model


def migrate_gemini_settings(settings: dict[str, Any]) -> None:
    """Upgrade saved or runtime form fields in memory, before display or reconnect."""
    url = str(settings.get("url") or "")
    if "?" in url:
        cfg = LLMConfig(dialect=settings.get("dialect") or "", model=settings.get("model") or "", base_url=url)
        if gemini_origin(cfg):
            settings["url"], legacy = split_live_key(url)
            if legacy:
                settings.setdefault("token", legacy)
    if settings.get("dialect") in ("gemini_live", "gemini-live"):
        settings["dialect"] = "gemini_live"
        settings["url"], settings["model"] = protocol_fields(
            "gemini_live", str(settings.get("url") or ""), str(settings.get("model") or "")
        )


def switching_gemini(previous: str, selected: str) -> bool:
    gemini = {"gemini_live", "gemini-live"}
    return (previous in gemini) != (selected in gemini)


def needs_key_clear(previous: str, selected: dict[str, Any], has_key: bool, saved: dict[str, Any]) -> bool:
    """A blank field retains both the runtime and on-disk keys, which can differ."""
    if has_key and switching_gemini(previous, selected["dialect"]):
        return True

    def origin(fields: dict[str, Any]) -> tuple[str, str] | None:
        return gemini_origin(LLMConfig(
            dialect=fields.get("dialect") or previous, base_url=fields.get("url") or "",
            model=fields.get("model") or "",
        ))

    return bool(saved.get("token")) and origin(saved) != origin(selected)


def confirm_clear_key(parent: Any, *, chinese: bool = False) -> bool:
    """A blank key should never silently transfer credentials to another provider."""
    from tkinter import messagebox

    return messagebox.askyesno(
        "MiniSkydive",
        "切换服务商后，是否清除原有密钥并在不使用密钥的情况下保存？选择“否”可返回填写新密钥。"
        if chinese else
        "Clear the previous provider’s API key and save without a key? Choose No to enter a new key.",
        parent=parent, default=messagebox.NO,
    )
