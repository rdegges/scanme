import XCTest

/// Automated accessibility audit over the core screens (BUILD_PLAN §6.12 a11y gate). XCTest's
/// `performAccessibilityAudit` is run on the simulator in CI; it catches missing VoiceOver
/// descriptions across the capture + review surfaces. The fuller gate — live VoiceOver flow,
/// 4.5:1 contrast, Dynamic Type at AX5, Reduce Transparency/Motion — is the on-device check.
///
/// Scoped to `.sufficientElementDescription` (every control is described) — the highest-signal,
/// lowest-false-positive audit for a custom SwiftUI app. Contrast / Dynamic Type are deliberately
/// left to the on-device pass, where they're verified for real rather than against the simulator.
@MainActor
final class AccessibilityUITests: XCTestCase {
    private var app: XCUIApplication!

    override func setUp() {
        continueAfterFailure = false
    }

    func testCoreScreensPassAccessibilityAudit() throws {
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        app.launchEnvironment["UITEST_TEAMMATE"] = "present"  // so the lead list renders rows, filters, attribution
        app.launch()

        // Events home (empty state).
        XCTAssertTrue(app.buttons["events.empty.create"].waitForExistence(timeout: 10),
                      "Events home did not appear.")
        try auditDescriptions()

        // Create-event sheet.
        app.buttons["events.empty.create"].tap()
        let nameField = app.textFields["createEvent.name"]
        XCTAssertTrue(nameField.waitForExistence(timeout: .screenTransition), "Create-event sheet did not appear.")
        try auditDescriptions()
        nameField.tap()
        nameField.typeOnceFocused("A11y Event")
        app.buttons["createEvent.submit"].tap()

        // Event detail.
        app.openCreatedEvent("A11y Event")
        XCTAssertTrue(app.navigationBars["A11y Event"].waitForExistence(timeout: .screenTransition),
                      "Event detail did not appear.")
        try auditDescriptions()

        // Manual capture form.
        app.buttons["event.capture"].tap()
        XCTAssertTrue(app.navigationBars["New lead"].waitForExistence(timeout: .screenTransition),
                      "Capture form did not appear.")
        try auditDescriptions()
        app.navigationBars.buttons["Cancel"].tap()

        // Lead list with a teammate's lead: segmented filters, search, attribution, then a
        // per-filter empty state.
        app.buttons["event.viewLeads"].tapWhenHittable()
        XCTAssertTrue(app.staticTexts["Grace Hopper"].waitForExistence(timeout: 10), "Lead list did not appear.")
        try auditDescriptions()
        // Lead detail as a contact card (quick actions, attribution, delete).
        app.staticTexts["Grace Hopper"].tap()
        XCTAssertTrue(app.buttons["lead.action.email"].waitForExistence(timeout: .screenTransition), "Lead detail did not appear.")
        try auditDescriptions()
        app.navigationBars.buttons["Leads"].tap()  // Back, not Save
        XCTAssertTrue(app.staticTexts["Grace Hopper"].waitForExistence(timeout: .screenTransition))
        app.segmentedControls["leads.filter"].buttons["Needs review"].tap()
        XCTAssertTrue(app.staticTexts["Nothing needs review"].waitForExistence(timeout: .screenTransition), "Filter empty state did not appear.")
        try auditDescriptions()
        app.navigationBars.buttons.firstMatch.tap()

        // Stats & leaderboard.
        let stats = app.buttons["event.stats"]
        XCTAssertTrue(stats.waitForExistence(timeout: .screenTransition), "Stats action missing.")
        stats.tap()
        XCTAssertTrue(app.navigationBars["Stats"].waitForExistence(timeout: .screenTransition),
                      "Stats screen did not appear.")
        try auditDescriptions()
    }

    private func auditDescriptions() throws {
        try app.performAccessibilityAudit(for: [.sufficientElementDescription]) { issue in
            // Ignore the software keyboard's QuickType prediction-bar cells: they're Apple's UI
            // and fail the description audit on CI runners, where the software keyboard shows
            // (locally the hardware-keyboard setting keeps it hidden). Matched by the issue's own
            // description — the keyboard lives in another process, so `issue.element` can't be
            // reliably resolved (a frame-containment check already failed on CI).
            if issue.detailedDescription.contains("TUIPredictionViewCell") { return true }
            guard let element = issue.element else { return false }
            let keyboard = self.app.keyboards.firstMatch
            return keyboard.exists && keyboard.frame.contains(element.frame)
        }
    }
}
