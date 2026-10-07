import XCTest

/// The only way UI tests type text. `typeText` fails at once with "Neither element nor any
/// descendant has keyboard focus" when focus has not landed yet, which happens on slow hosted
/// runners after a tap or a keyboard Next. These helpers wait for focus first.
extension XCUIElement {
    // Reading hasKeyboardFocus or isHittable on a missing element fails the test at once, and a
    // row that Next scrolls to can join the tree a moment late. So check `exists` first.
    private static let focused = "exists == true AND hasKeyboardFocus == true"
    private static let hittable = "exists == true AND isHittable == true"

    /// Types `text` once this element has keyboard focus, tapping it first if it is not focused.
    func focusAndType(_ text: String, file: StaticString = #filePath, line: UInt = #line) {
        if !NSPredicate(format: Self.focused).evaluate(with: self) { tap() }
        guard waitUntil(Self.focused, "get keyboard focus", file: file, line: line) else { return }
        self.typeText(text)
    }

    /// Taps `key` (such as the keyboard's Next key) to move focus to this element, then types
    /// `text` once focus arrives. It never taps this element, so the test still proves that the
    /// key moved focus.
    func typeAfterMovingFocus(with key: XCUIElement, _ text: String,
                              file: StaticString = #filePath, line: UInt = #line) {
        // A key tapped while it has no hit point (mid keyboard update) sends the tap nowhere.
        guard key.waitUntil(Self.hittable, "become hittable", file: file, line: line) else { return }
        key.tap()
        guard waitUntil(Self.focused, "get keyboard focus after tapping \(key)",
                        file: file, line: line) else { return }
        self.typeText(text)
    }

    /// Checks `format` at once, then polls it for up to `timeout`. Fails the test if it never holds.
    private func waitUntil(_ format: String, _ goal: String, timeout: TimeInterval = 5,
                           file: StaticString, line: UInt) -> Bool {
        let predicate = NSPredicate(format: format)
        if predicate.evaluate(with: self) { return true }
        let met = XCTNSPredicateExpectation(predicate: predicate, object: self)
        if XCTWaiter().wait(for: [met], timeout: timeout) == .completed { return true }
        XCTFail("\(self) did not \(goal) within \(Int(timeout)) s", file: file, line: line)
        return false
    }
}
