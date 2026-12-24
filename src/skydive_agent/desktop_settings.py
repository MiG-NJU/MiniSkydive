"""Protocol presets shared by the Windows and Linux settings dialogs."""
from __future__ import annotations

from typing import Any

from .config import LLMConfig
from .llm.gemini_live import DEFAULT_LIVE_MODEL, DEFAULT_LIVE_URL, resolve_model
from .llm.realtime_bridge import DEFAULT_OPENAI_MODEL, DEFAULT_OPENAI_URL, realtime_origin

DIALECTS = {
    "deepseek": ("http://127.0.0.1:8000/v1", "your-vision-model"),
    "openai_realtime": (DEFAULT_OPENAI_URL, DEFAULT_OPENAI_MODEL),
    "gemini_live": (DEFAULT_LIVE_URL, DEFAULT_LIVE_MODEL),
}
_PRESET_URLS = {"", *(url for url, _ in DIALECTS.values())}
_PRESET_MODELS = {"", "gpt-4o-realtime-preview", *(model for _, model in DIALECTS.values())}


def protocol_fields(dialect: str, url: str, model: str) -> tuple[str, str]:
    """Replace only built-in presets. Users may have their own gateway or model."""
    preset_url, preset_model = DIALECTS[dialect]
    if url.strip().rstrip("/") in _PRESET_URLS:
        url = preset_url
    # Leaving a realtime preset selected would override the user's choice of HTTP mode.
    live_model = resolve_model(model)
    if (
        model.strip() in _PRESET_MODELS or live_model == DEFAULT_LIVE_MODEL
        or (dialect != "gemini_live" and live_model == "gemini-4-live")
        or (dialect != "openai_realtime" and model.strip() == "gpt-realtime-2.1")
    ):
        model = preset_model
    return url, model


def migrate_realtime_settings(settings: dict[str, Any]) -> None:
    """Upgrade saved or runtime form fields in memory before display or reconnect."""
    dialect = str(settings.get("dialect") or "").strip().lower().replace("-", "_")
    if dialect == "realtime":
        dialect = "openai_realtime"
    if dialect in ("openai_realtime", "gemini_live"):
        settings["dialect"] = dialect
        settings["url"], settings["model"] = protocol_fields(
            dialect, str(settings.get("url") or ""), str(settings.get("model") or "")
        )


def needs_key_clear(
    previous: dict[str, Any], selected: dict[str, Any], has_key: bool, saved: dict[str, Any],
) -> bool:
    """Compare the destination with both runtime and saved keys, which can differ."""
    def origin(fields: dict[str, Any]) -> tuple[str, str, str] | None:
        return realtime_origin(LLMConfig(
            dialect=fields.get("dialect") or "deepseek",
            base_url=fields.get("url") or "", model=fields.get("model") or "",
        ))

    target = origin(selected)
    return (has_key and origin(previous) != target) or (bool(saved.get("token")) and origin(saved) != target)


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
