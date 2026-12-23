# MiniSkydive Windows 10/11 (x64) 使用指南

## WIN-001 · 悬浮球离线预览

在仓库根目录运行一条命令，也可以双击 `windows\preview.bat`。

```powershell
.\windows\preview.bat
```

预览需要带 Tkinter 的 Python 3.10 以上版本和项目依赖 NumPy、Pillow。它优先使用项目的 `.venv`，找不到时使用 PATH 中的 Python。预览模拟任务进度和回复，不启动后端，不采集屏幕或麦克风，也不访问模型和已保存的密钥，不会执行桌面操作。预览中的设置仅在当前窗口生效。

**麦克风交互**　左键点击流光球开麦，球沿弧线散开，在主屏幕任务栏上方展开成半透明的彩色声波。左键点击声波会立即关麦，光带沿原路收回。拖动小球可以调整停靠位置。下方动图和离线预览使用模拟音量，正式版按麦克风输入的音量调整波幅，停顿时回落。

![悬浮球与底部声波切换演示](WIN-001-wave.gif)

1. 右键点击小球或声波打开主面板。右键不会切换麦克风。在“对话”中输入“整理今天的待办”并发送。点击“停止”，再输入“帮我给待办排个序”并发送。
2. 执行中点击右上角横线收起，球旁会显示当前动作和停止按钮。任务结束时播放一次提示音，气泡显示最新回复，约 6.5 秒后收回。鼠标移到球上可以重看。手动停止不响铃。
3. 在预览中发送“失败”可查看“不好意思，我没听清。”的提示。点击“历史”可回看本次打开后的最近 50 轮，选择记录可将原指令填回输入框，需自行确认发送。此列表只存在于内存中，正式版后端仍沿用原有的会话存储。
4. 在“设置 → 模型”填写接口地址、模型名和密钥。“语音与控制”用于选择本地或远程语音、控制目标和虚拟光标。“通用”用于管理完成提示音和退出。点击“保存并应用”生效。正式版密钥留空沿用已有值，填写的密钥按原有方式明文保存在本机。

[观看中文输入、停止、重新提交及设置演示](WIN-001.mp4)（旧版录屏，当前请用右键进入面板）

## 正式运行

当前分支的 Windows 源码版默认关麦，仍会向本机后端发送初始屏幕帧。开麦后空闲时不连续采集画面，说话或执行任务时可更新屏幕内容。语音输入期间不显示中间转写。断线或设备打开失败时自动关麦。下文的旧版发布包界面可能与当前分支不同。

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
   - 点击 **`Save & Apply`** 即可免重启实时生效。
4. 直接开口或输入指令控制电脑；随时开口或按 **`Esc`** 打断，连按两次 **`Esc × 2`** 暂停监听。

## 方式二 · 从源码在 Windows 上运行

```bat
git clone https://github.com/MiG-NJU/MiniSkydive.git
cd MiniSkydive
windows\install_windows.bat
windows\start_windows.bat
```
