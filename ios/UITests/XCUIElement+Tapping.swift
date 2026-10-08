import XCTest

/// Taps that come right after a sheet closes or a screen is pushed or popped. On slow hosted
/// runners the target can already exist while the transition still covers it. A plain `tap()`
/// then finds no hit point ({-1,-1}) and fails, or the tap lands on the closing sheet.
extension XCUIElement {
    /// Waits until this element exists and is hittable, then taps it once. If it never becomes
    /// hittable within `timeout`, it fails the test at the caller's line and does not tap.
    /// Unlike `tap()`, it does not scroll an off-screen element into view first.
    func tapWhenHittable(timeout: TimeInterval = 5, file: StaticString = #filePath, line: UInt = #line) {
        guard waitUntil(Self.hittable, "become hittable", timeout: timeout, file: file, line: line) else { return }
        self.tap()
    }
}
