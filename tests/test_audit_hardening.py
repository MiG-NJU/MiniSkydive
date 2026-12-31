"""Regression tests for audit findings: framing, bind exposure, bounded bash, model integrity."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from skydive_agent import cli
from skydive_agent.actions.bash_tool import run_safe_bash
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api import security as api_security
from skydive_agent.api.server import create_app
from skydive_agent.audio.asr import LOCAL_ASR_PROFILES, ensure_local_asr_profile_model
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore

BRAIN = "http://127.0.0.1:8790"


class _NeverLLM:
    last_usage: dict = {}
    last_ttft_ms = 1.0

    async def stream_fast_action(self, messages):
        yield 'done "ok"\n'

    async def reflect_low_thinking(self, messages):
        raise RuntimeError("unexpected LLM call")

    async def aclose(self):
        return None


def _app(tmp_path):
    runs = tmp_path / "runs"
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.context.runs_dir = str(runs)
    cfg.agent.dry_run = True
    cfg.agent.allow_slow_bash = False
    rt = SkyDiveRuntime(
        cfg, llm=_NeverLLM(), asr=MockASR("x"),
        history=HistoryStore(runs, session_id="base-test"),
    )
    return create_app(runtime=rt), runs


@pytest.mark.parametrize("path", ["/console", "/phone"])
@pytest.mark.parametrize("extra_headers", [
    {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe"},
    {"Sec-Fetch-Dest": "iframe"},
    {"Sec-Fetch-Dest": "frame"},
])
def test_cross_site_framing_of_console_is_refused(tmp_path, path, extra_headers):
    app, _ = _app(tmp_path)
    with TestClient(app, base_url=BRAIN) as c:
        r = c.get(path, headers=extra_headers)
        assert r.status_code == 403


def test_console_has_anti_framing_headers_and_document_nav_still_works(tmp_path):
    app, _ = _app(tmp_path)
    with TestClient(app, base_url=BRAIN) as c:
        for hdrs in (
            {"Sec-Fetch-Site": "none", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"},
            {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"},
        ):
            r = c.get("/console", headers=hdrs)
            assert r.status_code == 200
            assert r.headers.get("x-frame-options", "").upper() == "DENY"
            assert "frame-ancestors 'none'" in r.headers.get("content-security-policy", "")
            assert r.headers.get("x-content-type-options") == "nosniff"


def test_cross_site_navigation_cannot_spawn_sessions_or_hit_non_ui_gets(tmp_path):
    app, runs = _app(tmp_path)
    nav = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
    with TestClient(app, base_url=BRAIN) as c:
        assert c.get("/health", headers=nav).status_code == 403
        assert c.get("/v1/history?session_id=evil-seed-2", headers=nav).status_code == 403
        assert c.get("/health?session_id=evil-seed-1", headers=nav).status_code == 403
        assert not (runs / "evil-seed-1").exists()
        assert c.get("/health").status_code == 200


def test_non_loopback_bind_requires_explicit_opt_in(tmp_path, monkeypatch):
    ensure = getattr(api_security, "ensure_safe_bind_host", None)
    assert callable(ensure), "ensure_safe_bind_host missing"
    ensure("127.0.0.1")
    with pytest.raises(ValueError):
        ensure("0.0.0.0")
    ensure("0.0.0.0", allow_remote=True)

    called = []
    monkeypatch.setattr("uvicorn.run", lambda *a, **kw: called.append((a, kw)))
    with pytest.raises(SystemExit):
        cli.main(["serve", "--config", str(Path("config.toml").resolve()), "--dry-run",
                  "--vad-backend", "energy", "--host", "0.0.0.0", "--port", "18791"])
    assert called == []

    cli.main(["serve", "--config", str(Path("config.toml").resolve()), "--dry-run",
              "--vad-backend", "energy", "--host", "127.0.0.1", "--port", "18791"])
    assert len(called) == 1


def test_run_safe_bash_bounds_returned_output_chars(tmp_path):
    script = tmp_path / "emit.py"
    script.write_text(
        "import sys; sys.stdout.write('x' * 200000); sys.stderr.write('y' * 50000); sys.stdout.flush(); sys.stderr.flush()",
        encoding="utf-8",
    )
    cmd = f'"{sys.executable}" "{script}"'
    res = asyncio.run(run_safe_bash(cmd, cwd=tmp_path, timeout_s=15.0, max_output_chars=4096))
    assert res.exit_code == 0 and not res.timed_out, res.format_text()
    assert len(res.stdout) <= 4096
    assert len(res.stderr) <= 4096


def test_run_safe_bash_timeout_terminates_child_process_tree(tmp_path):
    marker = tmp_path / "orphan-marker.txt"
    pids_file = tmp_path / "pids.json"
    child_py = tmp_path / "child.py"
    parent_py = tmp_path / "parent.py"
    child_py.write_text(
        "import sys, time\nfrom pathlib import Path\ntime.sleep(1.5)\nPath(sys.argv[1]).write_text('alive', encoding='utf-8')\n",
        encoding="utf-8",
    )
    parent_py.write_text(
        "import json, os, subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, sys.argv[1], sys.argv[2]])\n"
        "open(sys.argv[3], 'w').write(json.dumps([os.getpid(), p.pid]))\n"
        "time.sleep(10)\n",
        encoding="utf-8",
    )
    cmd = f'"{sys.executable}" "{parent_py}" "{child_py}" "{marker}" "{pids_file}"'
    try:
        res = asyncio.run(run_safe_bash(cmd, cwd=tmp_path, timeout_s=1.0))
        assert res.timed_out, f"expected timeout: {res.format_text()}"
        time.sleep(1.8)
        assert not marker.exists(), "child process survived shell timeout and kept executing"
    finally:
        if pids_file.exists():
            with suppress(Exception):
                for pid in json.loads(pids_file.read_text(encoding="utf-8")):
                    if sys.platform == "win32":
                        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, timeout=5)
                    else:
                        with suppress(ProcessLookupError):
                            os.kill(int(pid), 9)


def test_asr_download_rejects_hash_mismatch_and_falls_back(tmp_path, monkeypatch):
    good_tokens = b"GOOD_TOKENS\n"
    good_onnx = b"GOOD_PARAFORMER_MODEL"
    bad_onnx = b"TAMPERED_PARAFORMER_MODEL"
    expected = {
        "tokens.txt": hashlib.sha256(good_tokens).hexdigest(),
        "model.int8.onnx": hashlib.sha256(good_onnx).hexdigest(),
    }

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/good/tokens.txt":
                code, body = 200, good_tokens
            elif self.path == "/good/model.int8.onnx":
                code, body = 200, good_onnx
            elif self.path == "/bad/tokens.txt":
                code, body = 200, good_tokens
            elif self.path == "/bad/model.int8.onnx":
                code, body = 200, bad_onnx
            else:
                code, body = 404, b"not found"
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        port = srv.server_address[1]
        monkeypatch.setitem(LOCAL_ASR_PROFILES["paraformer-zh"], "mirrors", (f"http://127.0.0.1:{port}/bad", f"http://127.0.0.1:{port}/good"))
        monkeypatch.setitem(LOCAL_ASR_PROFILES["paraformer-zh"], "sha256", expected)
        monkeypatch.setattr("time.sleep", lambda _s: None)
        dest = tmp_path / "models" / "paraformer-zh"
        out = ensure_local_asr_profile_model("paraformer-zh", model_dir=dest)
        assert out == dest
        assert (dest / "tokens.txt").read_bytes() == good_tokens
        assert (dest / "model.int8.onnx").read_bytes() == good_onnx
        assert list(dest.glob(".*.part")) == []
    finally:
        srv.shutdown()
        srv.server_close()
