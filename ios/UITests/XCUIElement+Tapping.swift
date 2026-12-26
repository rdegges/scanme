import XCTest

/// Taps that come right after a sheet closes or a screen is pushed or popped. On slow hosted
/// runners the target can already exist while the transition still covers it. A plain `tap()`
/// then finds no hit point ({-1,-1}) and fails, or the tap lands on the closing sheet.
extension TimeInterval {
    /// How long to wait for a screen, sheet, or list row that appears after a transition and a
    /// round trip to the fake API, such as a created event showing in the list. The app-launch
    /// waits already use 10 s. Hosted runners ran the same tests up to 1.5 times slower than
    /// usual in two runs, and waits of 5 s on these
    /// steps failed there. A wait for something that should not appear stays short.
    /// `tapWhenHittable`, `waitUntilHittable`, and the typing helpers' focus waits use it by default.
    static let screenTransition: TimeInterval = 10

    /// How long to wait for a count, tile, or standing to read its expected value after a pull from
    /// the fake API. Hosted macos-26 runners ran 1.6 to 1.9 times slower than the shard budget
    /// in five runs,
    /// and fixed waits of 5 s on these reads ran out with the label already correct. Waits that assert
    /// something does not happen, or that a result is prompt, keep their own short windows.
    static let dataSettled: TimeInterval = 15
}

extension XCUIElement {
    /// Waits until this element exists and is hittable, then taps it once. If it never becomes
    /// hittable within `timeout` (`.screenTransition` by default), it fails the test at the
    /// caller's line and does not tap. Unlike `tap()`, it does not scroll an off-screen element
    /// into view first.
    func tapWhenHittable(timeout: TimeInterval = .screenTransition,
                         file: StaticString = #filePath, line: UInt = #line) {
        guard waitUntilHittable(timeout: timeout, file: file, line: line) else { return }
        self.tap()
    }

    /// Polls `isHittableNow` until it is true, for up to `timeout`. Fails the test at the caller's
    /// line if the element never becomes hittable. Use this, not a predicate on `isHittable`.
    /// While it waits, it closes the system's slide-to-type tip, which can cover the keyboard.
    func waitUntilHittable(timeout: TimeInterval = .screenTransition,
                           file: StaticString = #filePath, line: UInt = #line) -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while !isHittableNow {
            guard Date() < deadline else {
                XCTFail("\(self) did not become hittable within \(Int(timeout)) s", file: file, line: line)
                return false
            }
            if XCUIApplication().closeSlideToTypeTip() { continue }
            RunLoop.current.run(until: Date().addingTimeInterval(0.5))
        }
        return true
    }

    /// `isHittable`, but false instead of a test failure while the element is missing or has no
    /// frame. While a sheet covers an element, its frame can read {{inf, inf}, {0, 0}} (run
    /// 51741801985). Reading `isHittable` then fails with "Failed to determine hittability ...
    /// Activation point invalid". XCUITest failures like that one stop the test, even inside
    /// `XCTExpectFailure`, so they cannot be caught and polled through.
    /// So read the frame from a snapshot first: `snapshot()` throws instead of failing the test.
    var isHittableNow: Bool {
        guard let frame = try? snapshot().frame, !frame.isEmpty, !frame.isInfinite else { return false }
        return isHittable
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
    /// On a new hosted simulator, iOS shows its one-time "slide to type" tip in place of the
    /// keyboard. The tip hides the keys and the keyboard toolbar, so a toolbar Done button never
    /// becomes hittable (run 51892825883). The tip is not part of the app, and the app has no
    /// button named "Continue". If the tip's Continue button is showing, this taps it and
    /// returns true.
    @discardableResult
    func closeSlideToTypeTip() -> Bool {
        let close = buttons["Continue"]
        guard close.isHittableNow else { return false }
        close.tap()
        return true
    }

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
