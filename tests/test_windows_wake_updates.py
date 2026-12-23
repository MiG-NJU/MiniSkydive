import asyncio
import hashlib
import io
import json
import queue
from types import SimpleNamespace
import urllib.error
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from skydive_agent import windows_updates as updates
from skydive_agent.actions.executor import DryRunExecutor
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.skydive_session import SkydiveAppSession, MEDIA_HEADER
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig


def test_wake_word_opens_continuous_conversation(tmp_path):
    async def run():
        cfg = AppConfig(vad=VADConfig(backend="energy"))
        cfg.asr.mode = "local"
        cfg.context.runs_dir = str(tmp_path)
        cfg.context.persistent_desktop_memory = False
        cfg.agent.device_target = "windows"
        base = SkyDiveRuntime(cfg, asr=MockASR(), llm=object(), executor=DryRunExecutor())
        session = SkydiveAppSession(AsyncMock(), base)
        session._start_task = AsyncMock()
        async def send(event, **data):
            await session.handle_json(json.dumps({"type": event, "data": data}))

        await send("session.create", live=False)
        await send("live.standby")
        assert session.wake_standby and not session.live_on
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
        await speak("你 好 奶 龍。")
        assert session.live_on and not session.wake_standby
        session._start_task.assert_not_called()
        events = [json.loads(c.args[0]) for c in session.ws.send_text.await_args_list]
        assert any(e["type"] == "live.state" and e["data"].get("awakened") for e in events)
        await speak("打开计算器")
        session._start_task.assert_awaited_with("打开计算器", source="voice")
        await speak("下一首")
        session._start_task.assert_awaited_with("下一首", source="voice")
        await send("live.standby")
        await speak("下一首")
        assert session._start_task.await_count == 2
        await send("input.text.append", text="下一首")
        session._start_task.assert_awaited_with("下一首", source="text")
        assert session.wake_standby
        await speak("你好，奶龙！打开记事本。")
        session._start_task.assert_awaited_with("打开记事本。", source="voice")
        await speak("打开微信")
        session._start_task.assert_awaited_with("打开微信", source="voice")
        await send("live.standby")
        await send("live.start")
        await speak("打开画图")
        session._start_task.assert_awaited_with("打开画图", source="voice")
        await send("live.standby")
        await session._handle_global_esc(True)
        assert not session.wake_standby and not session.live_on
        await send("live.standby")
        session.runtime.cfg.asr.mode = "http"
        await session.notify_config_updated()
        assert not session.wake_standby and not session.live_on
        await send("live.standby")
        assert not session.wake_standby
        session.runtime.cfg.asr.mode = "local"
        session.runtime.cfg.llm.dialect = "openai_realtime"
        await send("live.standby")
        assert not session.wake_standby
        await session.runtime.aclose()
        await base.aclose()

    asyncio.run(run())


def test_standby_wake_packet_then_follow_up_and_cancel(tmp_path):
    async def run():
        cfg = AppConfig(vad=VADConfig(backend="energy"))
        cfg.context.runs_dir = str(tmp_path)
        cfg.context.persistent_desktop_memory = False
        cfg.agent.device_target = "windows"
        base = SkyDiveRuntime(cfg, asr=MockASR(), llm=object(), executor=DryRunExecutor())
        session = SkydiveAppSession(AsyncMock(), base)
        session._start_task = AsyncMock()
        session.runtime.vad = Mock()
        session.runtime.vad.feed.return_value = [
            SimpleNamespace(kind="speech_start", speech_prob=1.0),
            SimpleNamespace(kind="speech_partial", pcm=bytes(640)),
            SimpleNamespace(kind="speech_end", pcm=bytes(640), duration_ms=300),
        ]
        await session.handle_json('{"type":"live.standby","data":{}}')
        session.runtime.asr.transcribe = AsyncMock(side_effect=[
            SimpleNamespace(text=t, elapsed_ms=32) for t in ("你好奶龙", "打开画图")
        ])
        packet = MEDIA_HEADER.pack(2, 1.0, 1) + bytes(960)
        await session.handle_binary(packet)
        await session.handle_binary(packet)
        await asyncio.gather(*session._asr_tasks)
        assert session.live_on and not session.wake_standby
        session._start_task.assert_awaited_once_with("打开画图", source="voice")
        await session.handle_json('{"type":"live.standby","data":{}}')
        await session.handle_binary(packet)
        jobs = tuple(session._asr_tasks)
        await session.handle_json('{"type":"live.stop","data":{}}')
        await asyncio.gather(*jobs, return_exceptions=True)
        assert not session.live_on and not session.wake_standby and not session._asr_in_flight
        await session.runtime.aclose()
        await base.aclose()

    asyncio.run(run())


def test_orb_and_mic_are_independent_and_late_wake_is_ignored():
    from windows.miniskydive_win import MiniSkydiveWindowsClient

    client = object.__new__(MiniSkydiveWindowsClient)
    client.panel = Mock()
    client.ws_url = "ws://127.0.0.1:8790/v1/session"
    client.wake_word = True
    client._post_net = Mock()
    client._live_state_event = client.net_loop = None
    client.ui_queue = queue.Queue()
    client._mute_mic(standby=True)
    assert not client._mic_enabled
    client._receive_live_state({"on": False, "standby": True})
    assert client._mic_enabled and not client.live_on
    client._receive_live_state({"on": True, "awakened": True})
    assert client.live_on and not client.standby
    client._toggle_mic()
    client._post_net.assert_called_with("json", {"type": "live.standby", "data": {}})
    client._receive_live_state({"on": False, "standby": True})
    client._mute_mic()
    client._receive_live_state({"on": True, "awakened": True})
    client._receive_live_state({"on": False, "standby": True})
    assert not client._mic_enabled and not client.live_on
    client.ws_url = "ws://remote.example/v1/session"
    assert not client._can_standby()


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


@pytest.mark.parametrize("corrupt", [False, True])
def test_setup_download_and_integrity(monkeypatch, tmp_path, corrupt):
    data = b"example installer"
    digest = hashlib.sha256(data).hexdigest()
    sums = f"{digest}  {updates.SETUP}\n".encode()
    response = httpx.Response(200, content=data if not corrupt else b"X" * len(data))
    handler = Mock(side_effect=[httpx.Response(200, content=sums), response, httpx.Response(200, content=sums)])
    monkeypatch.setattr(updates, "_asset_client", lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    progress = []
    if corrupt:
        with pytest.raises(ValueError, match="checksum mismatch"):
            updates.download_setup("v9.0.0", tmp_path, progress.append)
        assert not list(tmp_path.iterdir())
        return
    path, actual = updates.download_setup("v9.0.0", tmp_path, progress.append)
    assert path.read_bytes() == data and actual == digest
    assert progress == ["下载中 100%", "正在校验…"]
    assert updates.download_setup("v9.0.0", tmp_path, progress.append) == (path, digest)
    assert handler.call_count == 3
    assert str(handler.call_args_list[1].args[0].url) == updates.RELEASES + "/download/v9.0.0/" + updates.SETUP
    with pytest.raises(ValueError):
        updates.download_setup("v0.1.0", tmp_path, progress.append)
    with pytest.raises(ValueError):
        updates._check_asset_url(httpx.Request("GET", "https://github.com.example/setup"))


def test_setup_resumes_after_disconnect(monkeypatch, tmp_path):
    monkeypatch.setattr(updates.time, "sleep", lambda seconds: None)
    digest = hashlib.sha256(b"abcde").hexdigest()
    sums = httpx.Response(200, content=f"{digest}  {updates.SETUP}\n".encode())
    first = httpx.Response(200, content=b"ab", headers={"Content-Length": "5"})
    second = httpx.Response(206, content=b"cde", headers={"Content-Range": "bytes 2-4/5"})
    handler = Mock(side_effect=[sums, first, second])
    monkeypatch.setattr(updates, "_asset_client", lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    path, _ = updates.download_setup("v9.0.0", tmp_path, lambda text: None)
    assert path.read_bytes() == b"abcde"
    assert handler.call_args.args[0].headers["Range"] == "bytes=2-"


@pytest.mark.parametrize("allowed", [False, True])
def test_install_waits_for_shutdown(monkeypatch, tmp_path, allowed):
    from windows import miniskydive_win as win

    path = tmp_path / "test.exe"
    path.write_bytes(b"installer")
    package = (path, hashlib.sha256(path.read_bytes()).hexdigest())
    client = object.__new__(win.MiniSkydiveWindowsClient)
    client.panel = Mock(saving=False, ready=True)
    client.panel.chat.active = False
    client.owns_backend = True
    client.session_id = "local"
    client.ws_url = "ws://127.0.0.1:8790/v1/session"
    client._can_update_in_place = Mock(return_value=True)
    client._request_owned_backend_shutdown = Mock(return_value=allowed)
    client._quit_app = Mock()
    from unittest.mock import MagicMock
    child = MagicMock()
    spawn = Mock(return_value=child)
    monkeypatch.setattr(win.subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    monkeypatch.setattr(win.subprocess, "Popen", spawn)
    client.panel.chat.active = True
    client._install_update(package)
    spawn.assert_not_called()
    client.panel.chat.active = False
    client._install_update(package)
    assert client._quit_app.called == allowed
    assert child.stdin.__enter__.return_value.write.called == allowed
    path.write_bytes(b"changed")
    client.owns_backend = True
    client._install_update(package)
    assert spawn.call_count == 1
