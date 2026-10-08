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

    /// The path the helper exists for: the target is not there when the helper is called, and it
    /// becomes hittable during the wait. "Copied" replaces the copy button's "Copy email" label for
    /// the UITEST_COPY_CONFIRM_HOLD seconds, so the label is absent at the call and returns later.
    /// A second copy shows "Copied" again, which proves the helper tapped once the label was back.
    /// Then a caller's `timeout` is honored: a 1 s wait fails at 1 s, not at the 5 s default.
    func testWaitsForTargetThenTapsAndHonorsTimeout() {
        let copy = openCopyButton(hold: "4")
        copy.tap()
        let copied = copy.staticTexts["Copied"]
        XCTAssertTrue(copied.waitForExistence(timeout: 5), "copy confirms")
        let label = copy.staticTexts["Copy email"]
        XCTAssertFalse(label.exists, "precondition: the label must be gone while Copied shows")

        let started = Date()
        label.tapWhenHittable(timeout: 15)
        let waited = Date().timeIntervalSince(started)
        XCTAssertGreaterThan(waited, 1, "the helper returned before the label could have come back")
        XCTAssertTrue(copied.waitForExistence(timeout: 5), "the helper did not tap the label once it was back")

        let timed = Date()
        expectOnlyHelperFailure(containing: "did not become hittable within 1 s") {
            app.buttons["no.such.button"].tapWhenHittable(timeout: 1)
        }
        XCTAssertLessThan(Date().timeIntervalSince(timed), 4.5, "a 1 s timeout waited as long as the 5 s default")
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

    /// Opens the seeded teammate lead Grace Hopper (email, no phone) and returns its copy button.
    private func openCopyButton(hold: String) -> XCUIElement {
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        app.launchEnvironment["UITEST_TEAMMATE"] = "present"
        app.launchEnvironment["UITEST_COPY_CONFIRM_HOLD"] = hold
        app.launch()
        let create = app.buttons["events.empty.create"]
        XCTAssertTrue(create.waitForExistence(timeout: 10))
        create.tapWhenHittable()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: 5))
        name.tap()
        name.typeOnceFocused("Tap Copy")
        app.buttons["createEvent.submit"].tap()
        XCTAssertTrue(app.staticTexts["Tap Copy"].waitForExistence(timeout: 5))
        app.staticTexts["Tap Copy"].tapWhenHittable()
        XCTAssertTrue(app.buttons["event.viewLeads"].waitForExistence(timeout: 5))
        app.buttons["event.viewLeads"].tapWhenHittable()
        let grace = app.staticTexts["Grace Hopper"]
        XCTAssertTrue(grace.waitForExistence(timeout: 10))
        grace.tapWhenHittable()
        let copy = app.buttons["lead.action.copy"]
        XCTAssertTrue(copy.waitForExistence(timeout: 5), "copy action")
        XCTAssertTrue(copy.staticTexts["Copy email"].exists, "precondition: the button shows its title")
        return copy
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
