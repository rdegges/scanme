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
        XCTAssertTrue(name.waitForExistence(timeout: .screenTransition))
        name.tap()
        name.typeOnceFocused("Admin Show")
        XCTAssertTrue(name.waitForValue("Admin Show"), "the event name holds \(String(describing: name.value))")
        app.buttons["createEvent.submit"].tap()
        app.openCreatedEvent("Admin Show")

        // Custom fields live on their own screen, reached from the edit sheet.
        let edit = app.buttons["event.edit"]
        XCTAssertTrue(edit.waitForExistence(timeout: .screenTransition), "owners see Edit")
        edit.tap()
        let fields = app.buttons["editEvent.fields"]
        for _ in 0..<8 {
            if fields.isHittableNow { break }
            app.swipeUp()
        }
        XCTAssertTrue(fields.waitForExistence(timeout: .screenTransition))
        fields.tap()
        let label = app.textFields["fields.label"]
        XCTAssertTrue(label.waitForExistence(timeout: .screenTransition))
        label.tap()
        label.typeOnceFocused("Budget (USD)")
        // In run 51731147071 Add ran while the field still held only "B", so the list showed "B".
        XCTAssertTrue(label.waitForValue("Budget (USD)"), "the label holds \(String(describing: label.value))")
        let add = app.buttons["fields.add"]
        XCTAssertTrue(add.isEnabled, "a label is enough for a text field")
        add.tap()
        XCTAssertTrue(app.staticTexts["Budget (USD)"].waitForExistence(timeout: .screenTransition), "the field is listed")
        app.navigationBars["Custom fields"].buttons.firstMatch.tap()
        XCTAssertTrue(app.navigationBars["Edit Event"].waitForExistence(timeout: .screenTransition))
        app.buttons["Cancel"].tap()

        // The detail's collapsed details card lists the field after any visit to the sheet.
        let details = app.staticTexts["Event details"]
        XCTAssertTrue(details.waitForExistence(timeout: .screenTransition))
        details.tapWhenHittable()
        XCTAssertTrue(app.staticTexts["Budget (USD)"].waitForExistence(timeout: .screenTransition), "the capture form will ask it")

        // Archive: the event leaves Active and shows under Past.
        app.buttons["event.edit"].tap()
        XCTAssertTrue(app.navigationBars["Edit Event"].waitForExistence(timeout: .screenTransition))
        let archive = app.buttons["editEvent.archive"]
        var scrolls = 0
        while !archive.isHittableNow, scrolls < 8 { app.swipeUp(); scrolls += 1 }
        XCTAssertTrue(archive.waitForExistence(timeout: .screenTransition), "archive action")
        archive.tap()
        app.buttons["editEvent.archive.confirm"].firstMatch.tap()
        XCTAssertTrue(app.buttons["events.empty.create"].waitForExistence(timeout: 10), "Active is empty again")
        app.segmentedControls["events.scope"].buttons["Past"].tap()
        XCTAssertTrue(app.staticTexts["Admin Show"].waitForExistence(timeout: .screenTransition), "the archived event is under Past")
    }

    func testMemberSeesNoAdminControls() {
        launch(role: "member")
        XCTAssertTrue(app.staticTexts["No active events"].waitForExistence(timeout: 10), "members get the ask-an-admin empty state")
        XCTAssertFalse(app.buttons["events.create"].exists, "members cannot create events")
        XCTAssertFalse(app.buttons["events.empty.create"].exists, "nor from the empty state")
    }
}
