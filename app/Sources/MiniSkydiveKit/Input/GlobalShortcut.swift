import AppKit
import Carbon.HIToolbox

public enum GlobalHotkeyAction: UInt32, CaseIterable, Codable {
    case toggleVoice = 1
    case toggleBar = 2
    case toggleDraw = 3

    public var defaultShortcut: GlobalShortcut {
        switch self {
        case .toggleVoice: return GlobalShortcut(keyCode: kVK_Space, modifiers: controlKey, key: "Space")
        case .toggleBar: return GlobalShortcut(keyCode: kVK_Space, modifiers: optionKey, key: "Space")
        case .toggleDraw: return GlobalShortcut(keyCode: kVK_ANSI_D, modifiers: optionKey, key: "D")
        }
    }
}

public struct GlobalShortcut: Codable, Equatable {
    public let keyCode: UInt32
    public let modifiers: UInt32
    public let key: String
    public var doubleTap: ModifierDoubleTap.Key?

    fileprivate init(keyCode: Int, modifiers: Int, key: String) {
        self.keyCode = UInt32(keyCode)
        self.modifiers = UInt32(modifiers)
        self.key = key
    }

    public init?(event: NSEvent) {
        guard event.type == .keyDown, !event.isARepeat,
              event.keyCode != MiniSkydiveConstants.escapeKeyCode else { return nil }
        let flags = event.modifierFlags
        guard !flags.intersection([.control, .option, .command]).isEmpty else { return nil }

        let keyCode = Int(event.keyCode)
        let chars = event.characters(byApplyingModifiers: []) ?? event.charactersIgnoringModifiers ?? ""
        let key = Self.namedKeys[keyCode] ?? chars.uppercased()
        guard !key.isEmpty, !key.unicodeScalars.contains(where: CharacterSet.controlCharacters.contains) else { return nil }
        let modifiers = Self.modifierKeys.reduce(0) { value, modifier in
            flags.contains(modifier.flag) ? value | modifier.carbon : value
        }
        self.init(keyCode: keyCode, modifiers: modifiers, key: key)
    }

    public var displayName: String {
        Self.modifierKeys.compactMap { modifiers & UInt32($0.carbon) != 0 ? $0.symbol : nil }.joined() + key
    }

    public func matches(_ other: GlobalShortcut) -> Bool {
        keyCode == other.keyCode && modifiers == other.modifiers
    }

    private static let modifierKeys: [(flag: NSEvent.ModifierFlags, carbon: Int, symbol: String)] = [
        (.control, controlKey, "⌃"), (.option, optionKey, "⌥"),
        (.shift, shiftKey, "⇧"), (.command, cmdKey, "⌘"),
    ]

    private static let namedKeys: [Int: String] = [
        kVK_Space: "Space", kVK_Tab: "Tab", kVK_Return: "Return", kVK_Delete: "Delete",
        kVK_ForwardDelete: "Forward Delete", kVK_Home: "Home", kVK_End: "End",
        kVK_PageUp: "Page Up", kVK_PageDown: "Page Down", kVK_LeftArrow: "←",
        kVK_RightArrow: "→", kVK_UpArrow: "↑", kVK_DownArrow: "↓",
        kVK_F1: "F1", kVK_F2: "F2", kVK_F3: "F3", kVK_F4: "F4", kVK_F5: "F5", kVK_F6: "F6",
        kVK_F7: "F7", kVK_F8: "F8", kVK_F9: "F9", kVK_F10: "F10", kVK_F11: "F11", kVK_F12: "F12",
        kVK_F13: "F13", kVK_F14: "F14", kVK_F15: "F15", kVK_F16: "F16", kVK_F17: "F17",
        kVK_F18: "F18", kVK_F19: "F19", kVK_F20: "F20", kVK_ANSI_KeypadEnter: "Keypad Enter",
    ]
}

/// Recognize two short, isolated presses of the same physical modifier.
public struct ModifierDoubleTap {
    public enum Key: String, Codable {
        case option = "Option"
        case control = "Control"
        case shift = "Shift"
        case command = "Command"
    }

    public static let events: NSEvent.EventTypeMask = [
        .flagsChanged, .keyDown, .leftMouseDown, .rightMouseDown, .otherMouseDown, .scrollWheel,
    ]
    private var press: (code: UInt16, time: TimeInterval)?
    private var lastTap: (code: UInt16, time: TimeInterval)?
    private static let interval = 0.45

    public init() {}

    public mutating func record(_ event: NSEvent) -> Key? {
        guard event.type == .flagsChanged,
            event.cgEvent?.getIntegerValueField(.eventSourceUserData) != MiniSkydiveConstants.syntheticEventTag
        else {
            self = Self()
            return nil
        }
        let code = event.keyCode
        let key: Key
        let flag: NSEvent.ModifierFlags
        switch Int(code) {
        case kVK_Option, kVK_RightOption: (key, flag) = (.option, .option)
        case kVK_Control, kVK_RightControl: (key, flag) = (.control, .control)
        case kVK_Shift, kVK_RightShift: (key, flag) = (.shift, .shift)
        case kVK_Command, kVK_RightCommand: (key, flag) = (.command, .command)
        default:
            self = Self()
            return nil
        }

        let flags = event.modifierFlags.intersection([.option, .control, .shift, .command, .function])
        if flags == flag && press == nil {
            press = (code, event.timestamp)
            return nil
        }
        guard flags.isEmpty, let down = press, down.code == code,
            (0...Self.interval).contains(event.timestamp - down.time)
        else {
            self = Self()
            return nil
        }
        press = nil
        if let lastTap, lastTap.code == code, (0...Self.interval).contains(event.timestamp - lastTap.time) {
            self.lastTap = nil
            return key
        }
        lastTap = (code, event.timestamp)
        return nil
    }
}
