"""Source launcher tests. No real Windows client, devices or remote model."""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import sysconfig
import threading
import venv
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock

import pytest

from windows import launch_windows as launcher

HEALTH = {
    "device_target": "windows",
    "executor": "WindowsExecutor",
    "dry_run": False,
    "session_id": "desktop",
    "active_sessions": 1,
    "launch_id": "mine",
}


@pytest.fixture
def service():
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def reply(self, status, content):
            self.send_response(status)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self):
            assert self.path == "/health"
            self.reply(self.server.code, self.server.payload)

        def do_POST(self):
            assert self.path == "/v1/shutdown"
            self.server.requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.reply(self.server.shutdown_status, b"{}")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.payload = json.dumps(HEALTH).encode()
        server.code = 200
        server.shutdown_status = 200
        server.requests = []
        worker = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


@pytest.mark.parametrize("value", ["0", "-1", "65536", "3.5", "x", "8790 & echo bad"])
def test_invalid_port(tmp_path, monkeypatch, value):
    monkeypatch.setenv("PORT_BRAIN", value)
    with pytest.raises(launcher.LaunchError, match="PORT_BRAIN"):
        launcher.validate(tmp_path)


def test_preflight(tmp_path, monkeypatch):
    monkeypatch.delenv("PORT_BRAIN", raising=False)
    with pytest.raises(launcher.LaunchError, match="install_windows"):
        launcher.validate(tmp_path)
    for name in [".venv/Scripts/python.exe", "windows/miniskydive_win.py", "config.toml"]:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    assert launcher.validate(tmp_path) == 8790
    (tmp_path / "config.toml").write_text("[invalid")
    with pytest.raises(launcher.LaunchError, match="TOML"):
        launcher.validate(tmp_path)


@pytest.mark.parametrize("patch", [
    {"device_target": "android"}, {"executor": "DryRunExecutor"}, {"dry_run": True},
    {"session_id": ""}, {"active_sessions": True},
])
def test_incompatible_service(patch):
    assert not launcher.compatible({**HEALTH, **patch})


def test_shutdown_requires_same_instance_and_respects_409(service):
    port = service.server_port
    assert launcher.shutdown_owned(port, "replaced") == 0
    assert not service.requests
    service.shutdown_status = 409
    assert launcher.shutdown_owned(port, "mine", "s1") == 409
    assert service.requests == [{"launch_id": "mine", "exclude_session": "s1"}]


def test_client_shutdown_only_when_owned(service):
    from windows.miniskydive_win import MiniSkydiveWindowsClient

    client = object.__new__(MiniSkydiveWindowsClient)
    client.ws_url = f"ws://127.0.0.1:{service.server_port}/v1/session"
    client.session_id = "s2"
    client.backend_id = "mine"
    client.owns_backend = False
    assert not client._request_owned_backend_shutdown()
    client.owns_backend = True
    assert client._request_owned_backend_shutdown()
    service.payload = json.dumps({**HEALTH, "launch_id": "another"}).encode()
    assert not client._request_owned_backend_shutdown()
    assert service.requests == [{"launch_id": "mine", "exclude_session": "s2"}]


def test_early_exit_and_port_race(service):
    proc = Mock(returncode=17)
    proc.poll.return_value = 17
    with pytest.raises(launcher.LaunchError, match="17"):
        launcher.ready(service.server_port, proc, "mine")
    proc.poll.return_value = None
    with pytest.raises(launcher.LaunchError, match="接管"):
        launcher.ready(service.server_port, proc, "not-mine")


def test_timeout_recovers_only_unpublished_worker(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "STARTUP_TIMEOUT", 0.03)
    monkeypatch.setattr(launcher, "probe", lambda *args, **kwargs: None)
    proc = Mock(pid=123)
    proc.poll.return_value = None
    (tmp_path / "runs").mkdir()
    with pytest.raises(launcher.LaunchError, match="未就绪"):
        launcher.ready(1234, proc, "mine")
    launcher.cleanup(tmp_path, 1234, proc, "mine", starting=True)
    proc.terminate.assert_called_once()
    proc.reset_mock()
    launcher.cleanup(tmp_path, 1234, proc, "mine", starting=False)
    proc.terminate.assert_not_called()


def test_preserve_replacement_and_shared_backend(tmp_path, service):
    (tmp_path / "runs").mkdir()
    proc = Mock(pid=123)
    proc.poll.return_value = None
    launcher.cleanup(tmp_path, service.server_port, proc, "old", starting=False)
    assert not service.requests
    service.shutdown_status = 409
    launcher.cleanup(tmp_path, service.server_port, proc, "mine", starting=False)
    assert len(service.requests) == 1
    proc.terminate.assert_not_called()


def test_wait_for_slow_worker(monkeypatch):
    clock = Mock()
    clock.monotonic.side_effect = lambda: clock.elapsed
    clock.elapsed = 0

    def advance(seconds):
        clock.elapsed += seconds

    clock.sleep.side_effect = advance
    monkeypatch.setattr(launcher, "time", clock)
    monkeypatch.setattr(launcher, "probe", lambda *a, **kw: HEALTH if clock.elapsed >= 5 else None)
    proc = Mock()
    proc.poll.return_value = None
    launcher.ready(1234, proc, "mine")
    assert clock.elapsed == 5


def test_server_rejects_mismatched_instance(tmp_path):
    from starlette.testclient import TestClient
    from skydive_agent.api.server import create_app
    from skydive_agent.config import AppConfig

    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path)
    cfg.vad.backend = "energy"
    cfg.asr.mode = "mock"
    app = create_app(cfg)
    app.state.launch_id = "new"
    app.state.shutdown_hook = Mock()
    with TestClient(app) as client:
        assert client.get("/health").json()["launch_id"] == "new"
        response = client.post("/v1/shutdown", json={"launch_id": "old"})
        assert response.status_code == 409
        assert response.json()["reason"] == "different_instance"
        app.state.shutdown_hook.assert_not_called()


windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows launcher")


@windows_only
@pytest.mark.parametrize("payload", [b"<html>Not MiniSkydive</html>", b'{"status":"ok"}'])
def test_port_conflict_no_child(tmp_path, service, monkeypatch, payload):
    service.payload = payload
    spawn = Mock()
    monkeypatch.setattr(launcher, "spawn", spawn)
    with pytest.raises(launcher.LaunchError, match="PORT_BRAIN"):
        launcher.launch(tmp_path, service.server_port)
    spawn.assert_not_called()
    assert not service.requests


@windows_only
def test_client_creation_error_requests_shutdown(tmp_path, service, monkeypatch):
    (tmp_path / "runs").mkdir()
    proc = Mock(pid=123)
    proc.poll.return_value = None
    monkeypatch.setattr(launcher, "spawn", Mock(side_effect=[proc, OSError("client unavailable")]))
    monkeypatch.setattr(launcher.uuid, "uuid4", lambda: Mock(hex="mine"))
    monkeypatch.setattr(launcher, "probe", Mock(side_effect=[None, HEALTH, HEALTH]))
    with pytest.raises(OSError, match="client unavailable"):
        launcher.launch(tmp_path, service.server_port)
    assert service.requests == [{"launch_id": "mine", "exclude_session": ""}]


@windows_only
@pytest.mark.parametrize("crash", [False, True])
def test_batch_real_backend_fake_client(tmp_path, crash):
    """Run BAT, launcher, CLI and Uvicorn on a private port. Never import the live UI."""
    root = tmp_path / "测试 project"
    scripts = root / "windows"
    scripts.mkdir(parents=True)
    for name in ("launch_windows.py", "start_windows.bat"):
        shutil.copyfile(launcher.ROOT / "windows" / name, scripts / name)
    venv.EnvBuilder(with_pip=False).create(root / ".venv")
    (root / "config.toml").write_text(
        '[vad]\nbackend="energy"\n[asr]\nmode="mock"\n'
        '[agent]\nauto_capture_screen=false\nproactive_screen_watch=false\n'
    )
    (scripts / "miniskydive_win.py").write_text("""
import os, sys, time
from pathlib import Path
from launch_windows import shutdown_owned
port = int(os.environ['PORT_BRAIN'])
assert sys.argv[1:3] == ['--url', f'ws://127.0.0.1:{port}/v1/session']
assert [arg for arg in sys.argv if arg in ('--live','--paused')] == ([os.environ['TEST_MIC_ARG']] if os.environ['TEST_MIC_ARG'] else [])
if '--owns-backend' in sys.argv:
    instance = sys.argv[sys.argv.index('--backend-id')+1]
    Path('owner').write_text(instance)
    if os.environ['TEST_CRASH'] == '1':
        sys.exit(23)
    deadline = time.monotonic()+12
    while not Path('reused').exists() and time.monotonic()<deadline:
        time.sleep(0.05)
    assert shutdown_owned(port, instance) == 200
else:
    assert '--backend-id' not in sys.argv
    Path('reused').touch()
""")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = dict(os.environ, PORT_BRAIN=str(port), TEST_CRASH=str(int(crash)),
               SKYDIVE_ASR_MODE="mock", PYTHONUTF8="1",
               PYTHONPATH=os.pathsep.join([str(launcher.ROOT / "src"), sysconfig.get_path("purelib")]))
    jobs = [subprocess.Popen(
        ["cmd.exe", "/d", "/c", r"windows\start_windows.bat", *([mode] if mode else [])],
        cwd=root, env=dict(env, TEST_MIC_ARG=mode),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW,
    ) for mode in (["--paused"] if crash else ["", "--live"])]
    try:
        for job in jobs:
            output = job.communicate(timeout=50)[0].decode("utf-8", errors="replace")
            assert job.returncode == (23 if crash else 0), output
        assert (root / "owner").is_file()
        assert (root / "reused").exists() == (not crash)
        assert not (root / "Starting").exists() and not (root / "Launching").exists()
        assert (root / "runs/brain.log").read_text().count(" starting") == 1
        assert launcher.probe(port) is None
    finally:
        if (root / "owner").is_file():
            launcher.shutdown_owned(port, (root / "owner").read_text())
