import XCTest

/// A lead is a contact card: reach them now, see who captured them, and delete when allowed.
@MainActor
final class LeadDetailUITests: XCTestCase {
    private var app: XCUIApplication!

    override func setUp() {
        continueAfterFailure = false
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        app.launchEnvironment["UITEST_TEAMMATE"] = "present"
        app.launchEnvironment["UITEST_COPY_CONFIRM_HOLD"] = "30"
        app.launch()
    }

    private func openTeammate() {
        let create = app.buttons["events.empty.create"]
        XCTAssertTrue(create.waitForExistence(timeout: 10))
        create.tap()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: .screenTransition))
        name.tap()
        name.typeOnceFocused("Card Show")
        app.buttons["createEvent.submit"].tap()
        app.openCreatedEvent("Card Show")
        let viewLeads = app.buttons["event.viewLeads"]
        XCTAssertTrue(viewLeads.waitForExistence(timeout: .screenTransition))
        viewLeads.tap()

        let grace = app.staticTexts["Grace Hopper"]
        XCTAssertTrue(grace.waitForExistence(timeout: 10))
        grace.tap()
        XCTAssertTrue(app.buttons["lead.save"].waitForExistence(timeout: .screenTransition))
    }

    func testUnsavedEditsAskBeforeLeaving() {
        openTeammate()
        let company = app.textFields["lead.company"]
        XCTAssertTrue(company.waitForExistence(timeout: .screenTransition))
        company.tap()
        let previous = company.value as? String ?? ""
        company.typeOnceFocused(String(repeating: XCUIKeyboardKey.delete.rawValue, count: previous.count) + "Changed company")
        XCTAssertEqual(company.label, "Company")
        app.buttons["lead.close"].tap()
        XCTAssertTrue(app.buttons["lead.discard"].firstMatch.waitForExistence(timeout: .screenTransition))
        app.buttons["Keep editing"].firstMatch.tap()
        XCTAssertEqual(company.value as? String, "Changed company")
        app.buttons["lead.close"].tap()
        app.buttons["lead.discard"].firstMatch.tap()
        XCTAssertTrue(app.navigationBars["Leads"].waitForExistence(timeout: .screenTransition))
        XCTAssertFalse(app.staticTexts["Changed company"].exists)
        app.staticTexts["Grace Hopper"].tap()
        XCTAssertTrue(company.waitForExistence(timeout: .screenTransition))
        XCTAssertEqual(company.value as? String, previous)
    }

    func testCardActionsAttributionAndDelete() {
        openTeammate()

        // The card: who, how to reach them, who captured them. Grace has an email and no phone.
        XCTAssertTrue(app.buttons["lead.action.email"].waitForExistence(timeout: .screenTransition), "email action")
        XCTAssertTrue(app.buttons["lead.action.copy"].exists, "copy action")
        XCTAssertFalse(app.buttons["lead.action.call"].exists, "no phone, no call action")
        XCTAssertEqual(app.staticTexts["lead.attribution"].label, "Captured by Grace Hopper")
        let copy = app.buttons["lead.action.copy"]
        copy.tap()
        XCTAssertTrue(copy.staticTexts["Copied"].waitForExistence(timeout: .screenTransition), "copy confirms")

        // The owner may delete a teammate's lead; it asks first, then the list no longer has her.
        let delete = app.buttons["lead.delete"]
        var scrolls = 0
        while !delete.exists, scrolls < 5 { app.swipeUp(); scrolls += 1 }
        XCTAssertTrue(delete.waitForExistence(timeout: .screenTransition), "owners can delete")
        delete.tap()
        app.buttons["lead.delete.confirm"].firstMatch.tap()
        XCTAssertTrue(app.navigationBars["Leads"].waitForExistence(timeout: .screenTransition), "back on the list")
        XCTAssertTrue(app.staticTexts["Grace Hopper"].waitForNonExistence(timeout: .screenTransition), "the lead is gone for the team")
    }
}
