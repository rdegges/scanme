import XCTest

/// An admin hands the event's leads to marketing ops from the phone: pick a format, prepare, share.
@MainActor
final class ExportUITests: XCTestCase {
    private var app: XCUIApplication!

    override func setUp() {
        continueAfterFailure = false
    }

    private func launch(_ env: [String: String] = [:]) {
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        for (key, value) in env { app.launchEnvironment[key] = value }
        app.launch()
    }

    /// Create an event, open it, and save one manual lead without an email.
    private func captureLeadWithoutEmail(eventName: String) {
        let create = app.buttons["events.empty.create"]
        XCTAssertTrue(create.waitForExistence(timeout: 10))
        create.tap()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: .screenTransition))
        name.tap()
        name.typeOnceFocused(eventName)
        app.buttons["createEvent.submit"].tap()
        app.openCreatedEvent(eventName)

        app.buttons["event.capture"].tapWhenHittable()
        let first = app.textFields["capture.firstName"]
        XCTAssertTrue(first.waitForExistence(timeout: .screenTransition))
        first.tap()
        first.typeOnceFocused("Ada")
        let save = app.buttons["capture.save"]
        var scrolls = 0
        while !save.isHittableNow, scrolls < 4 { app.swipeUp(); scrolls += 1 }
        save.tap()
    }

    private func openExport() {
        let export = app.buttons["event.export"]
        XCTAssertTrue(export.waitForExistence(timeout: .screenTransition), "owners see Export leads in the toolbar")
        export.tap()
        XCTAssertTrue(app.staticTexts["export.footer"].waitForExistence(timeout: .screenTransition))
    }

    func testOwnerExportsAndSeesTheShareSheet() {
        launch()
        captureLeadWithoutEmail(eventName: "Export Show")
        openExport()

        app.buttons["export.prepare"].tap()
        let share = app.buttons["export.share"]
        XCTAssertTrue(share.waitForExistence(timeout: 10), "the export is prepared")
        // The lead has no email, so the CSV holds none: the count comes from the file itself.
        let footer = app.staticTexts["export.footer"]
        XCTAssertTrue(footer.label.contains("This file holds 0 leads."), footer.label)
        XCTAssertFalse(app.staticTexts["export.unsynced"].exists, "the lead reached the server")
        XCTAssertTrue(share.label.contains("scanme-export-show-") && share.label.hasSuffix(".csv"), share.label)
        share.tap()
        // The system share sheet.
        let sheet = app.otherElements["ActivityListView"]
        XCTAssertTrue(sheet.waitForExistence(timeout: 10), "the share sheet appears")
    }
}

extension ExportUITests {
    /// The capture cannot reach the server. Prepare still tries to send it first, then says
    /// plainly that it is not in the file, and the count is the file's, not this phone's.
    func testExportNamesTheLeadsThatDidNotReachTheServer() {
        launch(["UITEST_INGEST_FAILS": "1"])
        captureLeadWithoutEmail(eventName: "Offline Export")
        openExport()
        app.buttons["export.prepare"].tap()
        XCTAssertTrue(app.buttons["export.share"].waitForExistence(timeout: 10), "the export is prepared")
        let unsynced = app.staticTexts["export.unsynced"]
        XCTAssertTrue(unsynced.waitForExistence(timeout: .screenTransition), "the unsent lead is named")
        XCTAssertTrue(unsynced.label.hasPrefix("1 lead on this phone has not reached the server"), unsynced.label)
        XCTAssertTrue(unsynced.label.hasSuffix("Connect, then tap Prepare again."), unsynced.label)
        XCTAssertTrue(app.staticTexts["export.footer"].label.contains("This file holds 0 leads."))
        let share = app.buttons["export.share"]
        XCTAssertLessThan(unsynced.frame.maxY, share.frame.minY, "the warning comes before Share")
        XCTAssertFalse(app.staticTexts["export.rejected"].exists, "a lead still waiting is not called rejected")

        let again = app.buttons["export.prepareAgain"]
        XCTAssertTrue(again.exists, "the warning offers Prepare again")
        XCTAssertLessThan(again.frame.maxY, share.frame.minY)
        again.tap()
        XCTAssertTrue(app.buttons["export.share"].waitForExistence(timeout: 10), "a new file is prepared")
        XCTAssertTrue(app.staticTexts["export.unsynced"].waitForExistence(timeout: .screenTransition), "still offline: still named")
    }

    /// The server rejected the capture: connecting will not help, so the sheet says it was rejected
    /// and where to see why, not "connect".
    func testExportNamesARejectedLeadApart() {
        launch(["UITEST_INGEST_FAILS": "rejected"])
        captureLeadWithoutEmail(eventName: "Rejected Export")
        openExport()
        app.buttons["export.prepare"].tap()
        XCTAssertTrue(app.buttons["export.share"].waitForExistence(timeout: 10), "the export is prepared")
        let rejected = app.staticTexts["export.rejected"]
        XCTAssertTrue(rejected.waitForExistence(timeout: .screenTransition))
        XCTAssertEqual(rejected.label,
                       "1 lead was rejected by the server and is not in this file. Open it in the lead list to see why.")
        XCTAssertFalse(app.staticTexts["export.unsynced"].exists, "no 'connect' line for a rejected lead")
    }
}
