import Foundation

/// Lightweight Simplified-Chinese localization layer for the MiniSkydive macOS UI.
///
/// Usage: `L10n.t("Stop")` — the English string is the lookup key; when the app
/// runs on a Chinese system (`Locale.preferredLanguages` starts with "zh"), the
/// string from the embedded table is returned. Unknown keys fall back to English.
///
/// This keeps the SwiftUI views readable (English literals stay visible) while
/// adding a complete Chinese version without changing any layout logic.
enum L10n {
    private static let defaultsKey = "ms.uiLanguage"   // "auto" | "zh" | "en"

    /// System language preference is Chinese (zh / zh-CN / zh-Hans / zh-TW).
    static var systemIsChinese: Bool {
        let langs = Locale.preferredLanguages
        guard let first = langs.first else { return false }
        return first.lowercased().hasPrefix("zh")
    }

    /// Saved user choice: "auto" follows macOS, "zh"/"en" force a language.
    static var preference: String {
        get {
            if let forced = ProcessInfo.processInfo.environment["SKYDIVE_UI_LANG"]?.lowercased() {
                if forced.hasPrefix("zh") { return "zh" }
                if forced.hasPrefix("en") { return "en" }
            }
            return UserDefaults.standard.string(forKey: defaultsKey) ?? "auto"
        }
        set {
            UserDefaults.standard.set(newValue, forKey: defaultsKey)
        }
    }

    static var activeChinese: Bool {
        switch preference {
        case "zh": return true
        case "en": return false
        default: return systemIsChinese
        }
    }

    /// Translate a UI string.
    static func t(_ key: String) -> String {
        guard activeChinese else { return key }
        return zh[key] ?? key
    }

    /// Translate a format string with arguments, e.g. `L10n.t("Session Runs (%d)", vm.tasks.count)`.
    static func t(_ key: String, _ args: CVarArg...) -> String {
        let fmt = activeChinese ? (zh[key] ?? key) : key
        return String(format: fmt, arguments: args)
    }

    // MARK: - Simplified Chinese table (key == English UI text)
    static let zh: [String: String] = [
        // Floating bar — phase badge
        "OFFLINE": "离线",
        "SYNC": "同步中",
        "RETRY": "重试",
        "HEARING": "在听",
        "PAUSED": "已暂停",
        "LIVE": "运行中",
        "LISTENING": "聆听中",
        "ACTION": "执行中",
        "PLAN": "规划中",
        "THINK": "思考中",
        "SEARCH": "搜索中",
        "RECALL": "回忆中",
        "TOOL": "工具",
        "BASH": "终端",
        "IDLE": "空闲",
        "WORKING": "执行中",

        // Floating bar — controls
        "Stop": "停止",
        "Send": "发送",
        "Reconnect": "重连",
        "Allow Mic": "允许麦克风",
        "Grant": "授权",
        "Sound": "声音",
        "Retry": "重试",
        "Settings": "设置",
        "Relaunch": "重新启动",
        "Dismiss": "关闭",
        "Clear": "清除",
        "Quit": "退出",
        "Tool": "工具",
        "Pen": "画笔",
        "Marker": "马克笔",
        "Draw on Screen (⌥D)": "在屏幕上画 (⌥D)",
        "Captions for Replies": "回复显示字幕",
        "Clear Ink": "清除涂鸦",
        "All Settings...": "全部设置...",
        "Save & Apply": "保存并应用",
        "Applying…": "应用中…",
        "Full History": "完整历史",
        "No runs yet — speak or type below to get started.": "还没有记录——在下面说话或打字即可开始。",
        "Run again": "再运行一次",
        "ONLINE": "在线",
        "now": "刚刚",

        // Floating bar — placeholders & tooltips
        "Ask MiniSkydive…": "向 MiniSkydive 发指令…",
        "Ask MiniSkydive, or just speak…": "向 MiniSkydive 发指令，或直接说话…",
        "Click to pause 24/7 voice & vision (⌃Space)": "点击暂停全天候语音与视觉 (⌃Space)",
        "Click to start 24/7 voice & vision (⌃Space)": "点击开启全天候语音与视觉 (⌃Space)",
        "Stop current action (Esc)": "停止当前操作 (Esc)",
        "Screen ink and captions (⌥D to draw)": "屏幕涂鸦与字幕 (⌥D 开始画)",
        "API URL, Model & Token": "API 地址、模型与密钥",
        "Active & Recent Runs": "当前与最近任务",
        "Clear screen ink, labels and captions (Esc)": "清除屏幕涂鸦、标注与字幕 (Esc)",

        // Floating bar — permission / status strips
        "Microphone access required for live voice control.": "实时语音控制需要麦克风权限。",
        "Screen Recording required — enable MiniSkydive in System Settings (after an update, remove with '-' & re-add), then Relaunch.": "需要屏幕录制权限——请在系统设置中勾选 MiniSkydive（更新后先点“-”移除再重新添加），然后重新启动。",
        "No audio detected from the active microphone — check Sound Input or click Retry.": "当前麦克风没有声音——请检查声音输入，或点击“重试”。",
        "Accessibility required for desktop control — enable MiniSkydive in System Settings → Accessibility.": "桌面控制需要辅助功能权限——请在系统设置 → 辅助功能中开启 MiniSkydive。",
        "Microphone access denied — enable MiniSkydive in System Settings → Microphone, then Relaunch.": "麦克风权限被拒绝——请在系统设置 → 麦克风中开启 MiniSkydive，然后重新启动。",
        "Starting local runtime...": "正在启动本地运行时…",
        "Connecting…": "连接中…",
        "Connected": "已连接",
        "Reconnecting…": "重连中…",

        // Floating bar — drawers
        "OPEN API CONFIGURATION": "开放 API 配置",
        "SPEECH / ASR": "语音识别 / ASR",
        "LLM URL": "LLM 地址",
        "Model": "模型",
        "LLM Key": "LLM 密钥",
        "ASR URL": "ASR 地址",
        "ASR Model": "ASR 模型",
        "ASR Key": "ASR 密钥",
        "Saved (enter to replace)": "已保存（输入可替换）",
        "Built-in Local": "内置本地",
        "Remote API": "远程 API",
        "On-device speech recognition": "本机语音识别",
        "ACTIVE TASK": "当前任务",
        "RECENT RUNS": "最近任务",
        "LIVE VOICE": "实时语音",
        "MINISKYDIVE": "MINISKYDIVE",
        "⌃Space Voice · ⌥Space Show/Hide Bar · Esc×2 Pause": "⌃Space 语音 · ⌥Space 显示/隐藏栏 · Esc×2 暂停",
        "Saved & applied": "已保存并应用",

        // History window
        "Session Runs": "会话记录",
        "Session Runs (%d)": "会话记录（%d）",
        "Clear Finished": "清除已结束",
        "No Session History Yet": "还没有会话记录",
        "Speak or enter a request in the Floating Bar to see live tasks, memory recalls, bash runs, and execution notes here.": "在悬浮栏里说话或输入指令，这里会显示实时任务、记忆回忆、终端运行和执行记录。",
        "Run Again": "再次运行",
        "ACTIVE": "进行中",
        "DONE": "已完成",
        "STOPPED": "已停止",
        "FAILED": "失败",

        // Settings — tabs
        "API & Model": "API 与模型",
        "General": "通用",
        "Permissions": "权限",
        "Shortcuts": "快捷键",

        // Settings — API tab
        "Vision Reasoning LLM & Realtime API": "视觉推理 LLM 与实时 API",
        "Protocol": "协议",
        "HTTP VLM": "HTTP VLM",
        "OpenAI Realtime": "OpenAI Realtime",
        "Gemini Live": "Gemini Live",
        "API Base URL": "API 地址",
        "Realtime WebSocket URL (optional)": "实时 WebSocket 地址（可选）",
        "Vision Model": "视觉模型",
        "Realtime Model ID": "实时模型 ID",
        "API Key (sk-...)": "API 密钥 (sk-...)",
        "Speech Recognition": "语音识别",
        "Engine": "引擎",
        "Local": "本地",
        "Custom API": "自定义 API",
        "On-device speech recognition — works offline with no API key required.": "本机语音识别——离线可用，无需 API 密钥。",
        "ASR Endpoint": "ASR 接口地址",
        "API Key": "API 密钥",

        // Settings — Only My Voice section
        "Only My Voice (Speaker Gate)": "只听我的声音（声纹门禁）",
        "Only act on my voice": "只响应我的声音",
        "Status: voice enrolled": "状态：已录入声纹",
        "Status: not enrolled": "状态：未录入声纹",
        "Record my voice (5s)": "录制我的声音（5 秒）",
        "Finish recording": "结束录音",
        "Uploading…": "上传中…",
        "ERes2NetV2 (best for short speech)": "ERes2NetV2（短语音更强）",
        "CAM++ (lightweight)": "CAM++（更轻量）",
        "Switching the model requires re-enrolling your voice (voiceprints differ between models).": "切换模型后需要重新录制声纹（不同模型算出的声纹不通用）。",
        "Similarity threshold: %.2f": "相似度阈值：%.2f",
        "Records one 5-second clip of your voice with the current microphone and stores only a voiceprint (numbers), not the audio. Others' speech is dropped before transcription.": "用当前麦克风录 5 秒你的声音，只保存声纹（一串数字），不保存录音。别人的话会在转文字前被丢弃。",
        "Recommended reading (optional)": "推荐朗读文字（可选）",
        "Reading this aloud gives a fuller, more stable voiceprint. Any speech also works.": "照着念一遍，声纹更完整、更稳定；随便说点别的也行。",
        "Speaker enrollment script (zh)": "请把音量调到三成，打开音乐，查一下天气，提醒我开会。",
        "Speaker enrollment script (en)": "Open the music app, set the volume to thirty percent, and check tomorrow's weather for me.",
        "Enrollment tips": "建议：环境安静、正常语速、离麦克风 10–20 厘米；可以多录几段（最多 %d 段），每次 5 秒。",
        "Clear voice profile": "清除声纹",
        "Voice enrolled (%d)": "声纹已录入（%d 段）",
        "Enroll failed: %@": "录入失败：%@",
        "Voice profile cleared": "声纹已清除",

        // Settings — General tab
        "Runtime Connection": "运行时连接",
        "Backend WebSocket URL": "后端 WebSocket 地址",
        "Status: %@": "状态：%@",
        "Control Target (Desktop & Phone)": "控制目标（桌面与手机）",
        "Target Device": "目标设备",
        "macOS Desktop": "macOS 桌面",
        "Android Phone (ADB)": "安卓手机（ADB）",
        "ADB Serial (blank = auto first USB/Wi-Fi phone)": "ADB 序列号（留空 = 自动找第一台 USB/Wi-Fi 手机）",
        "Refresh ADB": "刷新 ADB",
        "Open Live Phone Mirror": "打开手机实时画面",
        "Detected ADB devices: %@": "检测到的 ADB 设备：%@",
        "Connect an Android phone with USB Debugging enabled (or `adb connect <ip>:5555`). Speak into your Mac mic to control the phone.": "连接一台开启 USB 调试的安卓手机（或执行 `adb connect <ip>:5555`）。对着 Mac 麦克风说话即可控制手机。",
        "Behavior": "行为",
        "Allow desktop control (Drive mode)": "允许桌面控制（驾驶模式）",
        "Show virtual AI cursor overlay": "显示 AI 虚拟光标",
        "Route short replies & transcripts to bottom captions": "把简短回复和转写显示为底部字幕",
        "Let model see MiniSkydive's own windows": "让模型看见 MiniSkydive 自己的窗口",

        // Settings — Permissions tab
        "macOS Privacy & Security": "macOS 隐私与安全",
        "Screen Recording": "屏幕录制",
        "Required for live vision context and proactive screen watch.": "实时视觉与主动屏幕监视需要此权限。",
        "Accessibility": "辅助功能",
        "Required to click, type, scroll, and execute shortcuts on macOS.": "在 macOS 上点击、输入、滚动和执行快捷键需要此权限。",
        "Microphone": "麦克风",
        "Required for 7×24 real-time streaming voice input.": "全天候实时语音输入需要此权限。",
        "Refresh Status": "刷新状态",
        "Relaunch App": "重新启动应用",
        "Reset Permissions & Relaunch": "重置权限并重新授权",
        "If the permission switch shows ON but the app still asks for access, click here to clear the stale grant and re-authorize once.": "如果权限开关显示已开但 App 仍要求授权，点这里清除旧授权记录，重新授权一次即可。",
        "Tip: After replacing MiniSkydive with a newer build, if a switch in System Settings already shows ON but isn't recognized, select MiniSkydive, click '−' to remove it, then '+' to re-add it.": "提示：用新版替换 MiniSkydive 后，如果系统设置里的开关显示已开却不生效，请选中 MiniSkydive，点“−”移除，再点“+”重新添加。",
        "Granted": "已授权",
        "Grant…": "去授权…",

        // Settings — Shortcuts tab
        "Global Shortcuts": "全局快捷键",
        "Mute / resume 7×24 live voice listening": "静音 / 恢复全天候实时语音监听",
        "Show or hide the Floating Companion Bar": "显示或隐藏悬浮栏",
        "Toggle interactive Metal screen drawing mode": "切换屏幕涂鸦模式",
        "Clear screen ink / stop the current task": "清除屏幕涂鸦 / 停止当前任务",
        "Pause 7×24 voice & screen watch immediately": "立即暂停全天候语音与屏幕监视",


        // relative time / misc
        "%dm": "%d分钟",
        "%dh": "%d小时",
        "Save failed: %@": "保存失败：%@",
        "Connecting to %@": "正在连接 %@",
        "Nothing recorded — check microphone permission.": "没有录到声音——请检查麦克风权限。",
        "Clear failed": "清除失败",
        "Voice enrolled (%d sample)": "声纹已录入（%d 段）",
        "Voice enrolled (%d samples)": "声纹已录入（%d 段）",

        "Saved": "已保存",
        "sk-...": "sk-...",
        "Language": "语言",
        "Interface Language": "界面语言",
        "Follow System": "跟随系统",
        "MiniSkydive Settings": "MiniSkydive 设置",
        "MiniSkydive Task History": "MiniSkydive 任务历史",
        "Idle": "空闲",
        "Listening": "聆听中",
        "Working": "执行中",
        "Paused": "已暂停",
        "Error": "出错",
        "MiniSkydive, %@": "MiniSkydive · %@",

        // Menus
        "Show / Hide Floating Bar (⌥Space)": "显示 / 隐藏悬浮栏 (⌥Space)",
        "Toggle Live Voice (⌃Space)": "切换实时语音 (⌃Space)",
        "Settings & API…": "设置与 API…",
        "Task History…": "任务历史…",
        "Quit MiniSkydive": "退出 MiniSkydive",
        "Edit": "编辑",
        "Undo": "撤销",
        "Redo": "重做",
        "Cut": "剪切",
        "Copy": "复制",
        "Paste": "粘贴",
        "Select All": "全选",
        "Settings…": "设置…",
    ]
}
