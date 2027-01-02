"""CLI entrypoint for skydive-agent (`serve` | `asr-serve` | `mic` | `smoke` | `doctor`)."""
from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import sys

from .config import load_config


def _make_synthetic_screen(label: str = "Desktop Ready") -> bytes:
    from PIL import Image, ImageDraw

    im = Image.new("RGB", (896, 560), (245, 247, 250))
    draw = ImageDraw.Draw(im)
    draw.rectangle([20, 20, 876, 80], fill=(35, 42, 56))
    draw.text((40, 42), f"Skydive-Agent Test Screen: {label}", fill=(255, 255, 255))
    draw.rectangle([60, 140, 420, 210], outline=(40, 120, 240), width=3, fill=(255, 255, 255))
    draw.text((80, 165), "Search Box (x=240, y=175)", fill=(30, 30, 30))
    draw.rectangle([450, 140, 620, 210], fill=(40, 120, 240))
    draw.text((495, 165), "Search Button", fill=(255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=70)
    return buf.getvalue()


def _run_doctor(args: argparse.Namespace) -> int:
    """Print local setup diagnostics for Windows / Linux / macOS / Android targets."""
    from pathlib import Path as _Path

    from .actions.executor import check_platform_permissions, normalize_device_target
    from .audio.asr import resolve_sensevoice_dir
    from .audio.vad import make_vad

    cfg_arg = args.config if (args.config != "config.toml" or _Path(args.config).is_file()) else None
    cfg = load_config(cfg_arg)
    if getattr(args, "target", None):
        cfg.agent.device_target = "android" if args.target == "phone" else args.target
    resolved = normalize_device_target(cfg.agent.device_target)

    warnings: list[str] = []
    errors: list[str] = []

    try:
        perms = check_platform_permissions(target=resolved, adb_serial=cfg.agent.adb_serial, adb_path=cfg.agent.adb_path)
    except Exception as exc:
        perms = {}
        errors.append(f"platform check failed: {exc}")

    report: dict[str, object] = {
        "platform": sys.platform,
        "python": sys.version.split()[0],
        "target": {"configured": cfg.agent.device_target, "resolved": resolved},
        "permissions": perms,
    }

    for key in ("screen_recording", "accessibility"):
        if not perms.get(key):
            errors.append(f"{key} unavailable for target '{resolved}'")

    try:
        vad = make_vad(cfg.vad)
        active_vad = str(getattr(vad, "backend_name", "unknown"))
        report["vad"] = {"requested": cfg.vad.backend, "active": active_vad}
        if cfg.vad.backend.strip().lower() == "silero" and active_vad != "silero":
            warnings.append("silero VAD unavailable -> falling back to energy VAD; run: pip install --no-deps silero-vad")
    except Exception as exc:
        report["vad"] = {"requested": cfg.vad.backend, "active": "error", "error": str(exc)}
        warnings.append(f"VAD unavailable: {exc}")

    asr_mode = cfg.asr.mode.strip().lower()
    if asr_mode == "local":
        try:
            model_dir = resolve_sensevoice_dir(cfg.asr.local_model_dir)
            ready = (model_dir / "model.int8.onnx").is_file() and (model_dir / "tokens.txt").is_file()
            report["asr"] = {"mode": asr_mode, "dir": str(model_dir), "model_ready": ready}
            if not ready:
                warnings.append(f"SenseVoice model not downloaded yet ({model_dir}); it is fetched on first run (~230 MB)")
        except Exception as exc:
            report["asr"] = {"mode": asr_mode, "error": str(exc)}
            warnings.append(f"local ASR unavailable: {exc}")
    else:
        report["asr"] = {"mode": asr_mode, "endpoint": cfg.asr.endpoint}

    has_key = bool(cfg.llm.api_key())
    report["llm"] = {
        "dialect": cfg.llm.dialect,
        "base_url": cfg.llm.base_url,
        "model": cfg.llm.model,
        "api_key_set": has_key,
    }
    if not has_key:
        warnings.append(f"no LLM API key configured (env {cfg.llm.api_key_env} or POST /v1/config)")

    try:
        import sounddevice as sd

        dev = sd.query_devices(kind="input")
        report["microphone"] = {"name": dev.get("name", ""), "default_samplerate": dev.get("default_samplerate")}
    except Exception as exc:
        report["microphone"] = {"error": str(exc)}
        warnings.append("no usable microphone input device (voice input disabled; typing still works)")

    if sys.platform == "win32" and resolved == "windows":
        try:
            from .actions.windows_executor import is_windows_admin_or_high_integrity

            elevated = bool(is_windows_admin_or_high_integrity())
        except Exception:
            elevated = False
        report["windows"] = {"elevated": elevated}
        if not elevated:
            warnings.append(
                "normal privileges: clicks into elevated (Administrator) windows are blocked by UIPI (use 'Restart as admin')"
            )

    if sys.platform.startswith("linux") and resolved == "linux":
        session_type = str(perms.get("session_type") or "")
        input_backend = str(perms.get("input_backend") or "none")
        capture_backend = str(perms.get("capture_backend") or "")
        report["linux"] = {"session_type": session_type, "capture_backend": capture_backend, "input_backend": input_backend}
        if input_backend == "none":
            errors.append("no Linux input backend: install xdotool (X11) or ydotool (Wayland)")
        if session_type == "wayland":
            warnings.append("Wayland session: if clicks/text do not land, install ydotool and wtype (and wl-clipboard)")
        if capture_backend == "pil_imagegrab":
            warnings.append("no mss/grim/scrot screenshot backend found; capture may fail or be slow on Wayland")

    report["warnings"] = warnings
    report["errors"] = errors
    report["ok"] = not errors

    if getattr(args, "json", False):
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print("MiniSkydive doctor")
        print(f"  platform   : {sys.platform} (Python {sys.version.split()[0]})")
        print(f"  target     : {resolved} (configured: {cfg.agent.device_target})")
        if perms:
            w = perms.get("logical_width")
            h = perms.get("logical_height")
            dims = f" ({int(w)}x{int(h)})" if isinstance(w, (int, float)) and isinstance(h, (int, float)) else ""
            print(f"  permissions: screen={bool(perms.get('screen_recording'))} input={bool(perms.get('accessibility'))}{dims}")
            for extra in ("session_type", "capture_backend", "input_backend", "devices", "win32_error"):
                if perms.get(extra) not in (None, "", [], {}):
                    val = perms.get(extra)
                    if isinstance(val, list):
                        val = f"{len(val)} device(s)"
                    print(f"               {extra}={val}")
        vad_info = report["vad"]
        print(f"  vad        : {vad_info.get('active')} (requested: {vad_info.get('requested')})")
        asr_info = report["asr"]
        if asr_info.get("mode") == "local":
            print(f"  asr        : local (dir={asr_info.get('dir')}, model_ready={asr_info.get('model_ready')})")
        else:
            print(f"  asr        : {asr_info.get('mode')} (endpoint={asr_info.get('endpoint', '')})")
        print(f"  llm        : {cfg.llm.dialect} {cfg.llm.base_url} model={cfg.llm.model} api_key={'set' if has_key else 'missing'}")
        mic_info = report["microphone"]
        if "error" in mic_info:
            print(f"  microphone : unavailable ({mic_info['error']})")
        else:
            print(f"  microphone : {mic_info.get('name')} (default {mic_info.get('default_samplerate')} Hz)")
        if "windows" in report:
            print(f"  windows    : elevated={report['windows']['elevated']}")
        for warning in warnings:
            print(f"  [WARN] {warning}")
        for error in errors:
            print(f"  [FAIL] {error}")
        print(f"  result     : {'OK' if not errors else 'FAILED'}")

    return 0 if not errors else 1


def main(argv: list[str] | None = None) -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = argparse.ArgumentParser(prog="skydive-agent", description="Skydive-Agent 7x24 local streaming agent")
    sub = parser.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="Start the 7x24 HTTP + WebSocket server")
    s.add_argument("--config", default="config.toml")
    s.add_argument("--host")
    s.add_argument("--port", type=int)
    s.add_argument("--dialect", choices=["qwen4", "deepseek", "kimi", "openai", "openai_realtime", "gemini", "gemini_live"])
    s.add_argument("--llm-base-url")
    s.add_argument("--model")
    s.add_argument("--vad-backend", choices=["auto", "silero", "energy"])
    s.add_argument("--asr-mode", choices=["local", "auto", "ws", "http", "mock"])
    s.add_argument("--asr-endpoint")
    s.add_argument("--dry-run", action="store_true", help="Force dry-run executor")
    s.add_argument("--live", action="store_true", help="Force real device executor (macOS / Windows / Android)")
    s.add_argument(
        "--target",
        choices=["auto", "macos", "windows", "linux", "android", "phone"],
        help="Control target device: auto (host OS), macos, windows, linux, or android/phone (ADB)",
    )
    s.add_argument("--adb-serial", help="Specific Android ADB serial (e.g. emulator-5554 or 192.168.1.20:5555)")

    a = sub.add_parser("asr-serve", help="Start Qwen3-ASR-1.7B HTTP + WS streaming ASR server")
    a.add_argument("--host", default="127.0.0.1")
    a.add_argument("--port", type=int, default=8001)
    a.add_argument("--backend", choices=["qwen3-asr", "faster-whisper", "funasr", "mock"], default="qwen3-asr")
    a.add_argument("--model", default="Qwen/Qwen3-ASR-1.7B")
    a.add_argument("--device", default="auto")
    a.add_argument("--language", default="zh")

    m = sub.add_parser("mic", help="Stream local microphone or WAV to Skydive-Agent WS")
    m.add_argument("--url", default="ws://127.0.0.1:8790/v1/stream")
    m.add_argument("--wav")
    m.add_argument("--device")
    m.add_argument("--fast", action="store_true")
    m.add_argument("--list-devices", action="store_true")

    sm = sub.add_parser("smoke", help="Run a live end-to-end smoke test against the configured OpenAI-compatible Vision LLM server")
    sm.add_argument("--config", default="config.toml")
    sm.add_argument("--text", default="Click the Search Box and type hello world")
    sm.add_argument("--max-steps", type=int, default=2)

    d = sub.add_parser("doctor", help="Check capture/input permissions, VAD/ASR models, microphone and LLM config")
    d.add_argument("--config", default="config.toml")
    d.add_argument(
        "--target",
        choices=["auto", "macos", "windows", "linux", "android", "phone"],
        help="Check a specific control target instead of config.toml",
    )
    d.add_argument("--json", action="store_true", help="Print the full report as JSON")

    args = parser.parse_args(argv)

    if args.cmd == "serve":
        from pathlib import Path

        print(
            f"[MiniSkydive] Booting local runtime (pid={os.getpid()}, python={sys.version.split()[0]}, platform={sys.platform})...",
            flush=True,
        )
        import uvicorn

        from .api.server import create_app

        cfg_arg = args.config if (args.config != "config.toml" or Path(args.config).is_file()) else None
        cfg = load_config(cfg_arg)
        if args.host:
            cfg.server.host = args.host
            cfg.env_overrides.pop("server.host", None)
        if args.port:
            cfg.server.port = args.port
            cfg.env_overrides.pop("server.port", None)
        if args.dialect:
            cfg.llm.dialect = args.dialect
            cfg.env_overrides.pop("llm.dialect", None)
        if args.llm_base_url:
            cfg.llm.base_url = args.llm_base_url.rstrip("/")
            cfg.env_overrides.pop("llm.base_url", None)
        if args.model:
            cfg.llm.model = args.model
            cfg.env_overrides.pop("llm.model", None)
        if args.vad_backend:
            cfg.vad.backend = args.vad_backend
            cfg.env_overrides.pop("vad.backend", None)
        if args.asr_mode:
            cfg.asr.mode = args.asr_mode
            cfg.env_overrides.pop("asr.mode", None)
        if args.asr_endpoint:
            cfg.asr.endpoint = args.asr_endpoint
            cfg.env_overrides.pop("asr.endpoint", None)
        if args.dry_run:
            cfg.agent.dry_run = True
            cfg.env_overrides.pop("agent.dry_run", None)
        elif args.live:
            cfg.agent.dry_run = False
            cfg.env_overrides.pop("agent.dry_run", None)
        if args.target:
            cfg.agent.device_target = "android" if args.target == "phone" else args.target
            cfg.env_overrides.pop("agent.device_target", None)
        if args.adb_serial:
            cfg.agent.adb_serial = args.adb_serial
            cfg.env_overrides.pop("agent.adb_serial", None)
        if cfg.env_overrides:
            summary = ", ".join(
                f"{field} <- {key} ({source})"
                for field, (key, source) in cfg.env_overrides.items()
            )
            print(f"[CONFIG] Environment overrides active: {summary}", flush=True)
        if cfg.vad.backend.strip().lower() == "silero":
            try:
                import onnxruntime as _ort  # noqa: F401
            except Exception as exc:
                print(
                    f"[MiniSkydive] Warning: onnxruntime unavailable ({exc}); falling back to built-in EnergyVAD.",
                    flush=True,
                )
                cfg.vad.backend = "energy"
        app = create_app(cfg)
        from .api.security import is_loopback_host

        if not is_loopback_host(cfg.server.host):
            print(
                f"[MiniSkydive] WARNING: listening on {cfg.server.host}, not on 127.0.0.1. The API has no login: "
                "every device that can reach this port can change the model settings and control this computer. "
                "Use --host 127.0.0.1 unless you trust the whole network.",
                flush=True,
            )
        print(f"[MiniSkydive] Starting HTTP/WS server on http://{cfg.server.host}:{cfg.server.port} ...", flush=True)
        uvicorn.run(app, host=cfg.server.host, port=cfg.server.port)
        return

    if args.cmd == "asr-serve":
        import uvicorn

        from .audio.asr_server import ASRServerConfig, create_asr_app

        app = create_asr_app(
            ASRServerConfig(backend=args.backend, model=args.model, device=args.device, language=args.language)
        )
        uvicorn.run(app, host=args.host, port=args.port)
        return

    if args.cmd == "mic":
        from .audio.mic import list_input_devices, run_voice_client

        if args.list_devices:
            for d in list_input_devices():
                print(d)
            return
        dev = int(args.device) if args.device and args.device.isdigit() else args.device
        asyncio.run(run_voice_client(args.url, wav_path=args.wav, device=dev, realtime=not args.fast))
        return

    if args.cmd == "smoke":
        from .agent.runtime import SkyDiveRuntime
        from .audio.asr import MockASR

        cfg = load_config(args.config)
        cfg.agent.max_steps_per_task = args.max_steps
        cfg.agent.dry_run = True
        cfg.agent.auto_capture_screen = False

        async def _smoke() -> None:
            rt = SkyDiveRuntime(cfg, asr=MockASR())
            rt.update_frame(_make_synthetic_screen("Initial"), 896, 560, label="initial")
            rt.on_event(lambda ev: print(f"[{ev.type}] {json.dumps(ev.data, ensure_ascii=False)}", flush=True))
            res = await rt.submit_text(args.text, wait=True)
            print("\n=== SMOKE SUMMARY ===")
            print(json.dumps(res, ensure_ascii=False, indent=2))
            await rt.aclose()

        asyncio.run(_smoke())
        return

    if args.cmd == "doctor":
        raise SystemExit(_run_doctor(args))


if __name__ == "__main__":
    main()
