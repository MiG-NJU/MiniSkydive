"""Source launcher for the Windows companion. No microphone or GUI imports."""
from __future__ import annotations

import argparse
import ctypes
import http.client
import json
import os
import socket
import subprocess
import sys
import time
import tomllib
import uuid
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOST = "127.0.0.1"
STARTUP_TIMEOUT = 30.0
POLL_INTERVAL = 0.25


class LaunchError(Exception):
    pass


def python_executable(root: Path) -> Path:
    """Allow an explicitly selected development interpreter (e.g. Conda)."""
    override = os.environ.get("MINISKYDIVE_PYTHON", "").strip()
    return Path(override).expanduser().resolve() if override else root / ".venv/Scripts/python.exe"


def validate(root: Path) -> int:
    raw = os.environ.get("PORT_BRAIN", "8790").strip()
    if not (raw.isascii() and raw.isdecimal() and len(raw) <= 5 and 1 <= int(raw) <= 65535):
        raise LaunchError("PORT_BRAIN 必须是 1 到 65535 之间的整数。")
    if not python_executable(root).is_file():
        raise LaunchError(f"找不到 Python 解释器 {python_executable(root)}，请检查 MINISKYDIVE_PYTHON 或运行 windows\\install_windows.bat。")
    for name in ("config.toml", "windows/miniskydive_win.py"):
        if not (root / name).is_file():
            raise LaunchError(f"缺少 {name}，请检查项目文件并运行 windows\\install_windows.bat。")
    try:
        with (root / "config.toml").open("rb") as config:
            tomllib.load(config)
    except ValueError as exc:
        raise LaunchError("config.toml 格式错误，请检查 TOML 语法。") from exc
    return int(raw)


@contextmanager
def startup_lock(port: int):
    """Serialize the probe/start sequence, not the lifetime of the windows."""
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.ReleaseMutex.argtypes = kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateMutexW(None, False, f"Local\\MiniSkydive.Start.{port}")
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        # WAIT_ABANDONED also grants ownership. Always probe the port again.
        result = kernel.WaitForSingleObject(handle, 40000)
        if result not in (0, 0x80):
            raise LaunchError(f"等待端口 {port} 的其他启动任务失败，请稍后重试。")
        try:
            yield
        finally:
            kernel.ReleaseMutex(handle)
    finally:
        kernel.CloseHandle(handle)


def _health(conn: http.client.HTTPConnection) -> dict:
    conn.request("GET", "/health")
    response = conn.getresponse()
    if response.status != 200:
        return {}
    data = json.loads(response.read(1024 * 1024))
    return data if isinstance(data, dict) else {}


def probe(port: int, timeout: float = 0.8, *, check_free: bool = True) -> dict | None:
    """None means no listener. An unusable listener is NOT a free port."""
    # Windows may retry a refused TCP connect for longer than the HTTP timeout.
    # Try an exclusive bind first, releasing it before starting Uvicorn.
    if check_free and sys.platform == "win32":
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as check:
            check.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                check.bind((HOST, port))
            except OSError:
                pass
            else:
                return None
    conn = http.client.HTTPConnection(HOST, port, timeout=timeout)
    try:
        return _health(conn)
    except ConnectionRefusedError:
        return None
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        return {}
    finally:
        conn.close()


def compatible(data: dict) -> bool:
    return (
        data.get("device_target") == "windows"
        and data.get("executor") == "WindowsExecutor"
        and data.get("dry_run") is False
        and isinstance(data.get("session_id"), str) and bool(data["session_id"])
        and type(data.get("active_sessions")) is int and data["active_sessions"] >= 0
    )


def shutdown_owned(port: int, launch_id: str, session: str = "") -> int:
    """Verify identity on the same connection. Never follow redirects or force exit."""
    conn = http.client.HTTPConnection(HOST, port, timeout=1.2)
    try:
        if not launch_id or _health(conn).get("launch_id") != launch_id or conn.sock is None:
            return 0
        body = json.dumps({"launch_id": launch_id, "exclude_session": session})
        conn.request("POST", "/v1/shutdown", body, {"Content-Type": "application/json"})
        response = conn.getresponse()
        response.read(4096)
        return response.status
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        return 0
    finally:
        conn.close()


def spawn(root: Path, args: list[str], launch_id: str = "") -> subprocess.Popen:
    env = dict(os.environ, PYTHONUTF8="1", PYTHONUNBUFFERED="1")
    env.pop("MINISKYDIVE_LAUNCH_ID", None)
    if launch_id:
        env["MINISKYDIVE_LAUNCH_ID"] = launch_id
    python = str(python_executable(root))
    if os.environ.get("MINISKYDIVE_PYTHON"):
        # An editable install might still point at another checkout.
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(root / "src"), env.get("PYTHONPATH"))))
    # Optional isolated extras for an existing development interpreter.
    extras = root / ".windows-deps"
    if os.environ.get("MINISKYDIVE_PYTHON") and extras.is_dir():
        env["PYTHONPATH"] = os.pathsep.join((env["PYTHONPATH"], str(extras)))
    # Match multiprocessing.popen_spawn_win32: hold the actual worker handle,
    # not the venv redirector which can otherwise leave a child on timeout.
    if sys.platform == "win32" and sys.prefix != sys.base_prefix and os.path.samefile(python, sys.executable):
        env["__PYVENV_LAUNCHER__"] = python
        python = sys._base_executable
    return subprocess.Popen(
        [python, *args], cwd=root, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
    )


def note(root: Path, message: str, component: str = "launcher") -> None:
    # Raw runtime output can contain transcripts, API responses and actions.
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{os.getpid()}] {message}"
    try:
        with (root / "runs" / f"{component}.log").open("a", encoding="utf-8") as log:
            print(line, file=log)
    except OSError:
        print("无法写入 runs 日志，请检查目录权限。", file=sys.stderr)
    if component == "launcher":
        print(message, flush=True)


def ready(port: int, proc: subprocess.Popen, launch_id: str) -> None:
    deadline = time.monotonic() + STARTUP_TIMEOUT
    while (remaining := deadline - time.monotonic()) > 0:
        if proc.poll() is not None:
            raise LaunchError(f"后端提前退出，退出码 {proc.returncode}。请检查依赖、配置和端口 {port}。")
        # Avoid briefly binding the port while the worker is about to bind it.
        data = probe(port, min(remaining, POLL_INTERVAL), check_free=False)
        if data and data.get("launch_id") != launch_id:
            raise LaunchError(f"端口 {port} 已被其他服务接管，已取消启动。")
        if data and compatible(data) and proc.poll() is None:
            return
        time.sleep(max(0, min(POLL_INTERVAL, deadline - time.monotonic())))
    raise LaunchError(f"后端在 {STARTUP_TIMEOUT:g} 秒内未就绪，请检查 runs/brain.log。")


def cleanup(root: Path, port: int, proc: subprocess.Popen, launch_id: str, *, starting: bool) -> None:
    if proc.poll() is None:
        data = probe(port)
        if data is None and starting and proc.poll() is None:
            # No listener was published. Terminate only the child we just created.
            proc.terminate()
        elif data and data.get("launch_id") == launch_id:
            status = shutdown_owned(port, launch_id)
            if status == 409:
                note(root, f"端口 {port} 仍有其他会话或实例已变更，保留服务。")
                return
            if status != 200:
                note(root, f"端口 {port} 未确认关闭，保留服务。")
                return
        else:
            note(root, f"端口 {port} 无法确认后端归属，不执行强制关闭。")
            return
    try:
        code = proc.wait(timeout=5)
        note(root, f"port={port} pid={proc.pid} exit={code}", "brain")
    except subprocess.TimeoutExpired:
        note(root, f"后端 PID {proc.pid} 仍在退出，请检查 runs/brain.log。")


def launch(root: Path, port: int, *, live: bool = False, paused: bool = False) -> int:
    brain = None
    client = None
    launch_id = ""
    started = False
    try:
        with startup_lock(port):
            data = probe(port)
            if data is not None and not compatible(data):
                time.sleep(POLL_INTERVAL)
                data = probe(port)
            if data is None:
                launch_id = uuid.uuid4().hex
                note(root, f"正在启动本地后端 {HOST}:{port} …")
                brain = spawn(root, [
                    "-m", "skydive_agent.cli", "serve", "--config", "config.toml",
                    "--target", "windows", "--live", "--host", HOST, "--port", str(port),
                ], launch_id)
                note(root, f"port={port} pid={brain.pid} starting", "brain")
                ready(port, brain, launch_id)
                started = True
                note(root, f"port={port} pid={brain.pid} ready", "brain")
            elif compatible(data):
                note(root, f"复用端口 {port} 上的 Windows 后端。")
            else:
                raise LaunchError(f"端口 {port} 的服务无响应或模式不兼容。可修改 PORT_BRAIN 后重试。")

            args = [str(root / "windows/miniskydive_win.py"), "--url", f"ws://{HOST}:{port}/v1/session"]
            if live or paused:
                args.append("--live" if live else "--paused")
            if brain is not None:
                args += ["--owns-backend", "--backend-id", launch_id]
            client = spawn(root, args)
            note(root, f"port={port} pid={client.pid} owns_backend={bool(brain)}", "client")
            note(root, f"已启动 Windows 客户端（PID {client.pid}）。")

        code = client.wait()
        note(root, f"port={port} pid={client.pid} exit={code}", "client")
        if code:
            note(root, f"客户端异常退出，退出码 {code}。请检查 runs/client.log 和终端错误。")
        return code
    finally:
        if brain is not None:
            if client is None or client.poll() not in (0, None):
                cleanup(root, port, brain, launch_id, starting=not started)
            elif client.returncode == 0:
                # Normal Quit handles exclude_session, shared sessions and admin handoff.
                try:
                    code = brain.wait(timeout=2)
                    note(root, f"port={port} pid={brain.pid} exit={code}", "brain")
                except subprocess.TimeoutExpired:
                    note(root, f"后端 PID {brain.pid} 仍在运行，保留共享会话或管理员接管。")


def main() -> int:
    parser = argparse.ArgumentParser(description="MiniSkydive Windows launcher")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="Start listening with continuous screen updates")
    mode.add_argument("--paused", action="store_true", help="Start muted, including wake-word detection")
    args = parser.parse_args()
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        (ROOT / "runs").mkdir(exist_ok=True)
        return launch(ROOT, validate(ROOT), live=args.live, paused=args.paused)
    except (LaunchError, OSError) as exc:
        note(ROOT, f"启动失败：{exc}（日志目录 {ROOT / 'runs'}）")
        return 1
    except KeyboardInterrupt:
        note(ROOT, "已中断启动器。正在使用的客户端和后端将自行管理退出。")
        return 130


if __name__ == "__main__":
    sys.exit(main())
