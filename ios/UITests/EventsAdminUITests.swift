import XCTest

/// Admins run events: edit them, add the custom questions the team asks every lead, and archive
/// them into Past. Members get a list they cannot edit and a clear empty state.
@MainActor
final class EventsAdminUITests: XCTestCase {
    private var app: XCUIApplication!

    override func setUp() {
        continueAfterFailure = false
    }

    private func launch(role: String? = nil) {
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        if let role { app.launchEnvironment["UITEST_ROLE"] = role }
        app.launch()
    }

    func testOwnerAddsACustomFieldAndArchivesTheEvent() {
        launch()
        let create = app.buttons["events.empty.create"]
        XCTAssertTrue(create.waitForExistence(timeout: 10))
        create.tap()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: 5))
        name.tap()
        name.typeOnceFocused("Admin Show")
        app.buttons["createEvent.submit"].tap()
        let row = app.staticTexts["Admin Show"]
        XCTAssertTrue(row.waitForExistence(timeout: .screenTransition))
        row.tapWhenHittable()

        // Custom fields live on their own screen, reached from the edit sheet.
        let edit = app.buttons["event.edit"]
        XCTAssertTrue(edit.waitForExistence(timeout: 5), "owners see Edit")
        edit.tap()
        let fields = app.buttons["editEvent.fields"]
        for _ in 0..<8 {
            if fields.exists && fields.isHittable { break }
            app.swipeUp()
        }
        XCTAssertTrue(fields.waitForExistence(timeout: 5))
        fields.tap()
        let label = app.textFields["fields.label"]
        XCTAssertTrue(label.waitForExistence(timeout: 5))
        label.tap()
        label.typeOnceFocused("Budget (USD)")
        let add = app.buttons["fields.add"]
        XCTAssertTrue(add.isEnabled, "a label is enough for a text field")
        add.tap()
        XCTAssertTrue(app.staticTexts["Budget (USD)"].waitForExistence(timeout: 5), "the field is listed")
        app.navigationBars["Custom fields"].buttons.firstMatch.tap()
        XCTAssertTrue(app.navigationBars["Edit Event"].waitForExistence(timeout: 5))
        app.buttons["Cancel"].tap()

        // The detail's collapsed details card lists the field after any visit to the sheet.
        let details = app.staticTexts["Event details"]
        XCTAssertTrue(details.waitForExistence(timeout: 5))
        details.tapWhenHittable()
        XCTAssertTrue(app.staticTexts["Budget (USD)"].waitForExistence(timeout: 5), "the capture form will ask it")

        // Archive: the event leaves Active and shows under Past.
        app.buttons["event.edit"].tap()
        XCTAssertTrue(app.navigationBars["Edit Event"].waitForExistence(timeout: 5))
        let archive = app.buttons["editEvent.archive"]
        var scrolls = 0
        while !archive.isHittable, scrolls < 8 { app.swipeUp(); scrolls += 1 }
        XCTAssertTrue(archive.waitForExistence(timeout: 5), "archive action")
        archive.tap()
        app.buttons["editEvent.archive.confirm"].firstMatch.tap()
        XCTAssertTrue(app.buttons["events.empty.create"].waitForExistence(timeout: 10), "Active is empty again")
        app.segmentedControls["events.scope"].buttons["Past"].tap()
        XCTAssertTrue(app.staticTexts["Admin Show"].waitForExistence(timeout: 5), "the archived event is under Past")
    }

    func testMemberSeesNoAdminControls() {
        launch(role: "member")
        XCTAssertTrue(app.staticTexts["No active events"].waitForExistence(timeout: 10), "members get the ask-an-admin empty state")
        XCTAssertFalse(app.buttons["events.create"].exists, "members cannot create events")
        XCTAssertFalse(app.buttons["events.empty.create"].exists, "nor from the empty state")
    }
}
