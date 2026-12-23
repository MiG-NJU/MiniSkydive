import asyncio
import io
import json
import time
import urllib.error
from unittest.mock import AsyncMock, Mock

import pytest

from skydive_agent import windows_updates as updates
from skydive_agent.actions.executor import DryRunExecutor
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.skydive_session import SkydiveAppSession
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig


def test_wake_word_gates_live_audio_only(tmp_path):
    async def run():
        cfg = AppConfig(vad=VADConfig(backend="energy"))
        cfg.asr.mode = "local"
        cfg.context.runs_dir = str(tmp_path)
        cfg.context.persistent_desktop_memory = False
        cfg.agent.device_target = "windows"
        base = SkyDiveRuntime(cfg, asr=MockASR(), llm=object(), executor=DryRunExecutor())
        session = SkydiveAppSession(AsyncMock(), base)
        session._start_task = AsyncMock()
        await session.handle_json(json.dumps({"type": "session.create", "data": {"wake_word": True, "live": True}}))
        session._spawn_partial_asr_job(b"", 0)
        assert session._partial_asr_task is None

        async def speak(text):
            session.runtime.asr = MockASR(text)
            session._spawn_asr_job(b"\x00\x00")
            await asyncio.gather(*session._asr_tasks)

        for noise in ("打开微信", "他说你好奶龙打开记事本", "你好，小龙", "不要打开微信"):
            await speak(noise)
        session._start_task.assert_not_called()
        assert "打开微信" not in str([json.loads(c.args[0]) for c in session.ws.send_text.await_args_list])
        await speak("你好，奶龙！打开记事本。")
        session._start_task.assert_awaited_once_with("打开记事本。", source="voice")
        await speak("你 好 奶 龍。")
        await speak("打开计算器")
        session._start_task.assert_awaited_with("打开计算器", source="voice")
        await speak("下一首")
        await speak("你好奶龙")
        session._wake_until = time.monotonic() - 1
        await speak("下一首")
        await speak("你好奶龙")
        await session.handle_json('{"type":"live.stop","data":{}}')
        await session.handle_json('{"type":"live.start","data":{}}')
        await speak("下一首")
        assert session._start_task.await_count == 2
        await session.handle_json('{"type":"input.text.append","data":{"text":"下一首"}}')
        session._start_task.assert_awaited_with("下一首", source="text")
        await session.handle_json('{"type":"client.state","data":{"wake_word":false}}')
        await speak("打开画图")
        session._start_task.assert_awaited_with("打开画图", source="voice")
        await session.runtime.aclose()
        await base.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("tag, expected", [("v0.2.0", None), ("v0.3.0", None), ("v0.10.0", "v0.10.0")])
def test_check_stable_release(monkeypatch, tag, expected):
    monkeypatch.setattr(updates, "__version__", "0.3.0")
    response = io.BytesIO(json.dumps({"tag_name": tag}).encode())
    monkeypatch.setattr(updates.urllib.request, "urlopen", Mock(return_value=response))
    assert updates.check_release() == expected


def test_update_rate_limit_and_untrusted_redirect(monkeypatch):
    def check(url):
        limited = urllib.error.HTTPError("https://api.github.com", 403, "limit", {}, None)
        response = io.BytesIO()
        response.geturl = lambda: url
        monkeypatch.setattr(updates.urllib.request, "urlopen", Mock(side_effect=[limited, response]))
        return updates.check_release()
    assert check(updates.RELEASES + "/tag/v9.0.0") == "v9.0.0"
    with pytest.raises(ValueError):
        check("https://invalid.example/tag/v9.0.0")
    with pytest.raises(ValueError):
        check(updates.RELEASES + "/tag/v9.0.0-beta")
