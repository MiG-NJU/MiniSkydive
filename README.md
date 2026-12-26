# MiniSkydive for Windows

**“你好，奶龙，打开记事本。”**

MiniSkydive 是一款支持中文语音和文字输入的 Windows 桌面助手。打开应用、调节音量等常用指令可以在本机执行。配置视觉模型后，你还可以让它看着当前窗口，完成需要多步操作的任务。

[**下载安装版**](https://github.com/luckily268/MiniSkydive/releases/latest/download/MiniSkydive-Windows-x64-Setup.exe) · [下载 ZIP 版](https://github.com/luckily268/MiniSkydive/releases/latest/download/MiniSkydive-Windows-x64.zip) · [版本说明](https://github.com/luckily268/MiniSkydive/releases/latest) · [Windows 使用指南](docs/windows.zh-CN.md)

![悬浮球展开语音条，点击声波收回](docs/WIN-001-wave.gif)

## 第一次使用

适用于 **Windows 10 / 11 x64**。安装版运行下载的 `Setup.exe` 即可。ZIP 版请完整解压到可写目录，再双击 `MiniSkydive.exe`。两个版本都包含 SenseVoice 语音识别模型和 Silero 语音检测模型，首次启动需要联网安装 Python 和依赖。

1. **试一条文字指令。** 右键点击悬浮球，在「对话」里输入「打开计算器」，按 Enter。看到「本地执行」就说明指令已交给 Windows。这一步无需 API Key。
2. **唤醒语音条。** 默认启用本地唤醒。悬浮球亮绿点时，麦克风正在本地待机。说「你好，奶龙」或左键点球，看到声波后就能连续说「打开记事本」「打开计算器」。也可以直接说「你好，奶龙，打开记事本」。
3. **收回或关麦。** 点声波收回语音条，启用唤醒词时会返回本地待机。要彻底关麦，右键打开面板，点击顶部「关麦」，或连按两次 `Esc`。只想中断当前任务时，点击「停止」或按一次 `Esc`。

**语音条展开后可连续说话。** 连续 2 分钟没有新的语音或文字输入时，Windows 客户端会彻底关麦，包括唤醒待机。点击小猫或悬浮球即可重新开启。关麦不会停止正在执行的任务，按一次 `Esc` 可停止任务。 唤醒词仅适用于「本地识别」和「视觉 HTTP」组合。若不希望待机时使用麦克风，在 **设置 → 语音与控制** 关闭唤醒词并点击「保存并应用」，之后用左键点球开始对话。文字输入始终无需唤醒。

右键打开「对话」可查看账户余额、今日请求和今日 Token。面板打开时每 30 秒刷新一次，使用已保存的 DeepSeek 官方地址 `https://api.deepseek.com` 和密钥查询 `/user/balance`。建议模型 `deepseek-flash`。今日请求和 Token 按本机日期和密钥分别累计，仅计入本应用收到 `usage.total_tokens` 的模型响应。余额不可用时显示「—」。

## 桌宠

<p align="center">
  <img src="docs/kurocat.webp" width="280" alt="小黑猫思考、敲键盘、移动鼠标和完成任务的动作演示">
</p>

**当前源码默认显示悬浮球**。右键打开 **设置 → 外观**，可选择[小黑猫、布偶猫、大橘猫、三花猫、奶牛猫、暹罗猫或大肥鱼](windows/kurocat/README.md)，键盘支持 65%、98 键、108 键和 MacBook，下次启动会保留选择。左键点击小黑猫可展开或收回语音条，右键打开面板，按住左键拖动可调整位置。桌宠无法启动时会自动显示悬浮球。

| 助手状态或操作 | 小黑猫的动作 |
| --- | --- |
| 开始听指令、思考任务 | 听指令时露出好奇的表情，规划任务时进入思考状态 |
| 输入文字、按组合键 | 输入时双爪交替敲键盘，按组合键时双爪同时落下 |
| 移动、点击或拖拽鼠标 | 视线跟随目标，前爪模拟单击、双击、右键或按住拖动 |
| 滚动页面 | 拨动鼠标滚轮 |
| 暂停或取消任务 | 停止当前的键鼠动作 |
| 任务完成或失败 | 成功时露出开心的表情，失败时露出生气的表情 |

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

## 当前源码新增功能

- 小黑猫头顶显示深色半透明字幕。同一任务的回复逐步填入同一框，最多保留三条。回答完成 30 秒后渐隐，完整内容可在面板历史中回看。
- 右键猫咪打开「任务」，可查看当前步骤并输入「补充要求」。例如先说「对比五款笔记本并整理成表格」，中途再说「预算改到 6000 元，优先轻薄本」。新条件优先，已取得的结果交给模型重新核对。当前源码默认自动选择推理档位。点「暂存」可保存任务，重启后需点击确认或说「恢复任务一」。未完成任务保留 7 天。说「排队，打开记事本」可追加新任务。详见[任务指南](docs/windows.zh-CN.md)。
- 本机 Windows 控制模式下，多步骤指令会触发规划。也可用「规划」开头显式触发。规划会额外请求已配置的模型。实时语音协议不支持该规划流程。
- 规划器可以组合已启用的 MCP 技能，工具说明和执行结果可能传给当前模型。第三方调用、摄像头等需单次授权。核对任务页详情后点击确认，或在语音条开启时说「授权」和三位数字。说「拒绝」或 60 秒未确认将停止。授权码仅用于确认当前请求，不具备声纹验证能力。剪贴板写回和多点点击另有最终确认。
- Windows 通知区域图标可打开对话、查看任务、检查更新和退出。安装版可在「设置 → 应用 → 已安装的应用」卸载，先从托盘退出。卸载保留配置、用户技能和历史文件。

## Windows MCP 技能

右键打开 **设置 → 技能**，查看并启用需要的技能。技能默认关闭，启用后可在对话框或语音条中使用。点击「示例」查看内置技能，点击「技能目录」添加自己的技能。

| 内置示例 | 试着说或输入 | 处理方式 |
| --- | --- | --- |
| 中英字数统计 | 统计字数 Hello 世界 | 本机 MCP 工具统计，不额外截图，不调用模型。 |
| 英文段落框选翻译 | 框选翻译第二段 | 主屏幕高清截图、本地 OCR、文字边界校正，模型选择段落并翻译，译文显示在旁边。 |
| 高精度中英 OCR | 识别屏幕文字 框选 | 拖动选区，RapidOCR 在本机提取文字。启用后段落翻译也使用该引擎。 |
| 屏幕区域标注 | 标注区域 手选 重点 | 拖动框选并显示旁注。也可输入「框选文字 energy」定位关键词。 |
| 摄像头手势滚动 | 开启手势 | 确认后竖起食指向下滚，竖起食指与中指向上滚，放下手暂停，Esc 结束。 |
| 多虚拟鼠标 | 多点点击 | 在主屏标记 2–8 个点，按 Enter 并确认。不同窗口并发接收点击消息，同一窗口按顺序接收。 |
| 剪贴板助手 | 剪贴板助手 去重 | 整理、转换大小写、格式化 JSON 或将表格转为 Markdown。确认后以纯文本写回。 |

后五项是当前源码新增功能，已发布的 v0.3.4 只有前两项。首次启用 OCR、标注或手势时需要联网安装对应组件。手势识别在本地运行，每次最长 60 秒。多点点击不会移动系统鼠标，部分程序会忽略这些消息。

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

当前源码的安装版启动后每 30 分钟检查一次新版本，可在「设置 → 通用」关闭。也可从托盘手动检查。点击「下载并重启」后自动校验，等任务完成再退出、原地更新并重启。需从拥有本机后台的非管理员实例操作，其他连接未退出时将提示重试。源码版不会自动覆盖工作区。已发布的 v0.3.4 仍需手动点击安装。

使用 v0.3.1 或更早版本的用户需要先手动升级一次。退出旧版后运行上方安装程序，使用默认安装目录即可覆盖安装。ZIP 用户请将新版 ZIP 完整解压到原目录，保留自己修改过的 `config.toml`。

| 遇到的问题 | 可以先检查 |
| --- | --- |
| 说话没有响应 | 确认 Windows 已允许访问麦克风。若悬浮球没有绿点，先点球展开语音条，再直接说「打开计算器」。 |
| 本地指令可用，复杂任务返回 HTTP 401 | 在「设置 → 模型」核对接口地址和对应的 API 密钥。 |
| 首次启动没有出现悬浮球 | 确认网络可用，查看安装目录下的 `runs/bootstrap.log`、`runs/brain.log` 和 `runs/client.log`。 |
| 无法连接更新服务 | 直接打开 [GitHub Releases](https://github.com/luckily268/MiniSkydive/releases) 下载。 |

[v0.3.4](https://github.com/luckily268/MiniSkydive/releases/tag/v0.3.4) 的安装程序尚未进行代码签名。可用 PowerShell 的 `Get-FileHash` 核对下载文件与[同版本的 SHA-256 校验值](https://github.com/luckily268/MiniSkydive/releases/download/v0.3.4/SHA256SUMS.txt)。

## 从源码开发

准备 Git 和带 Tkinter 的 Python 3.11 或更高版本。在 PowerShell 中运行以下命令。如果已用 VS Code 打开仓库，直接从第三行开始。

```powershell
git clone https://github.com/luckily268/MiniSkydive.git
cd MiniSkydive
.\windows\install_windows.bat
.\windows\preview.bat
```

**离线预览** 使用模拟任务，可以调试悬浮球、声波和中文面板。它不会启动后端、采集屏幕或麦克风、访问模型或执行桌面操作。预览设置仅在当前窗口生效。

要测试真实指令，退出预览后运行以下命令。源码版首次使用本地语音时，如果没有缓存，会尝试下载 SenseVoice 模型。

```powershell
.\windows\start_windows.bat
```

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
