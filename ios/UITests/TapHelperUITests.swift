import XCTest

/// Pins the contract of `tapWhenHittable` in XCUIElement+Tapping.swift: it taps exactly
/// once when the element is hittable, and when the element never becomes hittable it fails the
/// test loudly, within its timeout, at the caller's line, without tapping. It also pins when the
/// dropped-tap guard (DroppedTapGuard.swift) taps again.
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
        XCTAssertTrue(app.keyboards.firstMatch.waitForNonExistence(timeout: .screenTransition))
        let optedIn = app.switches["Attendee opted in"]
        let control = optedIn.switches.firstMatch
        for _ in 0..<8 where !control.isHittableNow { app.swipeUp() }
        XCTAssertEqual(optedIn.value as? String, "0", "precondition: Opted in must start off")
        control.tapWhenHittable()
        XCTAssertEqual(optedIn.value as? String, "1", "the helper did not tap Opted in exactly once")
    }

    /// A missing element and an element that a sheet covers both fail the test loudly, with the
    /// helper's own message, after the default 10 s timeout, and without a tap that closes the
    /// sheet. The covered case is the one where reading `isHittable` itself failed the test in run
    /// 51741801985 (the button's frame read {{inf, inf}, {0, 0}} under the sheet).
    func testFailsLoudlyWithoutTapping() {
        launch()
        let create = app.buttons["events.empty.create"]
        XCTAssertTrue(create.waitForExistence(timeout: 10))

        expectOnlyHelperFailure(containing: "did not become hittable within 10 s", timeout: .screenTransition) {
            app.buttons["no.such.button"].tapWhenHittable()
        }

        create.tapWhenHittable()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: .screenTransition), "Create-event sheet did not appear.")
        XCTAssertTrue(create.exists && !create.isHittableNow, "precondition: the sheet must cover Create event")
        expectOnlyHelperFailure(containing: "did not become hittable within 10 s", timeout: .screenTransition) {
            create.tapWhenHittable()
        }
        XCTAssertTrue(name.exists, "the create-event sheet closed after a failed tap")
    }

    /// The path the helper exists for: the target is not there when the helper is called, and it
    /// becomes hittable during the wait. "Copied" replaces the copy button's "Copy email" label for
    /// the UITEST_COPY_CONFIRM_HOLD seconds, so the label is absent at the call and returns later.
    /// A second copy shows "Copied" again, which proves the helper tapped once the label was back.
    /// Then a caller's `timeout` is honored: a 1 s wait fails at 1 s, not at the 10 s default.
    func testWaitsForTargetThenTapsAndHonorsTimeout() {
        // 30 s, as in CopyConfirmationUITests: a slow runner's 14 s stall in the copy tap must not
        // use up the hold before the wait for "Copied" starts.
        let copy = openCopyButton(hold: "30")
        copy.tap()
        let copied = copy.staticTexts["Copied"]
        XCTAssertTrue(copied.waitForExistence(timeout: .screenTransition), "copy confirms")
        let label = copy.staticTexts["Copy email"]
        XCTAssertFalse(label.exists, "precondition: the label must be gone while Copied shows")

        let started = Date()
        label.tapWhenHittable(timeout: 60)
        let waited = Date().timeIntervalSince(started)
        XCTAssertGreaterThan(waited, 1, "the helper returned before the label could have come back")
        XCTAssertTrue(copied.waitForExistence(timeout: .screenTransition), "the helper did not tap the label once it was back")

        expectOnlyHelperFailure(containing: "did not become hittable within 1 s", timeout: 1) {
            app.buttons["no.such.button"].tapWhenHittable(timeout: 1)
        }
    }

    /// The dropped-tap guard (DroppedTapGuard.swift) taps once more only for a backboardd
    /// "skipping event" message from during the tap. Here a fake message log stands in for the
    /// stream CI reads. Opted in is a switch, so its value counts the taps: one tap turns it on,
    /// and a second turns it off again.
    func testDroppedTapGuardTapsAgainOnlyForADropDuringTheTap() throws {
        openCapture(event: "Guard Expo")
        app.buttons["capture.keyboardDone"].tapWhenHittable()
        XCTAssertTrue(app.keyboards.firstMatch.waitForNonExistence(timeout: .screenTransition))
        let optedIn = app.switches["Attendee opted in"]
        let control = optedIn.switches.firstMatch
        for _ in 0..<8 where !control.isHittableNow { app.swipeUp() }
        XCTAssertEqual(optedIn.value as? String, "0", "precondition: Opted in must start off")

        let path = NSTemporaryDirectory() + "dropped-taps-\(UUID().uuidString).ndjson"
        let header = "Filtering the log data using \"process == backboardd\"\n"
        try Data(header.utf8).write(to: URL(fileURLWithPath: path))
        let saved = DroppedTapGuard.log
        DroppedTapGuard.install(DroppedTapLog(path: path))
        defer {
            DroppedTapGuard.install(saved)
            try? FileManager.default.removeItem(atPath: path)
            try? FileManager.default.removeItem(atPath: path + ".retaps")
        }

        // A message from before the tap is from an earlier event: one tap.
        appendDropMessage(to: path, at: Date().addingTimeInterval(-5))
        XCTAssertTrue(control.waitUntilHittable())
        control.tap()
        XCTAssertEqual(optedIn.value as? String, "1", "a message from before the tap must not repeat it")
        XCTAssertFalse(FileManager.default.fileExists(atPath: path + ".retaps"), "no repeat is recorded")

        // A message written while the tap runs: the guard taps once more, and records it.
        DispatchQueue.global().asyncAfter(deadline: .now() + 0.1) { appendDropMessage(to: path, at: Date()) }
        control.tap()
        XCTAssertEqual(optedIn.value as? String, "1", "a drop during the tap must repeat it exactly once")
        let notes = try String(contentsOfFile: path + ".retaps", encoding: .utf8)
        XCTAssertEqual(notes.split(separator: "\n").count, 1, "the repeat is recorded once: \(notes)")
    }

    // MARK: - Helpers

    /// Exactly one failure is expected, and it must carry the helper's message. Any other issue
    /// (for example XCUITest's own "Not hittable" from a plain tap) fails the test as unexpected.
    /// The failure must also point at the helper call in `body` (the line after this call), not
    /// inside the helper files: a red CI run has to name the test step that broke. It must come
    /// after the helper's `timeout`, not at once, and not far past it.
    private func expectOnlyHelperFailure(containing text: String, timeout: TimeInterval, line: UInt = #line,
                                         _ body: () -> Void) {
        let options = XCTExpectedFailure.Options()
        let thisFile = URL(fileURLWithPath: #filePath).lastPathComponent
        var matched = 0
        options.issueMatcher = { issue in
            guard let at = issue.sourceCodeContext.location,
                  issue.compactDescription.contains(text),
                  at.fileURL.lastPathComponent == thisFile,
                  UInt(at.lineNumber) == line + 1 else { return false }
            matched += 1
            return true
        }
        options.isStrict = true
        let started = Date()
        XCTExpectFailure("tap helper must fail loudly: \(text)", options: options, failingBlock: body)
        let elapsed = Date().timeIntervalSince(started)
        XCTAssertEqual(matched, 1, "the helper must fail exactly once: \(text)")
        XCTAssertGreaterThanOrEqual(elapsed, timeout, "the helper failed before its \(Int(timeout)) s timeout: \(text)")
        // Anything far past the timeout means a hidden wait or retry loop.
        XCTAssertLessThan(elapsed, timeout + 15, "the failure path ran far past its \(Int(timeout)) s timeout: \(text)")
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
        XCTAssertTrue(name.waitForExistence(timeout: .screenTransition))
        name.tap()
        name.typeOnceFocused("Tap Copy")
        XCTAssertTrue(name.waitForValue("Tap Copy"), "the event name holds \(String(describing: name.value))")
        app.buttons["createEvent.submit"].tap()
        app.openCreatedEvent("Tap Copy")
        XCTAssertTrue(app.buttons["event.viewLeads"].waitForExistence(timeout: .screenTransition))
        app.buttons["event.viewLeads"].tapWhenHittable()
        let grace = app.staticTexts["Grace Hopper"]
        XCTAssertTrue(grace.waitForExistence(timeout: 10))
        grace.tapWhenHittable()
        let copy = app.buttons["lead.action.copy"]
        XCTAssertTrue(copy.waitForExistence(timeout: .screenTransition), "copy action")
        XCTAssertTrue(copy.staticTexts["Copy email"].exists, "precondition: the button shows its title")
        return copy
    }

    private func openCapture(event: String) {
        launch()
        XCTAssertTrue(app.buttons["events.empty.create"].waitForExistence(timeout: 10))
        app.buttons["events.empty.create"].tapWhenHittable()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: .screenTransition))
        name.tap()
        name.typeOnceFocused(event)
        XCTAssertTrue(name.waitForValue(event), "the event name holds \(String(describing: name.value))")
        app.buttons["createEvent.submit"].tap()
        app.openCreatedEvent(event)
        XCTAssertTrue(app.buttons["event.capture"].waitForExistence(timeout: .screenTransition))
        app.buttons["event.capture"].tapWhenHittable()
        XCTAssertTrue(app.textFields["capture.firstName"].waitForExistence(timeout: .screenTransition))
    }
}

/// Appends one backboardd drop message, as `log stream --style ndjson` writes it, to `path`.
private func appendDropMessage(to path: String, at time: Date) {
    let formatter = DateFormatter()
    formatter.locale = Locale(identifier: "en_US_POSIX")
    formatter.dateFormat = DroppedTapLog.timestampFormat
    let entry: [String: String] = [
        "timestamp": formatter.string(from: time),
        "eventMessage": "didn't see a previous touch down or range-in event for pathIndex:2; skipping event",
    ]
    guard let json = try? JSONSerialization.data(withJSONObject: entry),
          let file = FileHandle(forWritingAtPath: path) else { return }
    defer { try? file.close() }
    _ = try? file.seekToEnd()
    try? file.write(contentsOf: json + Data("\n".utf8))
}
