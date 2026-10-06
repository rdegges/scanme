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
        app.launch()
    }

    private func openTeammate() {
        let create = app.buttons["events.empty.create"]
        XCTAssertTrue(create.waitForExistence(timeout: 10))
        create.tap()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: 5))
        name.tap()
        name.typeText("Card Show")
        app.buttons["createEvent.submit"].tap()
        let row = app.staticTexts["Card Show"]
        XCTAssertTrue(row.waitForExistence(timeout: 5))
        row.tap()
        let viewLeads = app.buttons["event.viewLeads"]
        XCTAssertTrue(viewLeads.waitForExistence(timeout: 5))
        viewLeads.tap()

        let grace = app.staticTexts["Grace Hopper"]
        XCTAssertTrue(grace.waitForExistence(timeout: 10))
        grace.tap()
        XCTAssertTrue(app.buttons["lead.save"].waitForExistence(timeout: 5))
    }

    func testUnsavedEditsAskBeforeLeaving() {
        openTeammate()
        let company = app.textFields["lead.company"]
        XCTAssertTrue(company.waitForExistence(timeout: 5))
        company.tap()
        let previous = company.value as? String ?? ""
        company.typeText(String(repeating: XCUIKeyboardKey.delete.rawValue, count: previous.count) + "Changed company")
        XCTAssertEqual(company.label, "Company")
        app.buttons["lead.close"].tap()
        XCTAssertTrue(app.buttons["lead.discard"].firstMatch.waitForExistence(timeout: 5))
        app.buttons["Keep editing"].firstMatch.tap()
        XCTAssertEqual(company.value as? String, "Changed company")
        app.buttons["lead.close"].tap()
        app.buttons["lead.discard"].firstMatch.tap()
        XCTAssertTrue(app.navigationBars["Leads"].waitForExistence(timeout: 5))
        XCTAssertFalse(app.staticTexts["Changed company"].exists)
        app.staticTexts["Grace Hopper"].tap()
        XCTAssertTrue(company.waitForExistence(timeout: 5))
        XCTAssertEqual(company.value as? String, previous)
    }

    func testCardActionsAttributionAndDelete() {
        openTeammate()

        // The card: who, how to reach them, who captured them. Grace has an email and no phone.
        XCTAssertTrue(app.buttons["lead.action.email"].waitForExistence(timeout: 5), "email action")
        XCTAssertTrue(app.buttons["lead.action.copy"].exists, "copy action")
        XCTAssertFalse(app.buttons["lead.action.call"].exists, "no phone, no call action")
        XCTAssertEqual(app.staticTexts["lead.attribution"].label, "Captured by Grace Hopper")
        let copy = app.buttons["lead.action.copy"]
        copy.tap()
        // "Copied" shows for only 1.5 s. Read the label as soon as the tap returns: a wait first
        // polls after about 1 s, which on a slow CI runner lands after the label has reverted.
        // One snapshot: a second `copy.label` read for the message could show the reverted text.
        let confirmation = copy.label
        XCTAssertTrue(confirmation.contains("Copied"), "copy confirms, but the button read \"\(confirmation)\"")

        // The owner may delete a teammate's lead; it asks first, then the list no longer has her.
        let delete = app.buttons["lead.delete"]
        var scrolls = 0
        while !delete.exists, scrolls < 5 { app.swipeUp(); scrolls += 1 }
        XCTAssertTrue(delete.waitForExistence(timeout: 5), "owners can delete")
        delete.tap()
        app.buttons["lead.delete.confirm"].firstMatch.tap()
        XCTAssertTrue(app.navigationBars["Leads"].waitForExistence(timeout: 5), "back on the list")
        XCTAssertTrue(app.staticTexts["Grace Hopper"].waitForNonExistence(timeout: 5), "the lead is gone for the team")
    }
}
