import XCTest

/// The lead list is the team's: a teammate's lead appears after a pull, editing it keeps the fields
/// they set, and a lead they deleted disappears on refresh. `UITEST_TEAMMATE` drives `FakeAPI`.
@MainActor
final class SharedLeadSyncUITests: XCTestCase {
    private var app: XCUIApplication!

    override func setUp() {
        continueAfterFailure = false
    }

    private func launch(teammate: String) {
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        app.launchEnvironment["UITEST_TEAMMATE"] = teammate
        app.launch()
    }

    /// Create an event and open it (the event screen pulls the event's leads on appear).
    private func openEvent(eventName: String) {
        let create = app.buttons["events.empty.create"]
        XCTAssertTrue(create.waitForExistence(timeout: 10))
        create.tap()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: 5))
        name.tap()
        name.typeText(eventName)
        app.buttons["createEvent.submit"].tap()
        let row = app.staticTexts[eventName]
        XCTAssertTrue(row.waitForExistence(timeout: 5))
        row.tap()
    }

    /// Create an event and open its lead list (the list pulls from the server on appear).
    private func openLeadList(eventName: String) {
        openEvent(eventName: eventName)
        let leads = app.buttons["event.viewLeads"]
        XCTAssertTrue(leads.waitForExistence(timeout: 5))
        leads.tap()
    }

    /// Waits until the At a glance "Captured" tile reads `count`.
    private func waitForCaptured(_ count: Int, timeout: TimeInterval = 5) -> Bool {
        let tile = app.descendants(matching: .any).matching(identifier: "event.count").firstMatch
        let reads = NSPredicate(format: "label == %@", "Captured: \(count)")
        let expectation = XCTNSPredicateExpectation(predicate: reads, object: tile)
        return XCTWaiter().wait(for: [expectation], timeout: timeout) == .completed
    }

    func testTeammateLeadCountsAtAGlanceWithoutOpeningLeads() {
        launch(teammate: "present")
        openEvent(eventName: "Shared Show")
        // The teammate's lead exists only on the server; opening the event must pull it.
        XCTAssertTrue(waitForCaptured(1), "At a glance counts the team's lead without visiting Leads")
    }

    func testTeammateLeadAppearsAfterPull() {
        launch(teammate: "present")
        openLeadList(eventName: "Shared Show")
        XCTAssertTrue(app.staticTexts["Grace Hopper"].waitForExistence(timeout: 10), "a teammate's lead is listed")
        XCTAssertTrue(app.staticTexts["US Navy"].exists)
    }

    func testEditingATeammateLeadKeepsTheirOtherFields() {
        launch(teammate: "present")
        openLeadList(eventName: "Shared Show")
        let row = app.staticTexts["Grace Hopper"]
        XCTAssertTrue(row.waitForExistence(timeout: 10))
        row.tap()
        let notes = visibleNotesField()
        XCTAssertTrue(notes.waitForExistence(timeout: 5), "lead detail opened for the teammate's lead")
        notes.tap()
        notes.typeText(" Follow up Tuesday.")
        app.buttons["lead.save"].tap()
        // Back on the list: the fields we did not touch are still the teammate's.
        XCTAssertTrue(app.staticTexts["Grace Hopper"].waitForExistence(timeout: 10))
        XCTAssertTrue(app.staticTexts["US Navy"].exists, "company untouched by a notes edit")
        // A second pull must not undo the edit: the PATCH landed, so the server's copy carries it.
        pullToRefresh()
        XCTAssertTrue(app.staticTexts["Grace Hopper"].waitForExistence(timeout: 10))
        app.staticTexts["Grace Hopper"].tap()
        let reopened = visibleNotesField()
        XCTAssertTrue(reopened.waitForExistence(timeout: 5))
        XCTAssertTrue((reopened.value as? String)?.contains("Follow up Tuesday.") == true,
                      "the edit survives a pull after its PATCH landed")
    }

    private func visibleNotesField() -> XCUIElement {
        // Form virtualizes rows outside the viewport. Find the actual input after scrolling;
        // do not assume a below-the-fold Notes field already exists in the accessibility tree.
        for _ in 0..<8 {
            let field = app.textViews["lead.notes"].exists ? app.textViews["lead.notes"] : app.textFields["lead.notes"]
            if field.exists, field.isHittable { return field }
            app.swipeUp()
        }
        return app.textViews["lead.notes"].exists ? app.textViews["lead.notes"] : app.textFields["lead.notes"]
    }

    private func pullToRefresh() {
        let list = app.collectionViews.firstMatch.exists ? app.collectionViews.firstMatch : app.tables.firstMatch
        let start = list.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.3))
        start.press(forDuration: 0.1, thenDragTo: list.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.9)))
    }

    func testLeadDeletedOnServerDisappearsOnTheNextPull() {
        launch(teammate: "vanishes")
        // Opening the event is the first pull, so the teammate's lead is counted there.
        openEvent(eventName: "Shared Show")
        XCTAssertTrue(waitForCaptured(1), "present on the first pull")
        // The list's pull: the fake no longer returns the lead, and a complete pull removes it.
        let leads = app.buttons["event.viewLeads"]
        XCTAssertTrue(leads.waitForExistence(timeout: 5))
        leads.tap()
        XCTAssertTrue(app.buttons["leads.empty.scan"].waitForExistence(timeout: 15), "removed after a complete pull")
        XCTAssertFalse(app.staticTexts["Grace Hopper"].exists)
        app.navigationBars.buttons.firstMatch.tap()  // back to event detail
        XCTAssertTrue(waitForCaptured(0), "At a glance drops the deleted lead")
    }
}
