import pytest
from starlette.testclient import TestClient

from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.server import create_app
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig


class _EchoModel:
    last_ttft_ms = 0

    async def stream_fast_action(self, messages):
        yield "done\n"


@pytest.mark.parametrize("persistent_desktop_memory", [True, False])
def test_readonly_diagnostics_resolve_app_session_without_creating_api_duplicate(
    tmp_path, persistent_desktop_memory
):
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.context.runs_dir = str(tmp_path)
    cfg.context.persistent_desktop_memory = persistent_desktop_memory
    cfg.agent.proactive_screen_watch = False
    cfg.agent.reflect_mode = "off"

    app = create_app(runtime=SkyDiveRuntime(cfg, llm=_EchoModel(), asr=MockASR()))
    with TestClient(app) as client:
        with client.websocket_connect("/v1/session") as ws:
            ws.send_json({"type": "session.create", "data": {"mode": "dry-run"}})
            sessions = client.get("/v1/sessions").json()["sessions"]
            (sid,) = [s["session_id"] for s in sessions if s["kind"] == "app"]

            app_rt = app.state.sessions._app_sessions[sid].runtime
            app_rt.memory.append_user("app-only diagnostic turn")
            app_rt.history.log_user_input("app-only history entry", source="text")
            expected_turns = app_rt.memory.stats()["kept_turns"]
            assert expected_turns > 0

            ctx_resp = client.get("/v1/context", params={"session_id": sid})
            assert ctx_resp.status_code == 200
            assert ctx_resp.json()["kept_turns"] == expected_turns

            hist_resp = client.get("/v1/history", headers={"X-SkyDive-Session-Id": sid})
            assert hist_resp.status_code == 200
            assert "app-only history entry" in hist_resp.text

            health_resp = client.get("/health", params={"session_id": sid})
            assert health_resp.status_code == 200
            assert health_resp.json()["session_id"] == sid
            assert health_resp.json()["active_sessions"] == 2

            # No duplicate API session should have been allocated.
            listing = client.get("/v1/sessions").json()
            assert listing["count"] == 2
            same_id_entries = [s for s in listing["sessions"] if s["session_id"] == sid]
            assert len(same_id_entries) == 1
            assert same_id_entries[0]["kind"] == "app"

            # Ambiguous ID across both namespaces returns 409 on all read-only endpoints.
            app.state.sessions.get(sid)
            for path in ("/v1/context", "/v1/history", "/health"):
                r = client.get(path, params={"session_id": sid})
                assert r.status_code == 409
                assert r.json() == {"ok": False, "error": "ambiguous_session"}

            assert client.delete(f"/v1/sessions/{sid}").json()["deleted"] is True

        # After the app disconnects, querying its former ID returns 404 and does not recreate it.
        assert app.state.sessions.active_count() == 1
        for path in ("/v1/context", "/v1/history", "/health"):
            r = client.get(path, params={"session_id": sid})
            assert r.status_code == 404
            assert r.json() == {"ok": False, "error": "unknown_session"}
        assert app.state.sessions.active_count() == 1


def test_readonly_diagnostics_reject_unknown_and_invalid_sessions(tmp_path):
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.context.runs_dir = str(tmp_path)
    cfg.agent.proactive_screen_watch = False
    rt = SkyDiveRuntime(cfg, llm=_EchoModel(), asr=MockASR())
    app = create_app(runtime=rt)

    with TestClient(app) as client:
        for path in ("/v1/context", "/v1/history", "/health"):
            # Default session via omitted ID, explicit "default", and base session_id.
            assert client.get(path).status_code == 200
            assert client.get(path, params={"session_id": "default"}).status_code == 200
            assert client.get(path, headers={"X-SkyDive-Session-Id": rt.session_id}).status_code == 200

            # Unknown session returns 404 and allocates neither runtime nor disk directory.
            r_unknown = client.get(path, params={"session_id": "ghost_session"})
            assert r_unknown.status_code == 404
            assert r_unknown.json() == {"ok": False, "error": "unknown_session"}

            # Invalid session ID returns 400.
            r_invalid = client.get(path, params={"session_id": ".."})
            assert r_invalid.status_code == 400
            assert r_invalid.json() == {"ok": False, "error": "invalid_session"}

        assert app.state.sessions.active_count() == 1
        assert not (tmp_path / "ghost_session").exists()

        # Existing explicit API session still resolves normally.
        api_rt = app.state.sessions.get("alice")
        api_rt.memory.append_user("alice turn")
        api_rt.history.log_user_input("alice history", source="text")

        assert client.get("/v1/context", headers={"X-SkyDive-Session-Id": "alice"}).json()["kept_turns"] > 0
        assert "alice history" in client.get("/v1/history", params={"session_id": "alice"}).text
        h = client.get("/health", headers={"X-SkyDive-Session-Id": "alice"})
        assert h.status_code == 200
        assert h.json()["session_id"] == "alice"
        assert h.json()["active_sessions"] == 2
