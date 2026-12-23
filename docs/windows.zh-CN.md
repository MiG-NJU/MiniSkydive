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

### 本地常用指令

Windows 目标默认启用本地执行。收到完整文字或普通语音识别的最终结果后，只有单条、明确匹配的指令会直接交给 Windows。成功时悬浮窗显示“本地执行”。这一轮无需请求视觉模型，也无需等待操作复核。打开应用只表示系统已接受启动请求，窗口可能还在加载。

| 用途 | 可以试说 |
| --- | --- |
| 启动应用 | 打开记事本、打开计算器、打开文件资源管理器、打开 VS Code、打开微信 |
| 系统工具 | 打开系统设置、打开控制面板、打开任务管理器 |
| 常用网站 | 打开 GitHub、打开百度、打开 B 站、打开 Google、打开 YouTube |
| 音量和播放 | 调高音量、调低音量、切换静音、切换播放暂停、下一首、上一首 |

“打开浏览器”默认使用 Edge。音量每次调一档。“打开记事本然后写一封邮件”等复合请求仍由 AI 处理。本地启动失败时会提示检查安装或权限，不会自动再让模型执行一次。将 `config.toml` 中 `[agent]` 的 `windows_local_commands` 设为 `false` 并重启后端可关闭本地执行。

实时语音协议直接传输音频，不经过上述本地语音匹配。独立的屏幕观察、远程语音识别以及后续 AI 任务仍可能访问网络，后续对话上下文也会包含本地操作记录。

### 思考模式

点击悬浮栏 **⚙ → 思考模式**，选好后点 **Save & Apply**。下次模型请求生效，Windows 客户端重连时恢复已保存的选择。该选项适用于 DeepSeek 官方接口和支持相应思考参数的 HTTP 模型。OpenAI Realtime 和 Gemini Live 下控件会置灰。

| 选项 | 生成操作 | 复核操作结果 | `[llm] thinking_mode` |
| --- | --- | --- | --- |
| 自动（默认） | 关闭思考 | 开启思考 | `"auto"` |
| 开启 | 开启思考 | 开启思考 | `"on"` |
| 关闭 | 关闭思考 | 关闭思考 | `"off"` |

如果希望优先降低等待时间，可选“关闭”。复核仍按原来的策略执行。本地常用指令不受思考模式影响。若收到 HTTP 401 提示，请在设置中核对服务地址和该服务对应的 API Key，再保存并应用。

### 源码版启动与退出

在 VS Code 的 PowerShell 终端中运行 `.\windows\start_windows.bat`。正式客户端连接后会开启监听和屏幕采集。启动器检查本机后端，最多等待 30 秒。再次启动可打开另一个悬浮窗，并复用同一端口上兼容的 Windows 后端。

- **端口冲突**　默认使用 `127.0.0.1:8790`。如果其他程序占用该端口，在当前 PowerShell 中运行 `$env:PORT_BRAIN = '8791'` 再启动。关闭该终端后设置失效。
- **退出**　点击悬浮窗的关闭按钮。自己启动的后端在无其他会话时会退出。先关闭创建后端的窗口时，其他会话会继续使用该服务。最后关闭复用窗口时服务会保留，下次启动可以复用。
- **启动失败**　先看终端提示，再到项目的 `runs` 目录查看 `launcher.log`、`brain.log` 和 `client.log`。这三份日志记录启动决策、进程号和退出状态，不保存原始会话输出。
- **缺少语音检测模型**　旧环境请重新运行 `.\windows\install_windows.bat`。源码版使用 Silero 包中的 ONNX 文件，安装时按项目约定跳过 PyTorch 依赖。因此 `pip check` 可能提示缺少 `torch`。可用 `.\.venv\Scripts\python.exe -c "from skydive_agent.audio.vad import make_vad; print(make_vad().backend_name)"` 验证，预期输出为 `silero`。
