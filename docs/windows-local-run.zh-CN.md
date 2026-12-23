# MiniSkydive 本机运行记录

## WIN-001 更新

分支 `feat/win-001-preview` 的 Windows 客户端默认关闭麦克风。左键点球开麦，左键点底部声波关麦。右键点击任一入口可打开对话、历史和中文设置。任务完成提示音、停止按钮与失败提示继续保留。旧版小球眼睛动画和逐字转写已移除。

- `windows/light_art.py` 用 NumPy 和 Pillow 绘制青、蓝、紫、粉色的流动光球、微粒和半透明声波。光球按 8 秒周期复用帧。高分屏上限制计算分辨率，再缩放到对应尺寸。
- `windows/layered.py` 通过 Windows 的 `UpdateLayeredWindow` 实现逐像素透明度。过渡时由系统移动和裁剪窗口，结束后同步 Tk 点击区域。原生透明不可用时回退到 Tk 色键透明。
- `windows/voice_wave.py` 实现约 0.68 秒的弧线展开和回收，中途关麦会从当前帧折返。客户端按约 40 毫秒一块计算单声道 PCM 的均方根音量，转换为分贝后平滑显示。显示层只使用音量值。声波在主屏幕工作区底部居中。
- `windows/companion.py` 处理左键、右键、拖动和面板。离线预览 `windows/preview.bat` 不访问麦克风，使用模拟音量驱动同一个绘制器。详见[预览步骤](windows.zh-CN.md)和[声波演示](WIN-001-wave.gif)。
- `windows/miniskydive_win.py` 将麦克风控制接入真实会话，保留基础帧和按需画面请求。开麦后空闲时不连续采集画面。设备不可用或连接断开时返回关麦状态。打包脚本包含新增文件。
- 语音识别过程中只传递听音状态给界面。服务端只对声明支持的客户端发送空语音结果。正式版保持原有配置和后端会话存储。

本机已切换到默认关麦的光球版，保留正在使用的窗口。后续对高分屏转场和待机帧缓存的优化在下次启动时生效。Windows 原生透明显示及左、中、右三处点击区域已在本机验证。用模拟 PCM 音量验证声波响应，未为测试启用真实麦克风。相关回归测试 67 项通过，排除了需要已编译安装包的一项，详见 `runs/win001-wave.log`。

## 启动和退出

本机已安装依赖。在项目根目录打开 PowerShell，执行下列命令即可启动。已有悬浮窗时无需重复启动。

```powershell
.\windows\start_windows.bat --paused
```

当前源码版双击启动也默认关麦。启动时客户端会向本机后端发送一帧初始画面，随后暂停连续采集。左键点击悬浮球开启监听。正式运行使用真实 Windows 执行器，执行指令可操作鼠标和键盘。

- [后端健康检查](http://127.0.0.1:8790/health) 可查看状态。[会话列表](http://127.0.0.1:8790/v1/sessions) 中出现 `app` 表示客户端已连接。
- 右键点击光球或声波，通过“设置 → 模型”修改视觉模型地址、模型名和密钥，点击“保存并应用”。远程推理可能会将屏幕内容发送给所选服务商。Windows 界面会将填写的密钥明文保存到用户目录下的 `MiniSkydive\settings.json`。
- 通过“设置 → 通用 → 退出 MiniSkydive”关闭客户端。批处理启动的独立后端可在 MiniSkydive-Brain 控制台按 Ctrl+C 结束。本次直接启动使用了 `--owns-backend`，没有其他活动会话时退出会一并关闭本机后端。

## 初次安装记录

2026-12-23 在 Windows 11 中文版（版本 26100）上验证，仓库基线为 `19013b5`。

默认 Python 3.10.6 低于项目的 3.11 要求。使用已有的 Anaconda Python 3.12.7 与 uv 创建项目独立的 `.venv`，未改系统 PATH、全局 Python 包或 `config.toml`。以下是本次建环境的命令，仅供重建时参考。

```powershell
uv venv --python D:\Anaconda\python.exe .venv --seed
uv pip install --python .venv\Scripts\python.exe -e ".[dev]" mss
uv pip install --python .venv\Scripts\python.exe --no-deps silero-vad
```

| 文件或目录 | 改动 |
| --- | --- |
| `windows/install_windows.bat` | 新建环境时支持通过 `$env:PYTHON_EXE = 'D:\Anaconda\python.exe'` 选择解释器，检查版本，安装错误时退出。补装 Silero VAD 的 ONNX 文件，沿用仓库 `install.sh` 的 `--no-deps` 方式。已在本机现有虚拟环境中运行该脚本并成功安装。 |
| `windows/start_windows.bat`、`windows/miniskydive_win.py` | 增加可选的 `--paused` 参数。两个批处理脚本的提示文字都移除了会触发输出重定向的 `>` 字符。 |
| `tests/test_strict_windows_simulation.py` | 将模拟设置保存到测试临时目录。首次测试在原本没有配置的用户目录中写入了 `win11-verified-model`。已删除该测试文件，并恢复后端的默认模型名。 |
| `models/sensevoice/`、`.gitignore` | 首次下载的模型和词表均被截断。补齐模型并重新下载词表，与项目指定镜像的校验值核对后放入项目目录，避免不同启动环境的用户缓存路径差异。已清理重复缓存并忽略模型目录。 |
| `runs/` | 本机安装、运行、测试日志与会话数据，已由原有 Git 规则忽略。 |

已验证的模型文件为 `model.int8.onnx`（239233841 字节，SHA-256 为 `c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51`）和 `tokens.txt`（315894 字节，Git blob 为 `2cfc92fc2ff26aaa690b7c01fd96b41109413881`）。

## 初次安装验证结果

- Tkinter 悬浮窗可见并响应，WebSocket 已连接。后端只监听 `127.0.0.1:8790`，健康检查返回 `idle`、`WindowsExecutor`、`silero` 和 `local`。
- 使用 Windows 自带语音合成生成 16 kHz 单声道测试音频，离线 SenseVoice 完整识别出“你好，今天是星期三，这是一次语音识别测试。”未使用真实麦克风，未向视觉模型发送任务，未执行真实鼠标键盘操作。
- 全量 `python -m pytest -q` 有 111 项通过，6 项失败。两项涉及 Windows 下的 Bash 命令，一项是 macOS 应用包路径分隔符断言，一项是 MCP 子进程超时，一项需要尚未打包的安装程序，另一项是语音模型冷加载与识别合计 5.90 秒，超过测试的 5 秒限制。详见 `runs/pytest-windows-final.log`。
- 单独复跑真实 SenseVoice、模拟 Windows 客户端 WebSocket、Windows 与 Android 适配及 API 测试，12 项全部通过。用时波动仍可能导致语音测试超时。详见 `runs/pytest-windows-focused.log`。
