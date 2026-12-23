# MiniSkydive Windows 10/11 (x64) 使用指南

MiniSkydive 原生支持 Windows 10 / 11（x64），无 Electron 臃肿依赖，提供底部悬浮条、全屏鼠标穿透透明墨迹 / 字幕 / **虚拟 AI 鼠标光标（Virtual AI Cursor）**画布（`WS_EX_LAYERED | WS_EX_TRANSPARENT`，在 Win10 2004+ / Win11 上自动开启截图自排除以防光标遮挡视觉识别）、高分屏 Per-Monitor DPI v2 零偏移坐标映射、Win32 `SendInput` 中文/Emoji 直接输入、原生全双工 **OpenAI Realtime** 与 **Google Gemini Live** 实时流式接口（自动兼容 Clash / v2rayN 系统代理），以及内置离线 `SenseVoice-Small int8` 本地流式语音识别。

## 方式一 · 单文件安装包（`.exe`）

1. 前往 [GitHub Releases](https://github.com/MiG-NJU/MiniSkydive/releases/latest) 下载 [**`MiniSkydive-Windows-x64-Setup.exe`**](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Windows-x64-Setup.exe)（或免安装绿色包 [**`MiniSkydive-Windows-x64.zip`**](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Windows-x64.zip)）。
2. 双击运行 **`MiniSkydive-Windows-x64-Setup.exe`**：
   - 自动解压安装至 `%LOCALAPPDATA%\Programs\MiniSkydive` 并创建桌面与开始菜单快捷方式；
   - 首次启动自动准备独立 Python 3.12 运行环境（无需提前安装 Python），并内置离线 `silero_vad.onnx` 与 `SenseVoice-Small int8`；
   - 自动拉起无黑框原生 `MiniSkydive.exe` 悬浮栏。
3. 点击底部悬浮栏右侧 **`⚙`** 设置按钮：
   - 一键选择 **`HTTP VLM`**、**`OpenAI Realtime`**（自动填充 `wss://api.openai.com/v1/realtime` 与 `gpt-4o-realtime-preview`）或 **`Gemini Live`**（自动填充 `BidiGenerateContent` 与 `gemini-2.0-flash-live-001`），填入对应 API Key；
   - 按需开启或关闭 **`↖ Virtual AI Cursor ON / OFF`** 虚拟鼠标平滑滑行指示器；
   - 可按需设置 **`Capture max edge`**（640–3840）与 **`Capture JPEG quality`**（30–95）调整抓帧分辨率 / JPEG 质量（同一组值保存在 `config.toml` 的 `[agent] watch_max_edge` / `jpeg_quality`，Windows 客户端每次连接 / 重连会从 `/v1/config` 同步）；
   - 点击 **`Save & Apply`** 即可免重启实时生效。
4. 直接开口或输入指令控制电脑；随时开口或按 **`Esc`** 打断，连按两次 **`Esc × 2`** 暂停监听。

## 方式二 · 从源码在 Windows 上运行

```bat
git clone https://github.com/MiG-NJU/MiniSkydive.git
cd MiniSkydive
windows\install_windows.bat
windows\start_windows.bat
```

## 多显示器抓屏与点击（Windows）

默认抓取并点击**主屏**。多显示器环境下可用显示选择器切换目标屏（也可通过 `POST /v1/config` 的 `{"capture": {"display": ...}}` 实时修改）。该选择器对本地 runtime 抓屏、`/v1/session`（Web Console / headless）、MCP 服务器（环境变量 `SKYDIVE_WATCH_DISPLAY`，默认 `primary`）与 Windows 客户端（连接时从 `/v1/config` 重新同步 `capture.display`）都生效：

- `config.toml` → `[agent] watch_display = "primary"`（默认）/ `"all"`（整个虚拟桌面）/ `"0"`、`"1"`…（当前 `EnumDisplayMonitors` 枚举顺序的 0-based 显示器序号；Windows 不保证该顺序，热插拔/重排后可能变化——用 `GET /v1/config` 的 `capture.displays` 查看当前列表，含边界、主屏标志与设备名）。
- `/v1/config` → `capture.display` 接受同样的值（`"primary"` | `"all"` | `"0"`、`"1"`…；也接受整数）；GET 响应还包含 `capture.displays`（Windows 当前显示器清单，其他平台为空数组）。

截图为所选显示器的画面，模型坐标始终按该截图的像素空间换算，所以副屏在主屏左侧/上方（桌面坐标为负）也能点准。`"all"` 会把整个虚拟桌面拼成一张图（未对齐的显示器之间会露出黑块，点击死区行为未定义），仅在需要模型一次看全屏时使用。若所选显示器缺失/序号越界，键盘、应用与 URL 动作仍可用，坐标动作会给出明确错误（Windows 客户端回退主屏）。Windows 客户端界面暂未提供该开关，其墨迹/虚拟光标覆盖层仍画在主屏上，且显示器序号是枚举位置而非热插拔后稳定的 ID。
