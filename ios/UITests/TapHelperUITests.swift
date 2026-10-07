import XCTest

/// Pins the contract of `tapWhenHittable` in XCUIElement+Tapping.swift (AI-3964): it taps exactly
/// once when the element is hittable, and when the element never becomes hittable it fails the
/// test loudly, within its timeout, at the caller's line, without tapping.
@MainActor
final class TapHelperUITests: XCTestCase {
    private var app: XCUIApplication!

    override func setUp() {
        // The failure-path test records an expected failure and then checks what the helper did
        // (and did not do) afterwards, so the test must keep running past that failure.
        continueAfterFailure = true
        XCUIDevice.shared.orientation = .portrait
    }

    /// Opted in is a switch: one tap turns it on, and a second tap would turn it off again.
    func testTapsOnceWhenHittable() {
        openCapture(event: "Tap Expo")
        app.buttons["capture.keyboardDone"].tapWhenHittable()
        XCTAssertTrue(app.keyboards.firstMatch.waitForNonExistence(timeout: 5))
        let optedIn = app.switches["Attendee opted in"]
        let control = optedIn.switches.firstMatch
        for _ in 0..<8 where !(control.exists && control.isHittable) { app.swipeUp() }
        XCTAssertEqual(optedIn.value as? String, "0", "precondition: Opted in must start off")
        control.tapWhenHittable()
        XCTAssertEqual(optedIn.value as? String, "1", "the helper did not tap Opted in exactly once")
    }

    /// A missing element and an element that a sheet covers both fail the test loudly, with the
    /// helper's own message, within the 5 s timeout, and without a tap that closes the sheet.
    func testFailsLoudlyWithoutTapping() {
        launch()
        let create = app.buttons["events.empty.create"]
        XCTAssertTrue(create.waitForExistence(timeout: 10))

        expectOnlyHelperFailure(containing: "did not become hittable within 5 s") {
            app.buttons["no.such.button"].tapWhenHittable()
        }

        create.tapWhenHittable()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: 5), "Create-event sheet did not appear.")
        XCTAssertTrue(create.exists && !create.isHittable, "precondition: the sheet must cover Create event")
        expectOnlyHelperFailure(containing: "did not become hittable within 5 s") {
            create.tapWhenHittable()
        }
        XCTAssertTrue(name.exists, "the create-event sheet closed after a failed tap")
    }

    // MARK: - Helpers

    /// Exactly one failure is expected, and it must carry the helper's message. Any other issue
    /// (for example XCUITest's own "Not hittable" from a plain tap) fails the test as unexpected.
    /// The failure must also point at the helper call in `body` (the line after this call), not
    /// inside the helper files: a red CI run has to name the test step that broke.
    private func expectOnlyHelperFailure(containing text: String, line: UInt = #line, _ body: () -> Void) {
        let options = XCTExpectedFailure.Options()
        let thisFile = URL(fileURLWithPath: #filePath).lastPathComponent
        options.issueMatcher = { issue in
            guard let at = issue.sourceCodeContext.location else { return false }
            return issue.compactDescription.contains(text)
                && at.fileURL.lastPathComponent == thisFile
                && UInt(at.lineNumber) == line + 1
        }
        options.isStrict = true
        let started = Date()
        XCTExpectFailure("tap helper must fail loudly: \(text)", options: options, failingBlock: body)
        // The helper waits 5 s; anything far past that means a hidden wait or retry loop.
        XCTAssertLessThan(Date().timeIntervalSince(started), 20, "the failure path ran far past its 5 s timeout: \(text)")
    }

    private func launch() {
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        app.launch()
    }

    private func openCapture(event: String) {
        launch()
        XCTAssertTrue(app.buttons["events.empty.create"].waitForExistence(timeout: 10))
        app.buttons["events.empty.create"].tapWhenHittable()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: 5))
        name.tap()
        name.typeOnceFocused(event)
        app.buttons["createEvent.submit"].tap()
        XCTAssertTrue(app.staticTexts[event].waitForExistence(timeout: 5))
        app.staticTexts[event].tapWhenHittable()
        XCTAssertTrue(app.buttons["event.capture"].waitForExistence(timeout: 5))
        app.buttons["event.capture"].tapWhenHittable()
        XCTAssertTrue(app.textFields["capture.firstName"].waitForExistence(timeout: 5))
    }
}
