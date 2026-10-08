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
        _ = name.waitForExistence(timeout: 5)
        name.tap(); name.typeOnceFocused("KubeCon 2026")
        app.buttons["createEvent.keyboardDone"].tap()
        shot("01b-new-event")
        app.buttons["createEvent.submit"].tap()

        app.staticTexts["KubeCon 2026"].tapWhenHittable()
        _ = app.navigationBars["KubeCon 2026"].waitForExistence(timeout: 5)
        shot("02-event-detail")

        app.buttons["event.scan"].tap()
        let shutter = app.buttons["capture.shutter"]
        _ = shutter.waitForExistence(timeout: 5)
        wait(for: [expectation(for: NSPredicate(format: "isHittable == true"), evaluatedWith: shutter)], timeout: 5)
        shot("03-capture")
        shutter.tap()
        Thread.sleep(forTimeInterval: 2.5)  // let the recent-capture chips resolve
        shot("04-capture-with-recent")
        let hot = app.buttons["capture.recent.hot"].firstMatch
        XCTAssertTrue(hot.waitForExistence(timeout: 5))
        hot.tap()
        XCTAssertEqual(hot.label, "Unmark hot")
        XCTAssertFalse(app.buttons["lead.close"].exists, "flagging hot must not also open review")
        hot.tap()
        // Recent captures open a sheet: it needs an explicit exit even when no edits are made.
        let recent = app.buttons["capture.recent.review"].firstMatch
        XCTAssertTrue(recent.waitForExistence(timeout: 5))
        recent.tap()
        let close = app.buttons["lead.close"]
        XCTAssertTrue(close.waitForExistence(timeout: 5))
        XCTAssertEqual(close.label, "Done")
        close.tap()
        XCTAssertTrue(app.buttons["capture.shutter"].waitForExistence(timeout: 5))
        app.buttons["capture.done"].tap()

        _ = app.navigationBars["KubeCon 2026"].waitForExistence(timeout: 5)
        shot("05-event-detail-with-leads")

        app.buttons["event.stats"].tap()
        _ = app.navigationBars["Stats"].waitForExistence(timeout: 5)
        Thread.sleep(forTimeInterval: 1.5)
        shot("06-stats")

        // Leads list.
        app.navigationBars.buttons.firstMatch.tap()  // back to event detail
        _ = app.navigationBars["KubeCon 2026"].waitForExistence(timeout: 5)
        app.buttons["event.viewLeads"].tap()
        _ = app.navigationBars["Leads"].waitForExistence(timeout: 5)
        shot("07-leads")

        // A lead as a contact card.
        let firstLead = app.staticTexts["Ada Lovelace"].firstMatch
        XCTAssertTrue(firstLead.waitForExistence(timeout: 5))
        firstLead.tap()
        XCTAssertTrue(app.buttons["lead.save"].waitForExistence(timeout: 5))
        shot("08-lead")
        let original = app.buttons["lead.photo.open"]
        XCTAssertTrue(original.waitForExistence(timeout: 5))
        original.tap()
        XCTAssertTrue(app.buttons["lead.photo.done"].waitForExistence(timeout: 5))
        shot("08b-captured-photo")
        app.buttons["lead.photo.done"].tap()
        app.navigationBars.buttons.firstMatch.tapWhenHittable()

        // Back through the event to the events home, where the account menu lives.
        app.navigationBars.buttons.firstMatch.tapWhenHittable()
        app.navigationBars.buttons.firstMatch.tapWhenHittable()
        let menu = app.buttons["events.accountMenu"]
        XCTAssertTrue(menu.waitForExistence(timeout: 5))
        menu.tap()
        app.buttons["Settings"].tap()
        XCTAssertTrue(app.navigationBars["Settings"].waitForExistence(timeout: 5))
        shot("09-settings")
    }

    private func shot(_ name: String) {
        let a = XCTAttachment(screenshot: XCUIScreen.main.screenshot())
        a.name = name + suffix
        a.lifetime = .keepAlways
        add(a)
    }
}
