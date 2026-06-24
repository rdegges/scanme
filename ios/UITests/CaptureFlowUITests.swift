import XCTest

/// End-to-end UI coverage for the M0 capture flow. Auth is bypassed in UI-test mode
/// (`UITEST=1` → `AppEnvironment` installs a seeded session + in-memory `FakeAPI`), so this
/// drives the post-auth booth flow deterministically with no backend and no OTP. Sign-in /
/// token handling stays covered by ScanmeKit unit checks + the backend pytest suite.
///
/// `@MainActor` because XCUIApplication/XCUIElement are main-actor-isolated under Swift 6.
@MainActor
final class CaptureFlowUITests: XCTestCase {
    private var app: XCUIApplication!

    // `setUp`/`setUpWithError` overrides are nonisolated (matching XCTestCase), so they can't
    // touch the main-actor `app`. Launch from a main-actor helper invoked by each test instead.
    override func setUp() {
        continueAfterFailure = false
    }

    private func launchApp() {
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        app.launch()
    }

    /// With auth bypassed, the app must land straight on the Events home (not sign-in / org setup).
    func testLaunchesToEventsHomeWithAuthBypassed() {
        launchApp()
        XCTAssertTrue(
            app.navigationBars["Events"].waitForExistence(timeout: 10),
            "Expected to land on the Events home with auth bypassed."
        )
        XCTAssertTrue(
            app.buttons["events.empty.create"].waitForExistence(timeout: 5),
            "Expected the empty-state Create Event button on a fresh in-memory session."
        )
    }

    /// The core booth loop: create an event, open it, capture a lead (name + company + hot flag),
    /// and confirm it lands in the lead list and reaches Synced state.
    func testCaptureLeadEndToEnd() {
        launchApp()
        let eventName = "QA Test Event"

        // 1. Create an event from the empty state.
        let createButton = app.buttons["events.empty.create"]
        XCTAssertTrue(createButton.waitForExistence(timeout: 10), "Events home did not appear.")
        createButton.tap()

        let nameField = app.textFields["createEvent.name"]
        XCTAssertTrue(nameField.waitForExistence(timeout: 5), "Create-event sheet did not appear.")
        nameField.tap()
        nameField.typeText(eventName)
        app.buttons["createEvent.submit"].tap()

        // 2. The new event appears in the list; open it.
        let eventRow = app.staticTexts[eventName]
        XCTAssertTrue(eventRow.waitForExistence(timeout: 5), "Created event did not appear in the list.")
        eventRow.tap()
        expectScreen(app.navigationBars[eventName], "event detail (after tapping the event row)")

        // 3. Open the capture form.
        let captureLink = app.buttons["event.capture"]
        XCTAssertTrue(captureLink.waitForExistence(timeout: 5), "Capture lead action missing on event detail.")
        captureLink.tap()
        expectScreen(app.navigationBars["New lead"], "capture form (after tapping Capture lead)")

        // 4. Fill the lead, flag it hot, and save. We type the three default-keyboard fields only;
        // the email field is intentionally skipped here — switching to the email keyboard mid-form
        // recycles the Form's cells and makes typing flaky in XCUITest, and email is not asserted
        // below. Email/normalization stay covered by the ScanmeKit unit checks + backend pytest.
        type(into: "capture.firstName", "Ada")
        type(into: "capture.lastName", "Lovelace")
        type(into: "capture.company", "Snyk")

        // Tapping the hot toggle both flags the lead and resigns the keyboard so the
        // bottom save bar is unobstructed. It sits below the fold with the keyboard up, so
        // scroll it into view first — `waitForExistence` proves it exists, not that it's hittable.
        let hotToggle = app.buttons["capture.hot"]
        XCTAssertTrue(hotToggle.waitForExistence(timeout: 5), "Hot-lead toggle missing.")
        var scrolls = 0
        while !hotToggle.isHittable, scrolls < 4 {
            app.swipeUp()
            scrolls += 1
        }
        hotToggle.tap()

        let saveButton = app.buttons["capture.save"]
        XCTAssertTrue(saveButton.waitForExistence(timeout: 5), "Save button missing.")
        let saveEnabled = saveButton.isEnabled
        XCTAssertTrue(saveEnabled, "Save should be enabled once the lead has content.")
        saveButton.tap()

        // 5. Back on event detail, open the lead list and verify the captured lead synced.
        let leadsLink = app.buttons["event.viewLeads"]
        XCTAssertTrue(leadsLink.waitForExistence(timeout: 5), "View leads action missing after save.")
        leadsLink.tap()

        XCTAssertTrue(
            app.staticTexts["Ada Lovelace"].waitForExistence(timeout: 5),
            "Captured lead did not appear in the lead list."
        )
        XCTAssertTrue(
            app.images["Hot lead"].waitForExistence(timeout: 5),
            "Hot-lead flame should show on the captured lead."
        )
        // The status chip overrides its label via `.accessibilityLabel("Sync status: …")`.
        let synced = app.staticTexts["Sync status: Synced"]
        if !synced.waitForExistence(timeout: 10) {
            print("=== UI HIERARCHY (lead not Synced) ===\n\(app.debugDescription)")
        }
        XCTAssertTrue(synced.exists, "Lead should reach Synced state against the in-memory backend.")
    }

    /// Assert we reached an expected screen, dumping the live hierarchy if we didn't.
    private func expectScreen(_ element: XCUIElement, _ description: String) {
        if !element.waitForExistence(timeout: 5) {
            print("=== UI HIERARCHY (missing: \(description)) ===\n\(app.debugDescription)")
        }
        XCTAssertTrue(element.exists, "Did not reach \(description).")
    }

    /// Tap a text field by accessibility identifier and type into it. Re-resolves the element
    /// after tapping and waits for the keyboard, so typing never races the focus change /
    /// keyboard animation (which can otherwise yield a stale, empty snapshot).
    private func type(into identifier: String, _ text: String) {
        let field = app.textFields[identifier]
        XCTAssertTrue(field.waitForExistence(timeout: 8), "Text field \(identifier) not found.")
        field.tap()
        _ = app.keyboards.element.waitForExistence(timeout: 4)
        app.textFields[identifier].typeText(text)
    }
}
