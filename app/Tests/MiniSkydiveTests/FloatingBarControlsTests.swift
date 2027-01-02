import AppKit
import Carbon.HIToolbox
import Foundation
import Testing
@testable import MiniSkydiveKit

@Suite("macOS floating bar controls")
struct FloatingBarControlsTests {
    @Test func restoreBarOnSecondaryDisplay() {
        let primary = CGRect(x: 0, y: 0, width: 1440, height: 900)
        let secondary = CGRect(x: -1280, y: 0, width: 1280, height: 800)
        let size = CGSize(width: 596, height: 86)
        let saved = CGPoint(x: -950, y: 170)
        #expect(FloatingBarPlacement.origin(for: saved, size: size, primary: primary, displays: [primary, secondary]) == saved)
        #expect(FloatingBarPlacement.origin(for: saved, size: size, primary: primary, displays: [primary]) == CGPoint(x: 422, y: 18))
    }

    @Test func clampPartiallyVisibleBar() {
        let display = CGRect(x: 0, y: 0, width: 1440, height: 900)
        let origin = FloatingBarPlacement.origin(
            for: CGPoint(x: 1200, y: 880), size: CGSize(width: 596, height: 86),
            primary: display, displays: [display]
        )
        #expect(origin == CGPoint(x: 844, y: 814))
    }

    @Test func expandingDrawerStaysOnBarsDisplay() {
        let lower = CGRect(x: 0, y: 0, width: 1440, height: 900)
        let upper = CGRect(x: 0, y: 900, width: 1440, height: 900)
        let origin = FloatingBarPlacement.origin(
            for: CGPoint(x: 600, y: 800), size: CGSize(width: 596, height: 350),
            primary: lower, displays: [lower, upper], anchorSize: CGSize(width: 596, height: 86)
        )
        #expect(origin == CGPoint(x: 600, y: 550))
    }

    @Test func recordAndPersistModifiedShortcut() throws {
        let event = try #require(keyEvent(kVK_ANSI_K, [.control, .option], "k"))
        let shortcut = try #require(GlobalShortcut(event: event))
        #expect(shortcut.displayName == "⌃⌥K")
        let encoded = try JSONEncoder().encode([GlobalHotkeyAction.toggleVoice: shortcut])
        let restored = try JSONDecoder().decode([GlobalHotkeyAction: GlobalShortcut].self, from: encoded)
        #expect(restored[.toggleVoice] == shortcut)
        #expect(!shortcut.matches(GlobalHotkeyAction.toggleVoice.defaultShortcut))
    }

    @Test func rejectTypingKeysAndReserveEscape() throws {
        let bare = try #require(keyEvent(kVK_ANSI_K, [], "k"))
        let escape = try #require(keyEvent(kVK_Escape, [.control], "\u{1B}"))
        #expect(GlobalShortcut(event: bare) == nil)
        #expect(GlobalShortcut(event: escape) == nil)
    }

    @Test func doubleTapPreservesExistingShortcutAndStorage() throws {
        let defaults = GlobalHotkeyAction.toggleBar.defaultShortcut
        let legacy = try JSONEncoder().encode(defaults)
        #expect(!String(decoding: legacy, as: UTF8.self).contains("doubleTap"))
        var binding = try JSONDecoder().decode(GlobalShortcut.self, from: legacy)
        #expect(binding.doubleTap == nil)
        binding.doubleTap = .option
        let data = try JSONEncoder().encode([GlobalHotkeyAction.toggleBar: binding])
        let saved = try JSONDecoder().decode([GlobalHotkeyAction: GlobalShortcut].self, from: data)
        #expect(saved[.toggleBar]?.doubleTap == .option)
        #expect(saved[.toggleBar]?.matches(defaults) == true)
    }

    @Test func doubleTapFiresOnceOnSecondRelease() throws {
        let keys: [(Int, NSEvent.ModifierFlags, ModifierDoubleTap.Key)] = [
            (kVK_Option, .option, .option), (kVK_RightControl, .control, .control),
            (kVK_Shift, .shift, .shift), (kVK_RightCommand, .command, .command),
        ]
        for (code, flag, expected) in keys {
            var taps = ModifierDoubleTap()
            for t in [1.0, 1.2, 1.4] {
                let down = try flagsChanged(code, flag, t)
                let up = try flagsChanged(code, [], t + 0.05)
                #expect(taps.record(down) == nil)
                #expect(taps.record(up) == (t == 1.2 ? expected : nil))
            }
        }
    }

    @Test func doubleTapRejectsInterruptedOrSlowPresses() throws {
        let down = try flagsChanged(kVK_Option, .option, 1)
        let up = try flagsChanged(kVK_Option, [], 1.05)
        let next = try flagsChanged(kVK_Option, .option, 1.2)
        let end = try flagsChanged(kVK_Option, [], 1.25)
        let letter = try #require(keyEvent(kVK_ANSI_D, [.option], "d"))
        let click = try #require(
            NSEvent.mouseEvent(
                with: .leftMouseDown, location: .zero, modifierFlags: [], timestamp: 1.1, windowNumber: 0,
                context: nil, eventNumber: 1, clickCount: 1, pressure: 1
            )
        )
        let sequences = try [
            [down, up, flagsChanged(kVK_RightOption, .option, 1.2), flagsChanged(kVK_RightOption, [], 1.25)],
            [down, up, click, next, end],
            [down, up, next, letter, end],
            [down, up, next, flagsChanged(kVK_Shift, [.option, .shift], 1.22), end],
            [down, flagsChanged(kVK_Option, [], 1.6), flagsChanged(kVK_Option, .option, 1.7), flagsChanged(kVK_Option, [], 1.8)],
            [down, up, flagsChanged(kVK_Option, .option, 1.6), flagsChanged(kVK_Option, [], 1.7)],
        ]
        for events in sequences {
            var taps = ModifierDoubleTap()
            for event in events { #expect(taps.record(event) == nil) }
        }
    }

    private func flagsChanged(_ code: Int, _ flags: NSEvent.ModifierFlags, _ time: TimeInterval) throws -> NSEvent {
        try #require(
            NSEvent.keyEvent(
                with: .flagsChanged, location: .zero, modifierFlags: flags, timestamp: time, windowNumber: 0,
                context: nil, characters: "", charactersIgnoringModifiers: "", isARepeat: false, keyCode: UInt16(code)
            )
        )
    }

    private func keyEvent(_ keyCode: Int, _ flags: NSEvent.ModifierFlags, _ characters: String) -> NSEvent? {
        NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: flags, timestamp: 0, windowNumber: 0,
                         context: nil, characters: characters, charactersIgnoringModifiers: characters,
                         isARepeat: false, keyCode: UInt16(keyCode))
    }
}
