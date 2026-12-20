"""Wire-level checks for Chat Completions without network access."""

import asyncio
import json

import httpx
import pytest

from skydive_agent.config import LLMConfig, load_config
from skydive_agent.llm.client import UnifiedDualModeLLM


@pytest.mark.parametrize("official", [True, False])
def test_chat_requests(official):
    base = "https://api.openai.com/v1" if official else "https://gateway.example/custom/v1"
    cfg = LLMConfig(
        base_url=base + ("/" if official else "/chat/completions/"),
        dialect="auto" if official else "compatible",
        model="custom/model",
        api_key_value="test-key",
    )
    messages = [{"role": "user", "content": [
        {"type": "text", "text": "Return JSON"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
    ]}]
    calls = []

    def handler(request):
        assert request.method == "POST"
        assert str(request.url) == base + "/chat/completions"
        assert request.headers["authorization"] == "Bearer test-key"
        assert "X-SkyDive-Session-Id" not in request.headers
        body = json.loads(request.content)
        calls.append(body)
        assert body["messages"][:1] == messages
        assert body["model"] == cfg.model
        key = "max_completion_tokens" if official else "max_tokens"
        assert body[key] == [cfg.action_max_tokens, cfg.reflect_max_tokens, 512][len(calls)-1]
        required = {"model", "messages", "stream", key}
        if official:
            if body["stream"]:
                required.add("stream_options")
                assert body["stream_options"] == {"include_usage": True}
            else:
                required.add("response_format")
                assert body["response_format"] == {"type": "json_object"}
        assert set(body) == required
        if body["stream"]:
            return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n')
        content = "" if len(calls) == 2 else '{"task_completed": true}'
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            llm = UnifiedDualModeLLM(cfg, http_client=client)
            assert await llm.detect_max_model_len() is None
            assert await llm.prefill_cache(messages) == 0
            assert [chunk async for chunk in llm.stream_fast_action(messages)] == ["ok"]
            assert json.loads((await llm.reflect_low_thinking(messages)).content)["task_completed"]
            await llm.aclose()

    asyncio.run(run())
    assert len(calls) == 3


@pytest.mark.parametrize("backup_key", ["", "  ", "backup-key"])
def test_cross_origin_fallback(backup_key, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "primary-key")
    cfg = LLMConfig(
        base_url="https://api.openai.com/v1",
        fallback_base_url="https://backup.example/custom",
        fallback_dialect="compatible",
        fallback_api_key_value=backup_key,
        api_key_value="primary-key",
    )

    def handler(request):
        if request.url.host == "api.openai.com":
            assert request.headers["authorization"] == "Bearer primary-key"
            return httpx.Response(503)
        assert str(request.url) == "https://backup.example/custom/chat/completions"
        assert request.headers.get("authorization") == (f"Bearer {backup_key}" if backup_key.strip() else None)
        assert "max_tokens" in json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            parent = UnifiedDualModeLLM(cfg, http_client=client)
            child = parent.for_session("test")
            assert (await child.reflect_low_thinking([{"role": "user", "content": "JSON"}])).content == "{}"
            assert parent.cfg.base_url == "https://api.openai.com/v1"
            assert parent.cfg.api_key() == "primary-key"

    asyncio.run(run())


def test_explicit_profile_and_effort(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text('[llm]\ndialect="compatible"\nopenai_action_effort="none"\nopenai_reflect_effort="low"\n')
    monkeypatch.setenv("SKYDIVE_LLM_DIALECT", "openai")
    monkeypatch.setenv("SKYDIVE_API_BASE_URL", "https://gateway.example/v1")
    llm = UnifiedDualModeLLM(load_config(path).llm)
    assert llm.build_fast_action_payload([])["reasoning_effort"] == "none"
    assert llm.build_low_reflect_payload([])["reasoning_effort"] == "low"
    asyncio.run(llm.aclose())


def test_auto_preserves_existing_endpoints():
    cfg = LLMConfig(base_url="https://api.openai.com.example/v1")
    llm = UnifiedDualModeLLM(cfg)
    assert llm.build_fast_action_payload([])["chat_template_kwargs"]["thinking_mode"] == "chat"
    asyncio.run(llm.aclose())


def test_legacy_fallback_keeps_prefix_and_version():
    cfg = LLMConfig(base_url="http://localhost:8000/v1", fallback_base_url="http://localhost:9000/backend")
    llm = UnifiedDualModeLLM(cfg)
    assert llm._activate_fallback("test")
    assert llm._endpoint() == "http://localhost:9000/backend/v1/chat/completions"
    asyncio.run(llm.aclose())
