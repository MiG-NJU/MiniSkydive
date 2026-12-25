"""Helpers for the bundled Windows MCP servers. Never import vision wheels into the main app."""
import json
from pathlib import Path
import sys
import subprocess
import tempfile

PACKAGES = {
    "ocr": ("rapidocr-onnxruntime==1.4.4", "opencv-python==4.11.0.86",
            "numpy==1.26.4", "onnxruntime==1.22.1"),
    "hands": ("mediapipe==0.10.21", "opencv-contrib-python==4.11.0.86", "numpy==1.26.4"),
}


def package_dir(feature):
    return Path(sys.prefix) / "skills" / feature


def _complete(feature, folder):
    return all((folder / dep.split("==")[0].replace("-", "_") / "__init__.py").exists()
               for dep in PACKAGES[feature] if not dep.startswith("opencv")) and (folder / "cv2").is_dir()


def installed(feature):
    return _complete(feature, package_dir(feature))


def install(feature):
    """Install only a fixed built-in profile, in an isolated target, never from plugin metadata."""
    if installed(feature):
        return
    target = package_dir(feature)
    target.parent.mkdir(parents=True, exist_ok=True)
    uv = Path(sys.prefix).parent / "runtime/uv.exe"
    if uv.is_file():
        cmd = [str(uv), "pip", "install", "--python", sys.executable]
    else:
        cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check"]
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        staged = Path(tmp) / "packages"
        subprocess.run([*cmd, "--only-binary=:all:", "--target", str(staged), *PACKAGES[feature]],
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600, check=True)
        if not _complete(feature, staged):
            raise RuntimeError("Incomplete skill component")
        if installed(feature):
            return
        # Recover an incomplete install without discarding it before replacement succeeds.
        previous = Path(tmp) / "previous"
        if target.exists():
            target.rename(previous)
        try:
            staged.rename(target)
        except OSError:
            if previous.exists() and not target.exists():
                previous.rename(target)
            raise


def use_packages(feature):
    if not installed(feature):
        raise InputError("缺少视觉组件，请在设置中停用后重新启用此技能。")
    sys.path.insert(0, str(package_dir(feature)))


class InputError(Exception):
    """Only static, non-sensitive messages may be returned to the host."""


def serve(name, handler, screen=False):
    fields = ["query", "jpeg"] if screen else ["query"]
    schema = {"type": "object", "properties": {k: {"type": "string"} for k in fields},
              "required": fields, "additionalProperties": False}
    for raw in sys.stdin.buffer:
        msg = json.loads(raw)
        if "id" not in msg:
            continue
        reply = {"jsonrpc": "2.0", "id": msg["id"]}
        method = msg["method"]
        if method == "initialize":
            result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                      "serverInfo": {"name": name, "version": "1.0"}}
        elif method == "tools/list":
            result = {"tools": [{"name": name, "inputSchema": schema}]}
        elif method == "ping":
            result = {}
        elif method == "tools/call" and msg["params"].get("name") == name:
            try:
                value = handler(**msg["params"]["arguments"])
                text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
                result = {"content": [{"type": "text", "text": text}]}
                if isinstance(value, dict):
                    result["structuredContent"] = value
            except InputError as exc:
                result = {"content": [{"type": "text", "text": str(exc)}], "isError": True}
            except Exception:
                result = {"content": [{"type": "text", "text": "操作失败，请检查组件、设备和权限。"}], "isError": True}
        else:
            reply["error"] = {"code": -32601, "message": "Unknown method"}
            print(json.dumps(reply), flush=True)
            continue
        print(json.dumps(dict(reply, result=result)), flush=True)
