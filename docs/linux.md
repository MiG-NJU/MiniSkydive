# MiniSkydive for Linux (x86_64)

MiniSkydive runs natively on Linux (`x86_64` — Ubuntu, Debian, Fedora, Arch, X11 / Wayland / Xvfb) with a lightweight native floating companion bar, compositor-independent click-through HUD captions & **Virtual AI Cursor**, full-duplex **OpenAI Realtime** & **Google Gemini Live** WebSocket streaming, and pre-bundled offline `SenseVoice-Small int8` + `silero_vad.onnx`.

## Option 1 · Standalone Self-Extracting Installer (`.run`)

1. Download [**`MiniSkydive-Linux-x86_64.run`**](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Linux-x86_64.run) (or portable [**`MiniSkydive-Linux-x86_64.tar.gz`**](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Linux-x86_64.tar.gz)) from [GitHub Releases](https://github.com/MiG-NJU/MiniSkydive/releases/latest).
2. Run the installer in a terminal:
   ```bash
   chmod +x MiniSkydive-Linux-x86_64.run
   ./MiniSkydive-Linux-x86_64.run
   ```
   - Verifies SHA-256 payload integrity and installs into `~/.local/share/MiniSkydive`.
   - Creates `~/.local/bin/miniskydive` CLI launcher and an Application Menu shortcut (`~/.local/share/applications/miniskydive.desktop`).
   - Bundles standalone `uv` + offline `silero_vad.onnx` & `SenseVoice-Small int8` (bootstraps an isolated Python 3.12 runtime automatically on first run).
3. *(Recommended desktop input packages)* For native GUI clicking & CJK clipboard paste:
   - **Ubuntu / Debian (X11)**: `sudo apt install -y python3-tk xdotool xclip libportaudio2`
   - **Wayland**: `sudo apt install -y python3-tk ydotool wtype wl-clipboard grim libportaudio2`
4. Click **`⚙`** on the bottom Floating Bar to choose **HTTP VLM**, **OpenAI Realtime**, or **Gemini Live**, enter your API Key, and toggle **`↖ Virtual AI Cursor ON / OFF`**. The dialog also edits **Capture max edge** (640–3840) and **Capture JPEG quality** (30–95) — the same values as `config.toml`'s `[agent] watch_max_edge` / `jpeg_quality`, re-synced from `/v1/config` on every connect/reconnect.

## Option 2 · Run from Source on Linux

```bash
git clone https://github.com/MiG-NJU/MiniSkydive.git
cd MiniSkydive
./linux/install_linux.sh
./linux/start_linux.sh
```

## Multi-monitor capture & clicks (Linux)

By default MiniSkydive captures and clicks the **primary** display. On X11 / XWayland (with `python-mss`) you can point it at another monitor with the same display selector as Windows (`config.toml` → `[agent] watch_display`, or `POST /v1/config` → `capture.display`):

- `"primary"` (default) / `"all"` (whole virtual desktop) / `"0"`, `"1"`, … (0-based monitor index in `mss.monitors[1:]` order; inspect `GET /v1/config` → `capture.displays`, which lists `left`/`top`/`width`/`height`/`is_primary`/`device`).
- The selector applies to local runtime capture, `/v1/session`, the MCP server (`SKYDIVE_WATCH_DISPLAY`, default `primary`) and the Linux companion client (which re-syncs `capture.display` from `/v1/config` on connect and falls back to the primary display with a warning if the selected monitor is unavailable).
- Non-primary selection requires `python-mss` on X11/XWayland; on pure Wayland (no X11 `DISPLAY`) or without `mss` it fails with a clear error instead of silently capturing the primary screen. `"all"` gaps between non-aligned monitors show black; clicking a dead zone is undefined. Monitor indices are enumeration positions, not stable IDs across hot-plug.
