"""Exercise the actual Chat wire format without calling an external model."""
from __future__ import annotations

import asyncio
import json
from unittest.mock import Mock

import httpx
import pytest

from skydive_agent.config import AppConfig, LLMConfig, VADConfig
from skydive_agent.llm.client import UnifiedDualModeLLM


GROUP = "group/deepseek"
MESSAGES = [{"role": "user", "content": "test"}]
CATALOG = {"id": GROUP, "magpie_label": "DeepSeek", "reasoning": True, "max_model_len": 65536}


class Gateway:
    def __init__(self):
        self.catalog = [CATALOG]
        self.probes = []
        self.calls = []
        self.error = None

    async def __call__(self, req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/_dedup_health"):
            return httpx.Response(404)
        if req.url.path.endswith("/models"):
            self.probes.append(req.url.path)
            await asyncio.sleep(0)
            if self.catalog is None:
                raise httpx.ReadTimeout("offline")
            return httpx.Response(200, json={"data": self.catalog})
        assert req.url.path.endswith("/chat/completions")
        body = json.loads(req.content)
        self.calls.append(body)
        if self.error:
            status, message = self.error
            self.error = None
            return httpx.Response(status, json={"error": {"message": message}})
        if body["stream"]:
            return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"done"}}]}\n\ndata: [DONE]\n\n')
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})


async def _fast(llm):
    assert [s async for s in llm.stream_fast_action(MESSAGES)] == ["done"]


def test_normalized_coordinates_require_confirmed_group_and_current_endpoint():
    async def run():
        gateway = Gateway()
        async with httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as http:
            llm = UnifiedDualModeLLM(LLMConfig(model=GROUP), http_client=http)
            session = llm.for_session("desktop")
            assert not session.prefers_normalized_coordinates
            await llm.detect_max_model_len()
            assert session.prefers_normalized_coordinates
            session.cfg.dialect = "openai"
            assert not session.prefers_normalized_coordinates
            session.cfg.dialect = "deepseek"
            session.cfg.model = "group/other"
            assert not session.prefers_normalized_coordinates
            session.cfg.model = GROUP
            session.cfg.base_url = "http://localhost:9100/v1"
            assert not session.prefers_normalized_coordinates
            assert len(gateway.probes) == 1

    asyncio.run(run())


def test_shared_catalog_separate_efforts_no_group_prefill():
    async def run():
        gateway = Gateway()
        async with httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as http:
            base = UnifiedDualModeLLM(LLMConfig(model=GROUP), http_client=http)
            other = base.for_session("desktop")
            await asyncio.gather(base.detect_max_model_len(), _fast(other))
            assert await other.detect_max_model_len() == 65536
            await other.reflect_low_thinking(MESSAGES)
            assert await other.prefill_cache(MESSAGES) == 0.0
            assert len(gateway.probes) == 1
            assert [b.get("reasoning_effort") for b in gateway.calls] == ["none", "low"]
            assert all("chat_template_kwargs" not in b for b in gateway.calls)
            assert gateway.calls[1]["response_format"] == {"type": "json_object"}
            base.cfg.model = "group/unrelated"
            await _fast(other)
            assert "reasoning_effort" not in gateway.calls[-1]

    asyncio.run(run())


@pytest.mark.parametrize("catalog", [
    None,  # unreachable
    [{"id": GROUP}],  # vLLM hosting a model with the same id
    [{**CATALOG, "reasoning": False}],
    [{**CATALOG, "id": "other"}, {"id": GROUP}],
])
def test_unconfirmed_group_preserves_existing_templates_and_prefill(catalog):
    async def run():
        gateway = Gateway()
        gateway.catalog = catalog
        async with httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as http:
            llm = UnifiedDualModeLLM(LLMConfig(model=GROUP), http_client=http)
            await _fast(llm)
            await llm.reflect_low_thinking(MESSAGES)
            await llm.prefill_cache(MESSAGES)
            assert len(gateway.probes) == 1
            assert [b["chat_template_kwargs"]["enable_thinking"] for b in gateway.calls] == [False, True, False, True]
            assert all("reasoning_effort" not in b for b in gateway.calls)
            assert all(b["max_tokens"] == 1 for b in gateway.calls[-2:])

    asyncio.run(run())


def test_catalog_outage_recovers_after_shared_backoff():
    async def run():
        gateway = Gateway()
        gateway.catalog = None
        async with httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as http:
            llm = UnifiedDualModeLLM(LLMConfig(model=GROUP), http_client=http)
            await _fast(llm)
            gateway.catalog = [CATALOG]
            session = llm.for_session("next")
            await _fast(session)
            assert not session.prefers_normalized_coordinates
            assert len(gateway.probes) == 1
            llm._group_profile.retry_at = 0
            await _fast(session)
            assert llm.prefers_normalized_coordinates
            assert len(gateway.probes) == 2
            assert [b.get("reasoning_effort") for b in gateway.calls] == [None, None, "none"]

    asyncio.run(run())


def test_automatic_endpoint_fallback_never_carries_a_magpie_profile_to_vllm():
    async def run():
        gateway = Gateway()
        gateway.error = (503, "offline")

        async def handle(request):
            if request.url.host == "backup.local":
                gateway.catalog = [{"id": GROUP}]
            return await gateway(request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            cfg = LLMConfig(model=GROUP, fallback_base_url="http://backup.local")
            llm = UnifiedDualModeLLM(cfg, http_client=http)
            await _fast(llm)
            assert [b.get("reasoning_effort") for b in gateway.calls] == ["none", None]
            assert gateway.calls[-1]["chat_template_kwargs"]["enable_thinking"] is False
            assert not llm.prefers_normalized_coordinates
            assert len(gateway.probes) == 2

    asyncio.run(run())


@pytest.mark.parametrize("fast", [False, True])
def test_rejected_level_falls_back_once_without_disabling_the_other_level(fast):
    async def run():
        gateway = Gateway()
        gateway.error = (422, "unsupported reasoning_effort")
        async with httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as http:
            llm = UnifiedDualModeLLM(LLMConfig(model=GROUP, reflect_reasoning_effort="medium"), http_client=http)
            if fast:
                await _fast(llm)
            else:
                await llm.reflect_low_thinking(MESSAGES)
            await _fast(llm)
            await llm.reflect_low_thinking(MESSAGES)
            attempts = [b.get("reasoning_effort") for b in gateway.calls]
            assert attempts == (["none", None, None, "medium"] if fast else ["medium", None, "none", None])
            assert "chat_template_kwargs" in gateway.calls[1]
            gateway.error = (400, "invalid image")
            with pytest.raises(RuntimeError, match="invalid image"):
                await _fast(llm)
            assert len(gateway.calls) == 5

    asyncio.run(run())


def test_live_app_config_switch_rechecks_endpoint_same_port(tmp_path):
    from skydive_agent.agent.runtime import SkyDiveRuntime
    from skydive_agent.api.server import create_app
    from skydive_agent.api.skydive_session import SkydiveAppSession
    from skydive_agent.audio.asr import MockASR

    async def run():
        gateway = Gateway()
        async with httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as http:
            cfg = AppConfig(vad=VADConfig(backend="energy"))
            cfg.context.runs_dir = str(tmp_path)
            cfg.llm.model = GROUP
            llm = UnifiedDualModeLLM(cfg.llm, http_client=http)
            root = SkyDiveRuntime(cfg, llm=llm, asr=MockASR("test"))
            app = create_app(runtime=root)
            session = SkydiveAppSession(Mock(), root)
            app.state.sessions.register_app_session(session)
            try:
                await _fast(session.runtime.llm)
                gateway.catalog = [{"id": GROUP}]
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as api:
                    resp = await api.post("/v1/config", json={"url": "http://127.0.0.1:8000/other/v1"})
                    assert resp.status_code == 200
                await _fast(session.runtime.llm)
                assert gateway.probes == ["/v1/models", "/other/v1/models"]
                assert [b.get("reasoning_effort") for b in gateway.calls] == ["none", None]
            finally:
                await session.runtime.aclose()
                await root.aclose()

    asyncio.run(run())
