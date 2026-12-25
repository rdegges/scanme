import UIKit
import XCTest

/// Edges of the event-demo fixes that `DemoPolishUITests` does not reach: the synced row
/// that lost its pill must still be Synced, an email emptied after the error is optional again,
/// and the new toolbar and event title hold up at the largest text size.
@MainActor
final class DemoPolishEdgeUITests: XCTestCase {
    private var app: XCUIApplication!

    override func setUp() {
        continueAfterFailure = false
    }

    /// The list hides the Synced pill, so "no pill" alone would also pass for a row that never
    /// drew one. The lead screen still shows every state; it must say Synced.
    func testSyncedRowHasNoPillAndTheLeadScreenSaysSynced() {
        launch()
        openNewEvent("Pill Booth")
        captureManualLead(first: "Rosa", company: "Northwind")
        app.buttons["event.viewLeads"].tapWhenHittable()
        let row = app.staticTexts["Rosa Tester"]
        XCTAssertTrue(row.waitForExistence(timeout: 10), "The saved lead is not listed.")
        let chip = app.staticTexts.matching(NSPredicate(format: "label BEGINSWITH %@", "Sync status: ")).firstMatch
        let gone = XCTNSPredicateExpectation(predicate: NSPredicate(format: "exists == false"), object: chip)
        XCTAssertEqual(XCTWaiter().wait(for: [gone], timeout: 10), .completed, "A row still shows \(chip.label).")
        row.tapWhenHittable()
        XCTAssertTrue(app.staticTexts["Sync status: Synced"].waitForExistence(timeout: .screenTransition),
                      "The lead screen must still say Synced.")
    }

    /// Email is optional: after the error, clearing the field must let the lead save without one.
    func testClearingABadEmailLetsTheLeadSaveWithoutOne() {
        launch()
        openNewEvent("Optional Booth")
        app.buttons["event.capture"].tapWhenHittable()
        let first = app.textFields["capture.firstName"]
        XCTAssertTrue(first.waitForExistence(timeout: .screenTransition))
        first.typeOnceFocused("Alex")
        let email = app.textFields["capture.email"]
        revealInForm(email)
        email.tap()
        email.typeOnceFocused("alex@acme")
        app.buttons["capture.save"].tapWhenHittable()
        let error = app.descendants(matching: .any).matching(identifier: "capture.emailError").firstMatch
        XCTAssertTrue(error.waitForExistence(timeout: .screenTransition), "A domain with no dot was accepted.")
        XCTAssertTrue(app.navigationBars["New lead"].exists, "Save closed the form with a bad email.")

        XCTAssertTrue(email.waitUntil("exists == true AND hasKeyboardFocus == true", "keep focus",
                                      file: #filePath, line: #line))
        email.typeOnceFocused(String(repeating: XCUIKeyboardKey.delete.rawValue, count: "alex@acme".count))
        XCTAssertTrue(error.waitForNonExistence(timeout: .screenTransition), "An empty email still shows the error.")
        app.buttons["capture.save"].tapWhenHittable()
        XCTAssertTrue(app.buttons["event.scan"].waitForExistence(timeout: .screenTransition), "A lead with no email did not save.")
        app.buttons["event.viewLeads"].tapWhenHittable()
        XCTAssertTrue(app.staticTexts["Alex"].waitForExistence(timeout: .screenTransition))
    }

    /// At the largest size the event screen prints its full name in the content (the bar says
    /// "Event"), and nothing on the first screen clips.
    func testEventTitleAtTheLargestTextSize() throws {
        let name = "KubeCon NA 2026 Booth Review and Partner Meetups"
        launch(largestText: true)
        openNewEvent(name)
        let title = app.descendants(matching: .any).matching(identifier: "event.title").firstMatch
        XCTAssertTrue(title.waitForExistence(timeout: .screenTransition))
        XCTAssertEqual(title.label, name)
        XCTAssertTrue(app.windows.firstMatch.frame.contains(title.frame), "The title runs off screen: \(title.frame)")
        try app.performAccessibilityAudit(for: [.textClipped]) { issue in
            guard let element = issue.element else { return false }
            return !element.frame.intersects(title.frame)
        }
        shot("gate-event-title-largest-text")
    }

    /// The red warning now carries its words in the bar. At the largest size they must still fit
    /// beside the account menu and open the explanation.
    func testFailedSyncWarningFitsTheBarAtTheLargestTextSize() {
        launch(["UITEST_INGEST_FAILS": "rejected"], largestText: true)
        openNewEvent("Warn Booth")
        captureManualLead(first: "Rita", company: nil)
        app.navigationBars.buttons.element(boundBy: 0).tapWhenHittable()
        let warning = app.buttons["events.failed"]
        XCTAssertTrue(warning.waitForExistence(timeout: 10), "No sync warning on the events home.")
        let window = app.windows.firstMatch.frame
        XCTAssertTrue(window.contains(warning.frame), "The warning runs off screen: \(warning.frame)")
        let menu = app.buttons["events.accountMenu"]
        XCTAssertTrue(menu.exists)
        XCTAssertFalse(menu.frame.intersects(warning.frame), "The warning covers the account menu.")
        shot("gate-events-warning-largest-text")
        warning.tapWhenHittable()
        XCTAssertTrue(app.alerts["1 lead didn't sync"].waitForExistence(timeout: .screenTransition), "Tapping the warning explains it.")
        app.alerts.buttons["OK"].tap()
    }

    /// The fix for the unlabeled red triangle forces the title on (`.labelStyle(.titleAndIcon)`), and
    /// the PR says the warning "shows its text". The accessibility label has it either way, so only
    /// the drawn width tells: "1 lead not synced" in caption type needs well over 100 pt, while a
    /// bare icon in an iOS 26 glass toolbar is about 44 pt. On iOS 26.5 the bar draws the icon only.
    func testFailedSyncWarningDrawsItsWordsNotJustTheIcon() {
        launch(["UITEST_INGEST_FAILS": "rejected"])
        openNewEvent("Width Booth")
        captureManualLead(first: "Rita", company: nil)
        app.navigationBars.buttons.element(boundBy: 0).tapWhenHittable()
        let warning = app.buttons["events.failed"]
        XCTAssertTrue(warning.waitForExistence(timeout: 10), "No sync warning on the events home.")
        XCTAssertTrue(warning.label.contains("1 lead not synced"), warning.label)
        shot("gate-events-warning-width")
        XCTAssertGreaterThan(warning.frame.width, 100,
                             "The warning is \(warning.frame.width) pt wide: the bar shows the icon without its words.")
    }

    /// The last card's main button ends the tour, as its Close button does.
    func testStartCapturingOnTheLastCardEndsTheTour() {
        launch(["UITEST_TOUR": "1"])
        let tour = app.descendants(matching: .any).matching(identifier: "howItWorks").firstMatch
        XCTAssertTrue(tour.waitForExistence(timeout: 10), "The first-run tour did not appear.")
        for _ in 0..<3 { app.buttons["howItWorks.next"].tapWhenHittable() }
        let start = app.buttons["Start capturing"]
        XCTAssertTrue(start.waitForExistence(timeout: .screenTransition), "The last card has no Start capturing button.")
        start.tap()
        XCTAssertTrue(tour.waitForNonExistence(timeout: .screenTransition), "Start capturing did not end the tour.")
        XCTAssertTrue(app.buttons["events.empty.create"].waitForExistence(timeout: .screenTransition), "The events home is behind it.")
    }

    // MARK: - Helpers

    private func launch(_ env: [String: String] = [:], largestText: Bool = false) {
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        for (key, value) in env { app.launchEnvironment[key] = value }
        if largestText {
            app.launchArguments += [
                "-UIPreferredContentSizeCategoryName", UIContentSizeCategory.accessibilityExtraExtraExtraLarge.rawValue,
            ]
        }
        app.launch()
    }

    private func openNewEvent(_ name: String) {
        let create = app.buttons["events.empty.create"]
        XCTAssertTrue(create.waitForExistence(timeout: 10), "Events home did not appear.")
        create.tap()
        let field = app.textFields["createEvent.name"]
        XCTAssertTrue(field.waitForExistence(timeout: .screenTransition), "Create-event sheet did not appear.")
        field.tap()
        field.typeOnceFocused(name)
        app.buttons["createEvent.submit"].tapWhenHittable()
        app.openCreatedEvent(name)
        XCTAssertTrue(app.buttons["event.scan"].waitForExistence(timeout: .screenTransition), "Event screen did not appear.")
    }

    private func captureManualLead(first name: String, company: String?) {
        let capture = app.buttons["event.capture"]
        for _ in 0..<4 where !capture.isHittableNow { app.swipeUp() }
        capture.tapWhenHittable()
        let first = app.textFields["capture.firstName"]
        XCTAssertTrue(first.waitForExistence(timeout: .screenTransition))
        first.typeOnceFocused(name)
        if let company {
            app.keyboards.buttons["next"].tapWhenHittable()
            app.textFields["capture.lastName"].typeOnceFocused("Tester")
            app.keyboards.buttons["next"].tapWhenHittable()
            app.textFields["capture.company"].typeOnceFocused(company)
        }
        app.buttons["capture.save"].tapWhenHittable()
        XCTAssertTrue(app.buttons["event.scan"].waitForExistence(timeout: .screenTransition), "Save did not return to the event.")
    }

    /// Form rows are built only near the screen, so drag the form (in its right margin, above the
    /// Save bar) until the field exists and can be tapped. Same as `DemoPolishUITests`.
    private func revealInForm(_ field: XCUIElement) {
        let save = app.buttons["capture.save"]
        for _ in 0..<8 {
            if field.exists, field.isHittableNow, field.frame.maxY < save.frame.minY - 8 { break }
            let start = app.coordinate(withNormalizedOffset: .zero)
                .withOffset(CGVector(dx: app.frame.width * 0.8, dy: save.frame.minY - 24))
            start.press(forDuration: 0.05, thenDragTo: start.withOffset(CGVector(dx: 0, dy: -100)),
                        withVelocity: .slow, thenHoldForDuration: 0.2)
        }
        XCTAssertTrue(field.isHittableNow, "\(field) is not reachable.")
    }

    private func shot(_ name: String) {
        let attachment = XCTAttachment(screenshot: app.screenshot())
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
    }
}
