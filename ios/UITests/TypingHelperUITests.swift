import XCTest

/// Pins the contract of the typing helpers in XCUIElement+Typing.swift (AI-3938): they type
/// exactly once when focus is there, and when it never arrives they fail the test loudly,
/// within their timeout, at the caller's line, without tapping the target as a hidden retry.
@MainActor
final class TypingHelperUITests: XCTestCase {
    private var app: XCUIApplication!

    override func setUp() {
        // The failure-path tests record an expected failure and then check what the helper did
        // (and did not do) afterwards, so the test must keep running past that failure.
        continueAfterFailure = true
        XCUIDevice.shared.orientation = .portrait
    }

    /// Happy path after an explicit tap: the text arrives once, not doubled by a second attempt.
    /// Then the contract: the helper never taps, so on a field that nobody tapped it fails loudly
    /// and types nothing. A caller's tap that misses therefore fails the test. The form
    /// autofocuses First name, so the untapped case uses Last name. One launch keeps the shard short.
    func testTypeOnceFocusedTypesOnceAndNeverTaps() {
        openCapture(event: "Helper Expo")
        let first = app.textFields["capture.firstName"]
        let last = app.textFields["capture.lastName"]
        first.tap()
        first.typeOnceFocused("Ada")
        XCTAssertEqual(first.value as? String, "Ada")
        XCTAssertEqual(hasFocus(first), true)

        XCTAssertNotEqual(hasFocus(last), true, "precondition: Last name must start unfocused")
        expectOnlyHelperFailure(containing: "did not get keyboard focus within 5 s") {
            last.typeOnceFocused("Lovelace")
        }
        // An empty text field reports its prompt as its value.
        let lastValue = last.value as? String ?? ""
        XCTAssertTrue(lastValue.isEmpty || lastValue == last.placeholderValue, "Last name got text: \(lastValue)")
        XCTAssertEqual(first.value as? String, "Ada", "the text went into the wrong field")
    }

    /// Every way focus can fail to arrive fails the test loudly, with the helper's own message,
    /// within the 5 s timeout, and without tapping the target as a hidden retry. The steps share
    /// one launch, in an order where each step leaves focus where the next one expects it.
    func testHelpersFailLoudlyWithoutRetrying() {
        openCapture(event: "Helper Expo")
        let first = app.textFields["capture.firstName"]
        let last = app.textFields["capture.lastName"]
        let company = app.textFields["capture.company"]
        let next = app.keyboards.buttons["next"]
        first.tap()
        first.typeOnceFocused("Ada")

        // A key that never becomes hittable: nothing is tapped or typed.
        expectOnlyHelperFailure(containing: "did not become hittable") {
            last.typeAfterMovingFocus(with: app.buttons["no.such.key"], "Lovelace")
        }
        XCTAssertEqual(hasFocus(first), true, "focus must stay on First name")
        XCTAssertFalse((last.value as? String ?? "").contains("Lovelace"), "Last name got text with no key tap")

        // Next moves focus to Last name, not Company. The helper must not tap Company to rescue
        // the step, and must not type into Last name either.
        expectOnlyHelperFailure(containing: "did not get keyboard focus after tapping") {
            company.typeAfterMovingFocus(with: next, "Engines")
        }
        XCTAssertEqual(hasFocus(last), true, "Next should have moved focus to Last name")
        XCTAssertFalse((company.value as? String ?? "").contains("Engines"), "the helper tapped Company as a retry")
        XCTAssertFalse((last.value as? String ?? "").contains("Engines"), "the helper typed into the wrong field")

        // Commit 8bfd645: the wait checks `exists` first, so a target missing after Next fails
        // only with the helper's message, not also from reading hasKeyboardFocus on nothing.
        expectOnlyHelperFailure(containing: "did not get keyboard focus after tapping") {
            app.textFields["capture.noSuchField"].typeAfterMovingFocus(with: next, "X")
        }

        // An element that can never take focus fails instead of typing somewhere else.
        let title = app.navigationBars["New lead"].staticTexts.firstMatch
        XCTAssertTrue(title.waitForExistence(timeout: 5))
        expectOnlyHelperFailure(containing: "did not get keyboard focus within 5 s") {
            title.typeOnceFocused("Grace")
        }
        for field in [first, last, company] {
            XCTAssertFalse((field.value as? String ?? "").contains("Grace"), "typed into \(field) after a failed focus")
        }
    }

    // MARK: - Helpers

    /// Exactly one failure is expected, and it must carry the helper's message. Any other issue
    /// (for example XCUITest's own "no matches found") fails the test as unexpected. The failure
    /// must also point at the helper call in `body` (the line or two after this call), not inside
    /// XCUIElement+Typing.swift: a red CI run has to name the test step that broke.
    private func expectOnlyHelperFailure(containing text: String, line: UInt = #line, _ body: () -> Void) {
        let options = XCTExpectedFailure.Options()
        let thisFile = URL(fileURLWithPath: #filePath).lastPathComponent
        options.issueMatcher = { issue in
            guard let at = issue.sourceCodeContext.location else { return false }
            return issue.compactDescription.contains(text)
                && at.fileURL.lastPathComponent == thisFile
                && (line + 1...line + 2).contains(UInt(at.lineNumber))
        }
        options.isStrict = true
        let started = Date()
        XCTExpectFailure("typing helper must fail loudly: \(text)", options: options, failingBlock: body)
        // The helper waits 5 s; anything far past that means a hidden wait or retry loop.
        XCTAssertLessThan(Date().timeIntervalSince(started), 20, "the failure path ran far past its 5 s timeout: \(text)")
    }

    private func hasFocus(_ element: XCUIElement) -> Bool? {
        element.value(forKey: "hasKeyboardFocus") as? Bool
    }

    private func openCapture(event: String) {
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        app.launch()
        XCTAssertTrue(app.buttons["events.empty.create"].waitForExistence(timeout: 10))
        app.buttons["events.empty.create"].tap()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: 5))
        name.tap()
        name.typeOnceFocused(event)
        app.buttons["createEvent.submit"].tap()
        XCTAssertTrue(app.staticTexts[event].waitForExistence(timeout: .screenTransition))
        app.staticTexts[event].tapWhenHittable()
        XCTAssertTrue(app.buttons["event.capture"].waitForExistence(timeout: .screenTransition))
        app.buttons["event.capture"].tap()
        XCTAssertTrue(app.textFields["capture.firstName"].waitForExistence(timeout: 5))
    }
}
