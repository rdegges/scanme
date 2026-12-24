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

    /// How long to wait for a count, tile, or standing to read its expected value after a pull from
    /// the fake API. Hosted macos-26 runners ran 1.6 to 1.9 times slower than the shard budget
    /// (snyk-internal/scanme runs 49636228527, 47655531103, 45360352690, 41925315626 and 49501977900),
    /// and fixed waits of 5 s on these reads ran out with the label already correct. Waits that assert
    /// something does not happen, or that a result is prompt, keep their own short windows.
    static let dataSettled: TimeInterval = 15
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

extension XCUIApplication {
    /// Opens the event the create-event sheet just made. It waits for the event's name in the list
    /// and taps it only once it is hittable, so the tap cannot land while the sheet dismissal and
    /// the list update are still settling and the sheet covers the row.
    func openCreatedEvent(_ name: String, file: StaticString = #filePath, line: UInt = #line) {
        let row = staticTexts[name]
        XCTAssertTrue(row.waitForExistence(timeout: .screenTransition),
                      "Created event did not appear in the list.", file: file, line: line)
        row.tapWhenHittable(timeout: .screenTransition, file: file, line: line)
    }
}
