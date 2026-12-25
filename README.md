# MiniSkydive for Windows

**“你好，奶龙，打开记事本。”**

MiniSkydive 是一款支持中文语音和文字输入的 Windows 桌面助手。打开应用、调节音量等常用指令可以在本机执行。配置视觉模型后，你还可以让它看着当前窗口，完成需要多步操作的任务。

[本分支 Releases](https://github.com/yin-lf/MiniSkydive/releases) · [Windows 使用指南](docs/windows.zh-CN.md)

## 选择安装方式

- **普通用户** 在本分支 Releases 中下载 `MiniSkydive-Windows-x64-Setup.exe` 并双击。若尚未发布该文件，请使用下方源码流程。上游旧版不包含本分支的改动。
- **源码用户** 可直接运行下方 CMD 命令。首次语音识别会自动下载缺少的 SenseVoice 权重。
- **Windows 桌宠** 本分支的安装包内置 KuroCat 经典小黑猫。只需启动 MiniSkydive，左键切换语音条，右键打开面板，按住拖动可调整位置。渲染器不可用时自动使用悬浮球。详见 [桌宠构建说明](windows/kurocat/README.md)。

## 新增交互

点击桌宠或悬浮球开启声波。本地识别支持白名单内的提前打开操作、执行中补充指令以及「暂停」「继续」「取消」。复杂任务需在设置中配置支持图片输入的模型。语音在本地转写，任务文字和截图可能发送给你配置的模型服务。

程序自动检测显示器布局。多屏时视觉操作使用 Windows 主显示器，请将目标窗口放在主屏。单独说「关闭当前浏览器标签页」时，程序只尝试一次选中标签的关闭按钮。若无法识别浏览器或标签，或操作时目标发生变化，程序会停止。此保护针对支持的单标签关闭指令，其他通用操作仍需监督。

## 第一次使用

适用于 **Windows 10 / 11 x64**。安装版运行下载的 `Setup.exe` 即可。ZIP 版请完整解压到可写目录，再双击 `MiniSkydive.exe`。两个版本都包含 SenseVoice 语音识别模型和 Silero 语音检测模型，首次启动需要联网安装 Python 和依赖。

1. **试一条文字指令。** 右键点击悬浮球，在「对话」里输入「打开计算器」，按 Enter。看到「本地执行」就说明指令已交给 Windows。这一步无需 API Key。
2. **唤醒语音条。** 默认启用本地唤醒。悬浮球亮绿点时，麦克风正在本地待机。说「你好，奶龙」或左键点球，看到声波后就能连续说「打开记事本」「打开计算器」。也可以直接说「你好，奶龙，打开记事本」。
3. **收回或关麦。** 点声波收回语音条，启用唤醒词时会返回本地待机。要彻底关麦，右键打开面板，点击顶部「关麦」，或连按两次 `Esc`。只想中断当前任务时，点击「停止」或按一次 `Esc`。

**语音条展开后无需重复唤醒，也没有 10 秒限制。** 唤醒词仅适用于「本地识别」和「视觉 HTTP」组合。若不希望待机时使用麦克风，在 **设置 → 语音与控制** 关闭唤醒词并点击「保存并应用」，之后用左键点球开始对话。文字输入始终无需唤醒。

## 可以试试这些指令

下表中的每条指令都可以直接输入，也可以在语音条展开后直接说出。

| 想做什么 | 指令示例 |
| --- | --- |
| 启动应用 | 打开微信、打开 VS Code、打开画图 |
| 打开系统工具 | 打开文件资源管理器、打开任务管理器、打开系统设置 |
| 访问网站 | 打开 GitHub、打开百度、打开 B 站 |
| 调节音量 | 调高音量、调低音量、切换静音 |
| 控制播放 | 上一首、下一首、切换播放暂停 |

本地执行器只匹配[预设的单条指令](src/skydive_agent/actions/local_windows.py)。例如，「打开记事本」在本机执行，「打开记事本，写一份周会提纲」会交给模型处理。打开应用前需先安装对应程序，访问网站仍需网络。

## Windows MCP 技能（v0.3.3）

右键打开 **设置 → 技能**，查看并启用需要的技能。技能默认关闭，启用后可在对话框或语音条中使用。点击「示例」查看内置技能，点击「技能目录」添加自己的技能。

| 内置示例 | 试着说或输入 | 处理方式 |
| --- | --- | --- |
| 中英字数统计 | 统计字数 Hello 世界 | 本机 MCP 工具统计，不额外截图，不调用模型。 |
| 英文段落框选翻译 | 框选翻译第二段 | 主屏幕高清截图、本地 OCR、文字边界校正，模型选择段落并翻译，译文显示在旁边。 |

翻译会把候选段落文字和指令发给配置的模型，可能产生费用。请先移开遮挡目标段落的窗口。技能是有本机用户权限的程序，只启用可信来源。自定义扩展请看[开发指南与示例](plugin/windows-skills/README.md)。

## 配置 AI 任务

右键点击悬浮球或声波，打开 **设置 → 模型**，选择协议，填写服务商提供的接口地址、模型名称和 API 密钥，然后点击「保存并应用」。需要读取屏幕时，请选择支持图像输入的模型。

| 思考模式 | 生成操作时 | 复核操作结果时 |
| --- | --- | --- |
| 自动（默认） | 关闭 | 开启 |
| 开启 | 开启 | 开启 |
| 关闭 | 关闭 | 关闭 |

关闭思考后仍会按原有策略复核操作结果。本地常用指令不受此设置影响。OpenAI Realtime 和 Gemini Live 使用各自的实时语音协议，不支持这个开关。

<details>
<summary>查看模型设置界面</summary>

![模型设置中的协议、思考模式、接口地址和模型名称](docs/windows-thinking-mode.png)

</details>

### 数据与费用

- **屏幕与操作**　正式版连接后会向本机后端发送初始屏幕画面。AI 任务可能将屏幕内容和对话上下文发送给所选服务商，并执行真实的鼠标和键盘操作。
- **语音与费用**　默认由本机 SenseVoice 转写语音。远程语音识别、实时语音和云端模型可能产生费用。匹配本地指令时无需调用视觉模型。
- **密钥与历史**　Windows 客户端将填写的密钥明文保存在 `%LOCALAPPDATA%\MiniSkydive\settings.json`。请勿分享此文件。面板中的「历史」显示本次打开后的最近 50 轮对话，后端另有本地会话记录。

## 更新与排查

从 v0.3.2 起，右键打开面板，点击 **检查更新 → 下载更新**。下载时可以继续使用，校验通过后点击 **安装并重启**，新版会替换当前目录中的程序文件，保留设置和历史。请先完成任务并关闭其他客户端。启动时只检查版本，可以在 **设置 → 通用** 关闭。

使用 v0.3.1 或更早版本的用户需要先手动升级一次。退出旧版后运行上方安装程序，使用默认安装目录即可覆盖安装。ZIP 用户请将新版 ZIP 完整解压到原目录，保留自己修改过的 `config.toml`。

| 遇到的问题 | 可以先检查 |
| --- | --- |
| 说话没有响应 | 确认 Windows 已允许访问麦克风。若悬浮球没有绿点，先点球展开语音条，再直接说「打开计算器」。 |
| 本地指令可用，复杂任务返回 HTTP 401 | 在「设置 → 模型」核对接口地址和对应的 API 密钥。 |
| 首次启动没有出现悬浮球 | 确认网络可用，查看安装目录下的 `runs/bootstrap.log`、`runs/brain.log` 和 `runs/client.log`。 |
| 无法连接更新服务 | 直接打开 [GitHub Releases](https://github.com/yin-lf/MiniSkydive/releases) 下载。 |


## 从源码开发

使用带 Tkinter 的 Python 3.11+ 和 Git，在 CMD 中运行以下命令。

```cmd
git clone https://github.com/yin-lf/MiniSkydive.git
cd /d MiniSkydive
call windows\install_windows.bat
call windows\start_windows.bat --paused
```

已有 Conda 环境时也可以在仓库根目录运行下列命令，环境名可自行替换。每次启动前激活环境并设置解释器。无需写死代理端口，运行时使用当前环境或系统代理。

```cmd
conda activate miniskydrive
python -m pip install -e . mss
python -m pip install --no-deps silero-vad
set "MINISKYDIVE_PYTHON=%CONDA_PREFIX%\python.exe"
python -X utf8 windows\launch_windows.py --paused
```

首次启动后右键打开设置，选择本地 ASR，填入你自己的视觉模型地址、模型名和密钥。点击保存并应用。先测试「打开计算器」，再测试「告诉我当前屏幕显示的数字」。第一条只走本地指令，第二条验证模型连接。离线界面预览使用 `windows\preview.bat`。

### 维护者构建安装包

每次推送到 dev 后，GitHub Actions 自动测试并打包。在 Actions → Windows installer → 对应运行记录 → Artifacts 下载测试包，解压后运行 Setup.exe。测试包保留 14 天，不自动合并或发布。

在 GitHub Actions 中选择 **Windows installer → Run workflow** 可以生成公开版构建产物。校验后将 EXE、ZIP 和 SHA256SUMS.txt 一起上传到本仓库 Release。此流程不会自动发布。

本地构建需要 Windows x64、Go 1.21+、Python 3.12 和[桌宠构建工具](windows/kurocat/README.md)。在仓库根目录运行以下命令。构建机需要联网获取依赖和缺失的模型文件。

```cmd
python -m pip install -e . uv mss
python -m pip install --no-deps silero-vad
pwsh -File windows\kurocat\build.ps1
python windows\package_windows.py
```

`dist/public` 下生成安装程序、ZIP 和 SHA256SUMS.txt。构建时检查语音模型并解包校验。安装包包含黑猫渲染器和第三方许可。首次启动由安装包自动准备 Python 和依赖，需联网。用户无需单独安装权重或开发工具。

| 开发入口 | 用途 |
| --- | --- |
| [windows/companion.py](windows/companion.py) | 悬浮球、对话、历史和设置面板 |
| [windows/voice_wave.py](windows/voice_wave.py) | 声波显示与开关麦交互 |
| [windows/launch_windows.py](windows/launch_windows.py) | 后端启动、复用与退出管理 |
| [src/skydive_agent/api/skydive_session.py](src/skydive_agent/api/skydive_session.py) | 语音唤醒与会话调度 |
| [src/skydive_agent/actions/local_windows.py](src/skydive_agent/actions/local_windows.py) | 本地指令及别名 |
| [src/skydive_agent/windows_skills.py](src/skydive_agent/windows_skills.py) | 技能发现、启用确认、MCP 客户端和区域结果校验 |
| [plugin/windows-skills](plugin/windows-skills) | 技能清单、开发示例和 Windows OCR 实现 |
| [windows/package_windows.py](windows/package_windows.py) | 构建并校验 Windows 安装版和 ZIP 版 |

## 项目来源与许可

本仓库基于 [MiG-NJU/MiniSkydive](https://github.com/MiG-NJU/MiniSkydive) 开发，沿用上游 AI 核心引擎，重点维护 Windows 客户端。感谢原项目作者和贡献者。

v0.3.3 选取了[上游截至 5af5911 的部分变更](https://github.com/MiG-NJU/MiniSkydive/compare/1d82883...5af5911)，包括本地 API 来源检查、语音检测降级、停止时取消待处理的语音、截图序号同步和像素坐标修正。会话调度与 Windows 界面已针对本仓库的连续语音和悬浮球做了适配。

[上游中文说明](README.zh-CN.md) · [Upstream English README](README.en.md) · [Apache License 2.0](LICENSE)
