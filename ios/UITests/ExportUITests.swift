import XCTest

/// An admin hands the event's leads to marketing ops from the phone: pick a format, prepare, share.
@MainActor
final class ExportUITests: XCTestCase {
    private var app: XCUIApplication!

    override func setUp() {
        continueAfterFailure = false
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        app.launch()
    }

    func testOwnerExportsAndSeesTheShareSheet() {
        let create = app.buttons["events.empty.create"]
        XCTAssertTrue(create.waitForExistence(timeout: 10))
        create.tap()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: 5))
        name.tap()
        name.typeOnceFocused("Export Show")
        app.buttons["createEvent.submit"].tap()
        let row = app.staticTexts["Export Show"]
        XCTAssertTrue(row.waitForExistence(timeout: 5))
        row.tapWhenHittable()

        // One lead without an email: the CSV footer must say 0 of 1.
        app.buttons["event.capture"].tapWhenHittable()
        let first = app.textFields["capture.firstName"]
        XCTAssertTrue(first.waitForExistence(timeout: 8))
        first.tap()
        first.typeOnceFocused("Ada")
        let save = app.buttons["capture.save"]
        var scrolls = 0
        while !save.isHittable, scrolls < 4 { app.swipeUp(); scrolls += 1 }
        save.tap()

        let export = app.buttons["event.export"]
        XCTAssertTrue(export.waitForExistence(timeout: 8), "owners see Export leads in the toolbar")
        export.tap()
        let footer = app.staticTexts["export.footer"]
        XCTAssertTrue(footer.waitForExistence(timeout: 5))
        XCTAssertTrue(footer.label.contains("0 of 1"), "the footer counts leads with an email: \(footer.label)")

        app.buttons["export.prepare"].tap()
        let share = app.buttons["export.share"]
        XCTAssertTrue(share.waitForExistence(timeout: 10), "the export is prepared")
        XCTAssertTrue(share.label.contains("scanme-export-show-") && share.label.hasSuffix(".csv"), share.label)
        share.tap()
        // The system share sheet.
        let sheet = app.otherElements["ActivityListView"]
        XCTAssertTrue(sheet.waitForExistence(timeout: 10), "the share sheet appears")
    }
}
