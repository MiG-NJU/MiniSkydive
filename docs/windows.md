# MiniSkydive for Windows 10/11 (x64)

MiniSkydive runs natively on Windows 10 & Windows 11 (x64) with a lightweight native floating companion bar, a click-through full-screen ink, caption & **Virtual AI Cursor** overlay (`WS_EX_LAYERED | WS_EX_TRANSPARENT`, excluded from self-capture on Win10 2004+/Win11), Per-Monitor DPI Awareness v2, Win32 `SendInput` Unicode/CJK injection, full-duplex **OpenAI Realtime** & **Google Gemini Live** WebSocket streaming (Clash / v2rayN System Proxy compatible), and built-in local `SenseVoice-Small int8` streaming speech recognition.

## Option 1 · Standalone Installer (`.exe`)

1. Download [**`MiniSkydive-Windows-x64-Setup.exe`**](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Windows-x64-Setup.exe) (or portable [**`MiniSkydive-Windows-x64.zip`**](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Windows-x64.zip)) from [GitHub Releases](https://github.com/MiG-NJU/MiniSkydive/releases/latest).
2. Double-click **`MiniSkydive-Windows-x64-Setup.exe`**:
   - Extracts to `%LOCALAPPDATA%\Programs\MiniSkydive` and creates a **MiniSkydive** shortcut on your Desktop & Start Menu.
   - Automatically bootstraps an isolated Python 3.12 runtime on first launch (even if Python is not installed) and pre-bundles offline `silero_vad.onnx` & `SenseVoice-Small int8`.
   - Launches the windowless native `MiniSkydive.exe` GUI floating bar.
3. Click **`⚙`** on the bottom Floating Bar:
   - Choose **`HTTP VLM`**, **`OpenAI Realtime`** (auto-fills `wss://api.openai.com/v1/realtime` & `gpt-4o-realtime-preview`), or **`Gemini Live`** (auto-fills `BidiGenerateContent` & `gemini-2.0-flash-live-001`), and enter your API Key.
   - Toggle **`↖ Virtual AI Cursor ON / OFF`** to show or hide the smooth click-through AI pointer indicator.
   - Set **`Capture max edge`** (640–3840) and **`Capture JPEG quality`** (30–95) for screen frames — the same values live in `config.toml`'s `[agent] watch_max_edge` / `jpeg_quality`, and the client re-syncs them from `/v1/config` on every connect/reconnect.
   - Click **`Save & Apply`** — switches protocol/model live without restarting the app.
4. Speak or type commands — press **`Esc`** anytime to interrupt, or **`Esc × 2`** to pause 7×24 listening.

## Option 2 · Run from Source on Windows

```bat
git clone https://github.com/MiG-NJU/MiniSkydive.git
cd MiniSkydive
windows\install_windows.bat
windows\start_windows.bat
```


### Interpreting local event logs

A persistent desktop history can receive events from more than one session.
In newly written JSONL, use **event_id** for identity, **writer_id** to group
records from one active history writer, and **idx** as that writer's local
counter. Use line order for append order and **ts** for event time; these need
not be the same. Older logs are not rewritten.

## Multi-monitor capture & clicks (Windows)

By default MiniSkydive captures and clicks the **primary** display. To point it at another screen on multi-monitor setups, set the display selector (also live-editable via `POST /v1/config` with `{"capture": {"display": ...}}`). The selector applies to local runtime capture, `/v1/session` (web console / headless), the MCP server (`SKYDIVE_WATCH_DISPLAY`, default `primary`) and the Windows companion client (which re-syncs `capture.display` from `/v1/config` on connect):

- `config.toml` → `[agent] watch_display = "primary"` (default) / `"all"` (whole virtual desktop) / `"0"`, `"1"`, … (0-based monitor index in the current `EnumDisplayMonitors` enumeration order; Windows does not document that order and it can change after hot-plug / rearrangement — inspect `GET /v1/config` → `capture.displays` for the current list with bounds, primary flag and device name).
- `/v1/config` → `capture.display` accepts the same values (`"primary"` | `"all"` | `"0"`, `"1"`, …; integers are accepted too). The GET response also includes `capture.displays` (current Windows monitors; `[]` on other platforms).

Screenshots come from the selected display and model coordinates are always interpreted in that screenshot's pixel space, so a secondary monitor left of / above the primary (negative desktop coordinates) hits the right pixels too. `"all"` stitches the whole virtual desktop (gaps between non-aligned monitors show up black; clicking a gap is undefined) — use it only when the model should see every screen at once. If the selected monitor is missing / out of range, keyboard, app and URL actions still work while coordinate actions fail with a clear error (the Windows client falls back to the primary display). The Windows companion has no UI toggle for `capture.display` yet, its ink / virtual-cursor overlay is still drawn on the primary display, and monitor indices are enumeration-order positions rather than stable IDs across hot-plug.
