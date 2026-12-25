import XCTest

/// A design-QA screenshot tour. Navigates the screens in UITEST mode
/// and attaches a screenshot of each so a human (or the maintainer) can eyeball the redesign. Run with
/// `-only-testing:ScanmeUITests/ScreenshotTourUITests` and export attachments from the .xcresult.
@MainActor
final class ScreenshotTourUITests: XCTestCase {
    private var app: XCUIApplication!

    func testCaptureScreens() { tour(dark: false) }

    /// The same tour in dark mode, so every screen is checked in both appearances.
    func testCaptureScreensDark() { tour(dark: true) }

    private var suffix = ""

    private func tour(dark: Bool) {
        suffix = dark ? "-dark" : ""
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        if dark { app.launchEnvironment["UITEST_APPEARANCE"] = "dark" }
        app.launch()

        _ = app.buttons["events.empty.create"].waitForExistence(timeout: 10)
        shot("01-events-empty")

        app.buttons["events.empty.create"].tap()
        let name = app.textFields["createEvent.name"]
        _ = name.waitForExistence(timeout: .screenTransition)
        name.tap(); name.typeOnceFocused("KubeCon 2026")
        app.buttons["createEvent.keyboardDone"].tapWhenHittable()
        shot("01b-new-event")
        app.buttons["createEvent.submit"].tap()
        app.openCreatedEvent("KubeCon 2026")
        _ = app.navigationBars["KubeCon 2026"].waitForExistence(timeout: .screenTransition)
        shot("02-event-detail")

        app.buttons["event.scan"].tapWhenHittable(timeout: .screenTransition)
        let shutter = app.buttons["capture.shutter"]
        _ = shutter.waitForExistence(timeout: .screenTransition)
        _ = shutter.waitUntilHittable()
        shot("03-capture")
        shutter.tap()
        Thread.sleep(forTimeInterval: 2.5)  // let the recent-capture chips resolve
        shot("04-capture-with-recent")
        let hot = app.buttons["capture.recent.hot"].firstMatch
        XCTAssertTrue(hot.waitForExistence(timeout: .screenTransition))
        hot.tap()
        XCTAssertEqual(hot.label, "Unmark hot")
        XCTAssertFalse(app.buttons["lead.close"].exists, "flagging hot must not also open review")
        hot.tap()
        // Recent captures open a sheet: it needs an explicit exit even when no edits are made.
        let recent = app.buttons["capture.recent.review"].firstMatch
        XCTAssertTrue(recent.waitForExistence(timeout: .screenTransition))
        recent.tap()
        let close = app.buttons["lead.close"]
        XCTAssertTrue(close.waitForExistence(timeout: .screenTransition))
        XCTAssertEqual(close.label, "Done")
        close.tap()
        XCTAssertTrue(app.buttons["capture.shutter"].waitForExistence(timeout: .screenTransition))
        app.buttons["capture.done"].tapWhenHittable(timeout: .screenTransition)

        _ = app.navigationBars["KubeCon 2026"].waitForExistence(timeout: .screenTransition)
        shot("05-event-detail-with-leads")

        app.buttons["event.stats"].tapWhenHittable(timeout: .screenTransition)
        _ = app.navigationBars["Stats"].waitForExistence(timeout: .screenTransition)
        Thread.sleep(forTimeInterval: 1.5)
        shot("06-stats")

        // Leads list.
        app.navigationBars.buttons.firstMatch.tapWhenHittable(timeout: .screenTransition)  // back to event detail
        _ = app.navigationBars["KubeCon 2026"].waitForExistence(timeout: .screenTransition)
        app.buttons["event.viewLeads"].tapWhenHittable(timeout: .screenTransition)
        _ = app.navigationBars["Leads"].waitForExistence(timeout: .screenTransition)
        shot("07-leads")

        // A lead as a contact card.
        let firstLead = app.staticTexts["Ada Lovelace"].firstMatch
        XCTAssertTrue(firstLead.waitForExistence(timeout: .screenTransition))
        firstLead.tap()
        XCTAssertTrue(app.buttons["lead.save"].waitForExistence(timeout: .screenTransition))
        shot("08-lead")
        let original = app.buttons["lead.photo.open"]
        XCTAssertTrue(original.waitForExistence(timeout: .screenTransition))
        original.tap()
        XCTAssertTrue(app.buttons["lead.photo.done"].waitForExistence(timeout: .screenTransition))
        shot("08b-captured-photo")
        app.buttons["lead.photo.done"].tapWhenHittable(timeout: .screenTransition)
        app.navigationBars.buttons.firstMatch.tapWhenHittable()

        // Back through the event to the events home, where the account menu lives.
        app.navigationBars.buttons.firstMatch.tapWhenHittable()
        app.navigationBars.buttons.firstMatch.tapWhenHittable()
        let menu = app.buttons["events.accountMenu"]
        XCTAssertTrue(menu.waitForExistence(timeout: .screenTransition))
        menu.tap()
        app.buttons["Settings"].tapWhenHittable(timeout: .screenTransition)
        XCTAssertTrue(app.navigationBars["Settings"].waitForExistence(timeout: .screenTransition))
        shot("09-settings")
    }

    private func shot(_ name: String) {
        let a = XCTAttachment(screenshot: XCUIScreen.main.screenshot())
        a.name = name + suffix
        a.lifetime = .keepAlways
        add(a)
    }
}
