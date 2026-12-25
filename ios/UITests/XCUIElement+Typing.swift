import XCTest

/// The only way UI tests type text. `typeText` fails at once with "Neither element nor any
/// descendant has keyboard focus" when focus has not landed yet, which happens on slow hosted
/// runners after a tap or a keyboard Next. These helpers wait for focus first.
extension XCUIElement {
    // Reading hasKeyboardFocus on a missing element fails the test at once, and a row that Next
    // scrolls to can join the tree a moment late. So check `exists` first. Hittability has its own
    // wait, `waitUntilHittable` in XCUIElement+Tapping.swift.
    private static let focused = "exists == true AND hasKeyboardFocus == true"

    /// Types `text` once this element has keyboard focus. It never taps; the caller gives focus, so a tap that misses still fails the test.
    func typeOnceFocused(_ text: String, file: StaticString = #filePath, line: UInt = #line) {
        guard waitUntil(Self.focused, "get keyboard focus", file: file, line: line) else { return }
        self.typeText(text)
    }

    /// Taps `key` (such as the keyboard's Next key) to move focus to this element, then types
    /// `text` once focus arrives. It never taps this element, so the test still proves that the
    /// key moved focus.
    func typeAfterMovingFocus(with key: XCUIElement, _ text: String,
                              file: StaticString = #filePath, line: UInt = #line) {
        // A key tapped while it has no hit point (mid keyboard update) sends the tap nowhere.
        guard key.waitUntilHittable(file: file, line: line) else { return }
        key.tap()
        guard waitUntil(Self.focused, "get keyboard focus after tapping \(key)",
                        file: file, line: line) else { return }
        self.typeText(text)
    }

    /// True once this element's `value` equals `expected`, polling for up to `timeout`. A value
    /// read right after typing or tapping can still be the old one on a slow runner, because the
    /// app has not finished applying the input: in one CI run a field
    /// still held a partial value after 5 s and the whole text a moment later. The wait ends as
    /// soon as the value matches, so only a failing run pays for the long timeout. Unlike
    /// `waitUntil`, it does not fail the test, so the caller's assertion keeps its own message.
    func waitForValue(_ expected: String, timeout: TimeInterval = 20) -> Bool {
        let predicate = NSPredicate(format: "exists == true AND value == %@", expected)
        if predicate.evaluate(with: self) { return true }
        let met = XCTNSPredicateExpectation(predicate: predicate, object: self)
        return XCTWaiter().wait(for: [met], timeout: timeout) == .completed
    }

    /// Checks `format` at once, then polls it for up to `timeout`. Fails the test if it never holds.
    /// Do not pass it a predicate on `isHittable`: that read can fail the test instead of returning
    /// false. Use `waitUntilHittable` instead.
    func waitUntil(_ format: String, _ goal: String, timeout: TimeInterval = .screenTransition,
                   file: StaticString, line: UInt) -> Bool {
        let predicate = NSPredicate(format: format)
        if predicate.evaluate(with: self) { return true }
        let met = XCTNSPredicateExpectation(predicate: predicate, object: self)
        if XCTWaiter().wait(for: [met], timeout: timeout) == .completed { return true }
        XCTFail("\(self) did not \(goal) within \(Int(timeout)) s", file: file, line: line)
        return false
    }
}
