import AppKit
import Carbon.HIToolbox
import Foundation

/// Global Carbon shortcuts, optional modifier double taps and physical Esc safety controls.
public final class GlobalHotkeyMonitor {
    public var onToggleVoiceMute: (() -> Void)?
    public var onToggleFloatingBar: (() -> Void)?
    public var onToggleDrawMode: (() -> Void)?
    public var onEscapePressed: ((Bool) -> Void)? // isDoubleEscape

    private var eventHandlerRef: EventHandlerRef?
    private var hotKeyRefs: [EventHotKeyRef] = []
    private var keyMonitors: [Any] = []
    private var lastEscapeTime: TimeInterval = 0
    private var shortcuts: [GlobalHotkeyAction: GlobalShortcut] = [:]
    private var hasDoubleTaps: Bool { shortcuts.values.contains { $0.doubleTap != nil } }
    private var doubleTap = ModifierDoubleTap()
    private var isRecording = false

    private static let signature: OSType = 0x4D53_4B59 // 'MSKY'

    public init() {}

    deinit {
        stop()
    }

    public func start(shortcuts: [GlobalHotkeyAction: GlobalShortcut] = [:]) {
        stop()
        self.shortcuts = shortcuts
        installCarbonHandler()
        if eventHandlerRef != nil { _ = registerShortcuts(shortcuts) }
        installInputMonitors()
    }

    public func stop() {
        unregisterShortcuts()
        if let handler = eventHandlerRef {
            RemoveEventHandler(handler)
            eventHandlerRef = nil
        }
        for mon in keyMonitors {
            NSEvent.removeMonitor(mon)
        }
        keyMonitors.removeAll()
        doubleTap = ModifierDoubleTap()
        isRecording = false
        lastEscapeTime = 0
    }

    public func beginRecording() {
        doubleTap = ModifierDoubleTap()
        isRecording = true
        unregisterShortcuts()
    }

    /// Rebind immediately. Restore the previous bindings if a changed shortcut is unavailable.
    public func applyShortcuts(_ updated: [GlobalHotkeyAction: GlobalShortcut]) -> Bool {
        isRecording = false
        guard eventHandlerRef != nil else { return false }
        unregisterShortcuts()
        let failed = registerShortcuts(updated)
        let changed = failed.contains { action in
            let old = shortcuts[action] ?? action.defaultShortcut
            let new = updated[action] ?? action.defaultShortcut
            return !old.matches(new)
        }
        if changed {
            unregisterShortcuts()
            _ = registerShortcuts(shortcuts)
            return false
        }
        let wasListening = hasDoubleTaps
        shortcuts = updated
        doubleTap = ModifierDoubleTap()
        if wasListening != hasDoubleTaps {
            keyMonitors.forEach(NSEvent.removeMonitor)
            keyMonitors.removeAll()
            installInputMonitors()
        }
        return true
    }

    private func unregisterShortcuts() {
        for ref in hotKeyRefs { UnregisterEventHotKey(ref) }
        hotKeyRefs.removeAll()
    }

    private func installCarbonHandler() {
        var eventSpec = EventTypeSpec(
            eventClass: OSType(kEventClassKeyboard),
            eventKind: UInt32(kEventHotKeyPressed)
        )
        let selfPtr = Unmanaged.passUnretained(self).toOpaque()
        let status = InstallEventHandler(
            GetApplicationEventTarget(),
            { _, event, userData -> OSStatus in
                guard let userData, let event else { return noErr }
                let monitor = Unmanaged<GlobalHotkeyMonitor>.fromOpaque(userData).takeUnretainedValue()
                var hotKeyID = EventHotKeyID()
                let err = GetEventParameter(
                    event,
                    EventParamName(kEventParamDirectObject),
                    EventParamType(typeEventHotKeyID),
                    nil,
                    MemoryLayout<EventHotKeyID>.size,
                    nil,
                    &hotKeyID
                )
                guard err == noErr, hotKeyID.signature == GlobalHotkeyMonitor.signature else {
                    return OSStatus(eventNotHandledErr)
                }
                monitor.doubleTap = ModifierDoubleTap()
                if let action = GlobalHotkeyAction(rawValue: hotKeyID.id) {
                    monitor.perform(action)
                }
                return noErr
            },
            1,
            &eventSpec,
            selfPtr,
            &eventHandlerRef
        )
        if status != noErr { eventHandlerRef = nil }
    }

    private func registerShortcuts(_ bindings: [GlobalHotkeyAction: GlobalShortcut]) -> [GlobalHotkeyAction] {
        GlobalHotkeyAction.allCases.filter { action in
            let shortcut = bindings[action] ?? action.defaultShortcut
            let id = EventHotKeyID(signature: Self.signature, id: action.rawValue)
            var ref: EventHotKeyRef?
            guard RegisterEventHotKey(shortcut.keyCode, shortcut.modifiers, id, GetApplicationEventTarget(), 0, &ref) == noErr,
                  let ref else { return true }
            hotKeyRefs.append(ref)
            return false
        }
    }

    private func perform(_ action: GlobalHotkeyAction) {
        DispatchQueue.main.async { [weak self] in
            guard let self, !self.isRecording else { return }
            switch action {
            case .toggleVoice: self.onToggleVoiceMute?()
            case .toggleBar: self.onToggleFloatingBar?()
            case .toggleDraw: self.onToggleDrawMode?()
            }
        }
    }

    private func installInputMonitors() {
        let events: NSEvent.EventTypeMask = hasDoubleTaps ? ModifierDoubleTap.events : .keyDown
        let global = NSEvent.addGlobalMonitorForEvents(matching: events) { [weak self] event in
            self?.handleInput(event)
        }
        let local = NSEvent.addLocalMonitorForEvents(matching: events) { [weak self] event in
            if let self, !self.isRecording { self.handleInput(event) }
            return event
        }
        keyMonitors = [global, local].compactMap { $0 }
    }

    private func handleInput(_ event: NSEvent) {
        if !isRecording, let key = doubleTap.record(event),
            let action = shortcuts.first(where: { $0.value.doubleTap == key })?.key
        {
            perform(action)
        }
        guard event.type == .keyDown, event.keyCode == MiniSkydiveConstants.escapeKeyCode, !event.isARepeat else { return }
        if event.cgEvent?.getIntegerValueField(.eventSourceUserData) == MiniSkydiveConstants.syntheticEventTag {
            return
        }
        let now = ProcessInfo.processInfo.systemUptime
        let isDouble = (now - lastEscapeTime) <= 0.45
        lastEscapeTime = isDouble ? 0 : now
        DispatchQueue.main.async { [weak self] in
            self?.onEscapePressed?(isDouble)
        }
    }
}
