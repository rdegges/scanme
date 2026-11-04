import XCTest

/// Taps that come right after a sheet closes or a screen is pushed or popped. On slow hosted
/// runners the target can already exist while the transition still covers it. A plain `tap()`
/// then finds no hit point ({-1,-1}) and fails, or the tap lands on the closing sheet.
extension TimeInterval {
    /// How long to wait for a screen, sheet, or list row that appears after a transition and a
    /// round trip to the fake API, such as a created event showing in the list. The app-launch
    /// waits already use 10 s. Hosted runners ran the same tests up to 1.5 times slower than
    /// usual (snyk-internal/scanme runs 41773314802 and 41782054069), and waits of 5 s on these
    /// steps failed there. A wait for something that should not appear stays short.
    static let screenTransition: TimeInterval = 10
}

extension XCUIElement {
    /// Waits until this element exists and is hittable, then taps it once. If it never becomes
    /// hittable within `timeout`, it fails the test at the caller's line and does not tap.
    /// Unlike `tap()`, it does not scroll an off-screen element into view first.
    func tapWhenHittable(timeout: TimeInterval = 5, file: StaticString = #filePath, line: UInt = #line) {
        guard waitUntil(Self.hittable, "become hittable", timeout: timeout, file: file, line: line) else { return }
        self.tap()
    }
}

extension XCUIElement {
    /// True once this element reports itself selected, polling for up to `timeout`.
    func waitForSelected(timeout: TimeInterval) -> Bool {
        let predicate = NSPredicate(format: "exists == true AND isSelected == true")
        if predicate.evaluate(with: self) { return true }
        let met = XCTNSPredicateExpectation(predicate: predicate, object: self)
        return XCTWaiter().wait(for: [met], timeout: timeout) == .completed
    }
}
