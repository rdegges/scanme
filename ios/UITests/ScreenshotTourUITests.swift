import XCTest

/// Not a pass/fail test — a design-QA screenshot tour. Navigates the elevated screens in UITEST mode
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
        name.tap(); name.typeText("KubeCon 2026")
        app.buttons["createEvent.submit"].tap()

        app.staticTexts["KubeCon 2026"].tap()
        _ = app.navigationBars["KubeCon 2026"].waitForExistence(timeout: 5)
        shot("02-event-detail")

        app.buttons["event.scan"].tap()
        let shutter = app.buttons["capture.shutter"]
        _ = shutter.waitForExistence(timeout: 5)
        wait(for: [expectation(for: NSPredicate(format: "isHittable == true"), evaluatedWith: shutter)], timeout: 5)
        shot("03-capture")
        shutter.tap()
        shutter.tap()
        Thread.sleep(forTimeInterval: 2.5)  // let the recent-capture chips resolve
        shot("04-capture-with-recent")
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
        let firstLead = app.cells.firstMatch
        if firstLead.waitForExistence(timeout: 5) {
            firstLead.tap()
            _ = app.buttons["lead.save"].waitForExistence(timeout: 5)
            shot("08-lead")
            app.navigationBars.buttons.firstMatch.tap()
        }

        // Settings (best-effort — toolbar Menu identifiers don't always surface in XCUITest;
        // this is a screenshot tour, so a miss here shouldn't fail the run).
        app.navigationBars.buttons.firstMatch.tap()  // back
        let menu = app.buttons["events.accountMenu"]
        if menu.waitForExistence(timeout: 3), menu.isHittable {
            menu.tap()
            let settings = app.buttons["Settings"]
            if settings.waitForExistence(timeout: 3) {
                settings.tap()
                _ = app.navigationBars["Settings"].waitForExistence(timeout: 5)
                shot("09-settings")
            }
        }
    }

    private func shot(_ name: String) {
        let a = XCTAttachment(screenshot: XCUIScreen.main.screenshot())
        a.name = name + suffix
        a.lifetime = .keepAlways
        add(a)
    }
}
