import AppKit
import MiniSkydiveKit
import SwiftUI

struct SettingsWindowView: View {
    @ObservedObject var vm: MiniSkydiveViewModel

    enum SectionTab: String, CaseIterable, Identifiable {
        case api = "API & Model"
        case general = "General"
        case permissions = "Permissions"
        case shortcuts = "Shortcuts"

        var id: String { rawValue }
        var title: String { L10n.t(rawValue) }
        var icon: (String, Color) {
            switch self {
            case .api: return ("key.horizontal.fill", MSDesign.sky)
            case .general: return ("gearshape.fill", .gray)
            case .permissions: return ("lock.fill", MSDesign.emerald)
            case .shortcuts: return ("command", .gray)
            }
        }
    }

    @State private var selectedTab: SectionTab? = .api
    @State private var uiLanguage: String = L10n.preference

    var body: some View {
        NavigationSplitView {
            List(SectionTab.allCases, selection: $selectedTab) { tab in
                Label {
                    Text(tab.title).font(.system(size: 13))
                } icon: {
                    Image(systemName: tab.icon.0)
                        .font(.system(size: 10, weight: .semibold))
                        .foregroundStyle(.white)
                        .frame(width: 20, height: 20)
                        .background(RoundedRectangle(cornerRadius: 5).fill(tab.icon.1.opacity(0.85)))
                }
                .tag(tab)
            }
            .navigationSplitViewColumnWidth(170)
        } detail: {
            Group {
                switch selectedTab ?? .api {
                case .api: apiTab
                case .general: generalTab
                case .permissions: permissionsTab
                case .shortcuts: shortcutsTab
                }
            }
            .formStyle(.grouped)
            .toggleStyle(IndigoSwitchStyle())
        }
        .tint(MSDesign.indigo)
        .frame(width: 680, height: 500)
        .id(vm.languageRevision)
        .onAppear {
            vm.refreshPermissions()
            Task { await vm.syncConfigFromBackend() }
        }
    }

    private var apiTab: some View {
        Form {
            Section(L10n.t("Vision Reasoning LLM & Realtime API")) {
                Picker(L10n.t("Protocol"), selection: $vm.llmDialect) {
                    Text(L10n.t("HTTP VLM")).tag("deepseek")
                    Text(L10n.t("OpenAI Realtime")).tag("openai_realtime")
                    Text(L10n.t("Gemini Live")).tag("gemini_live")
                }
                .pickerStyle(.segmented)
                TextField(L10n.t(vm.llmDialect == "deepseek" ? "API Base URL" : "Realtime WebSocket URL (optional)"), text: $vm.llmBaseURL)
                    .font(.system(.body, design: .monospaced))
                TextField(L10n.t(vm.llmDialect == "deepseek" ? "Vision Model" : "Realtime Model ID"), text: $vm.llmModel)
                    .font(.system(.body, design: .monospaced))
                HStack {
                    SecureField(
                        L10n.t(vm.hasSavedLLMToken ? "Saved (enter to replace)" : "API Key (sk-...)"),
                        text: $vm.llmTokenInput
                    )
                    .font(.system(.body, design: .monospaced))
                    if vm.hasSavedLLMToken {
                        Button(L10n.t("Clear")) { vm.applyConfig(clearLLMToken: true) }
                    }
                }
            }

            Section(L10n.t("Speech Recognition")) {
                Picker(L10n.t("Engine"), selection: $vm.asrMode) {
                    Text(L10n.t("Local")).tag("local")
                    Text(L10n.t("Custom API")).tag("http")
                }
                .pickerStyle(.segmented)

                if vm.asrMode == "local" {
                    Text(L10n.t("On-device speech recognition — works offline with no API key required."))
                        .font(.callout)
                        .foregroundStyle(.secondary)
                } else {
                    TextField(L10n.t("ASR Endpoint"), text: $vm.asrEndpoint)
                        .font(.system(.body, design: .monospaced))
                    TextField(L10n.t("ASR Model"), text: $vm.asrModel)
                        .font(.system(.body, design: .monospaced))
                    HStack {
                        SecureField(
                            L10n.t(vm.hasSavedASRToken ? "Saved (enter to replace)" : "API Key"),
                            text: $vm.asrTokenInput
                        )
                        .font(.system(.body, design: .monospaced))
                        if vm.hasSavedASRToken {
                            Button(L10n.t("Clear")) { vm.applyConfig(clearASRToken: true) }
                        }
                    }
                }
            }

            Section {
                HStack {
                    if let banner = vm.configBanner {
                        Text(banner)
                            .foregroundStyle(banner.hasPrefix("Saved") || banner.hasPrefix(L10n.t("Saved")) ? .green : .red)
                    }
                    Spacer()
                    Button(vm.isSavingConfig ? "Applying…" : "Save & Apply") {
                        vm.applyConfig()
                    }
                    .buttonStyle(.borderedProminent)
                    .disabled(vm.isSavingConfig)
                }
            }
        }
    }

    private var generalTab: some View {
        Form {
            Section(L10n.t("Only My Voice (Speaker Gate)")) {
                Toggle(L10n.t("Only act on my voice"), isOn: $vm.speakerEnabled)
                HStack {
                    Text(L10n.t(vm.speakerHasProfile ? "Status: voice enrolled" : "Status: not enrolled"))
                        .foregroundStyle(vm.speakerHasProfile ? .green : .secondary)
                    Spacer()
                    if vm.speakerRecording {
                        Button(L10n.t(vm.speakerEnrolling ? "Uploading…" : "Finish recording")) {
                            vm.finishSpeakerRecording()
                        }
                        .buttonStyle(.borderedProminent)
                        .disabled(vm.speakerEnrolling)
                    } else {
                        Button(L10n.t("Record my voice (5s)")) {
                            vm.startSpeakerRecording()
                            DispatchQueue.main.asyncAfter(deadline: .now() + 5.0) {
                                if vm.speakerRecording { vm.finishSpeakerRecording() }
                            }
                        }
                    }
                }
                HStack {
                    Text(L10n.t("Model"))
                        .font(.callout)
                    Picker("", selection: $vm.speakerModel) {
                        Text(L10n.t("ERes2NetV2 (best for short speech)")).tag("eres2netv2")
                        Text(L10n.t("CAM++ (lightweight)")).tag("campplus")
                    }
                    .labelsHidden()
                    .pickerStyle(.menu)
                }
                Text(L10n.t("Switching the model requires re-enrolling your voice (voiceprints differ between models)."))
                    .font(.caption)
                    .foregroundStyle(.secondary)
                HStack {
                    Text(L10n.t("Similarity threshold: %.2f", vm.speakerThreshold))
                        .font(.callout)
                    Slider(value: $vm.speakerThreshold, in: 0.45...0.85, step: 0.01)
                }
                if let err = vm.speakerEnrollError {
                    Text(err)
                        .font(.caption)
                        .foregroundStyle(.red)
                } else if !vm.speakerStatusText.isEmpty {
                    Text(vm.speakerStatusText)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                Text(L10n.t("Records one 5-second clip of your voice with the current microphone and stores only a voiceprint (numbers), not the audio. Others' speech is dropped before transcription."))
                    .font(.caption)
                    .foregroundStyle(.secondary)
                VStack(alignment: .leading, spacing: 4) {
                    Text(L10n.t("Recommended reading (optional)"))
                        .font(.caption.weight(.semibold))
                    Text(L10n.t("Reading this aloud gives a fuller, more stable voiceprint. Any speech also works."))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                    Text(L10n.t("Speaker enrollment script (zh)"))
                        .font(.callout)
                        .textSelection(.enabled)
                    Text(L10n.t("Speaker enrollment script (en)"))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .textSelection(.enabled)
                }
                .padding(8)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(RoundedRectangle(cornerRadius: 8).fill(Color.secondary.opacity(0.10)))
                if vm.speakerHasProfile {
                    Button(L10n.t("Clear voice profile"), role: .destructive) {
                        vm.clearSpeakerProfile()
                    }
                    .font(.caption)
                }
            }

            Section(L10n.t("Language")) {
                Picker(L10n.t("Interface Language"), selection: $uiLanguage) {
                    Text(L10n.t("Follow System")).tag("auto")
                    Text("简体中文").tag("zh")
                    Text("English").tag("en")
                }
                .pickerStyle(.segmented)
                .onChange(of: uiLanguage) { value in
                    L10n.preference = value
                    vm.languageRevision += 1
                    vm.refreshMenus()
                }
            }

            Section(L10n.t("Runtime Connection")) {
                TextField(L10n.t("Backend WebSocket URL"), text: $vm.brainWSURL)
                    .font(.system(.body, design: .monospaced))
                HStack {
                    Text(L10n.t("Status: %@", vm.connection.rawValue.capitalized))
                        .foregroundStyle(.secondary)
                    Spacer()
                    Button(L10n.t("Reconnect")) { vm.bootAndConnect() }
                }
            }

            Section(L10n.t("Control Target (Desktop & Phone)")) {
                Picker(L10n.t("Target Device"), selection: Binding(
                    get: { vm.deviceTarget },
                    set: { vm.applyDeviceTarget(target: $0) }
                )) {
                    Text(L10n.t("macOS Desktop")).tag("auto")
                    Text(L10n.t("Android Phone (ADB)")).tag("android")
                }
                .pickerStyle(.segmented)

                if vm.deviceTarget == "android" {
                    HStack {
                        TextField(L10n.t("ADB Serial (blank = auto first USB/Wi-Fi phone)"), text: $vm.adbSerial)
                            .font(.system(.body, design: .monospaced))
                            .onSubmit { vm.applyDeviceTarget() }
                        Button(L10n.t("Refresh ADB")) {
                            Task { await vm.syncDeviceFromBackend(scanADB: true) }
                        }
                        Button(L10n.t("Open Live Phone Mirror")) {
                            vm.openPhoneConsole()
                        }
                        .buttonStyle(.borderedProminent)
                    }
                    if !vm.adbDevices.isEmpty {
                        Text(L10n.t("Detected ADB devices: %@", vm.adbDevices.joined(separator: ", ")))
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    } else {
                        Text(L10n.t("Connect an Android phone with USB Debugging enabled (or `adb connect <ip>:5555`). Speak into your Mac mic to control the phone."))
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                }
            }

            Section(L10n.t("Behavior")) {
                Toggle(L10n.t("Allow desktop control (Drive mode)"), isOn: $vm.driveMode)
                Toggle(L10n.t("Show virtual AI cursor overlay"), isOn: $vm.virtualCursorEnabled)
                Toggle(L10n.t("Route short replies & transcripts to bottom captions"), isOn: $vm.routeRepliesToCaptions)
                Toggle(L10n.t("Let model see MiniSkydive's own windows"), isOn: $vm.letModelSeeOwnWindow)
            }
        }
    }

    private var permissionsTab: some View {
        Form {
            Section(L10n.t("macOS Privacy & Security")) {
                permissionRow(
                    title: L10n.t("Screen Recording"),
                    detail: L10n.t("Required for live vision context and proactive screen watch."),
                    granted: vm.hasScreenPermission,
                    action: { vm.requestScreenPermission() }
                )
                permissionRow(
                    title: L10n.t("Accessibility"),
                    detail: L10n.t("Required to click, type, scroll, and execute shortcuts on macOS."),
                    granted: vm.hasAccessibilityPermission,
                    action: { vm.requestAccessibilityPermission() }
                )
                permissionRow(
                    title: L10n.t("Microphone"),
                    detail: L10n.t("Required for 7×24 real-time streaming voice input."),
                    granted: vm.hasMicPermission,
                    action: { vm.requestMicPermission() }
                )
            }

            Section {
                HStack(spacing: 12) {
                    Button(L10n.t("Refresh Status")) {
                        vm.refreshPermissions()
                    }
                    Button(L10n.t("Relaunch App")) {
                        vm.relaunchApp()
                    }
                    Button(L10n.t("Reset Permissions & Relaunch")) {
                        vm.resetPermissionsAndRelaunch()
                    }
                }
                Text(L10n.t("Tip: After replacing MiniSkydive with a newer build, if a switch in System Settings already shows ON but isn't recognized, select MiniSkydive, click '−' to remove it, then '+' to re-add it."))
                Text(L10n.t("If the permission switch shows ON but the app still asks for access, click here to clear the stale grant and re-authorize once."))
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
    }

    private func permissionRow(title: String, detail: String, granted: Bool, action: @escaping () -> Void) -> some View {
        HStack {
            VStack(alignment: .leading, spacing: 2) {
                Text(title).font(.headline)
                Text(detail).font(.caption).foregroundStyle(.secondary)
            }
            Spacer()
            if granted {
                Label(L10n.t("Granted"), systemImage: "checkmark.circle.fill")
                    .foregroundStyle(.green)
            } else {
                Button(L10n.t("Grant…"), action: action)
                    .buttonStyle(.borderedProminent)
            }
        }
    }

    private var shortcutsTab: some View {
        Form {
            Section(L10n.t("Global Shortcuts")) {
                shortcutRow("⌃Space", L10n.t("Mute / resume 7×24 live voice listening"))
                shortcutRow("⌥Space", L10n.t("Show or hide the Floating Companion Bar"))
                shortcutRow("⌥D", L10n.t("Toggle interactive Metal screen drawing mode"))
                shortcutRow("Esc", L10n.t("Clear screen ink / stop the current task"))
                shortcutRow("Esc × 2", L10n.t("Pause 7×24 voice & screen watch immediately"))
            }
        }
    }

    private func shortcutRow(_ keys: String, _ desc: String) -> some View {
        HStack {
            Text(keys)
                .font(.system(.body, design: .monospaced).weight(.semibold))
                .frame(width: 90, alignment: .leading)
            Text(desc)
                .foregroundStyle(.secondary)
        }
    }
}
