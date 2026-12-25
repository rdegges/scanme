import XCTest

/// The lead list is the team's: a teammate's lead appears after a pull, editing it keeps the fields
/// they set, and a lead they deleted disappears on refresh. `UITEST_TEAMMATE` drives `FakeAPI`.
@MainActor
final class SharedLeadSyncUITests: XCTestCase {
    private var app: XCUIApplication!

    override func setUp() {
        continueAfterFailure = false
    }

    private func launch(teammate: String, _ env: [String: String] = [:]) {
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        app.launchEnvironment["UITEST_TEAMMATE"] = teammate
        for (key, value) in env { app.launchEnvironment[key] = value }
        app.launch()
    }

    /// Create an event and open it (the event screen pulls the event's leads on appear).
    private func openEvent(eventName: String) {
        let create = app.buttons["events.empty.create"]
        XCTAssertTrue(create.waitForExistence(timeout: 10))
        create.tap()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: .screenTransition))
        name.tap()
        name.typeOnceFocused(eventName)
        app.buttons["createEvent.submit"].tap()
        app.openCreatedEvent(eventName)
    }

    /// Create an event and open its lead list (the list pulls from the server on appear).
    private func openLeadList(eventName: String) {
        openEvent(eventName: eventName)
        let leads = app.buttons["event.viewLeads"]
        XCTAssertTrue(leads.waitForExistence(timeout: .screenTransition))
        leads.tap()
    }

    /// Waits until the At a glance "Captured" tile reads `count`.
    private func waitForCaptured(_ count: Int, timeout: TimeInterval = .dataSettled) -> Bool {
        let tile = app.descendants(matching: .any).matching(identifier: "event.count").firstMatch
        let reads = NSPredicate(format: "label == %@", "Captured: \(count)")
        let expectation = XCTNSPredicateExpectation(predicate: reads, object: tile)
        return XCTWaiter().wait(for: [expectation], timeout: timeout) == .completed
    }

    /// Waits until the At a glance tile with this accessibility label exists ("Hot: 1").
    private func waitForTile(_ label: String, timeout: TimeInterval = .dataSettled) -> Bool {
        app.descendants(matching: .any).matching(NSPredicate(format: "label == %@", label)).firstMatch
            .waitForExistence(timeout: timeout)
    }

    /// The Captured tile never reads `count` within `window`: a duplicate would show up as one more.
    private func capturedNeverReads(_ count: Int, within window: TimeInterval) -> Bool {
        !waitForCaptured(count, timeout: window)
    }

    /// From the event screen: save one manual lead and land back on the event screen.
    private func captureLead(named first: String) {
        app.buttons["event.capture"].tap()
        let field = app.textFields["capture.firstName"]
        XCTAssertTrue(field.waitForExistence(timeout: .screenTransition))
        field.tap()
        field.typeOnceFocused(first)
        let save = app.buttons["capture.save"]
        XCTAssertTrue(save.waitForExistence(timeout: .screenTransition))
        save.tap()
        XCTAssertTrue(app.buttons["event.capture"].waitForExistence(timeout: .screenTransition), "back on the event screen")
    }

    /// Issue #119 as reported: a rep signs in on a fresh phone and opens the event. At a glance
    /// must show the team's lead (and its Hot flag) at once, before Leads was ever visited.
    func testFreshSignInShowsTheTeamsLeadAtAGlance() {
        launch(teammate: "present", ["UITEST_SIGNED_OUT": "1", "UITEST_AUTH_METHODS": "otp,dev"])
        let email = app.textFields["signin.email"]
        XCTAssertTrue(email.waitForExistence(timeout: 10), "starts on the sign-in screen")
        email.tap()
        email.typeOnceFocused("rep@example.com")
        app.buttons["signin.dev"].tap()
        XCTAssertTrue(app.navigationBars["Events"].waitForExistence(timeout: 10), "signed in")
        openEvent(eventName: "Fresh Phone Show")
        XCTAssertTrue(waitForCaptured(1), "Captured counts the teammate's server-only lead")
        XCTAssertTrue(waitForTile("Hot: 1"), "the teammate's hot flag counts too")
        XCTAssertTrue(waitForTile("To review: 0"))
        let shot = XCTAttachment(screenshot: app.screenshot())
        shot.name = "event-at-a-glance-after-sign-in"
        shot.lifetime = .keepAlways
        add(shot)
    }

    /// The rep's own capture and the teammate's lead each count once: the pull that runs when the
    /// event screen reappears after Save (while the ingest may still be in flight) must not add a
    /// copy of the rep's lead, and a trip to Leads and back must not either.
    func testOwnCaptureAndTeammateLeadEachCountOnce() {
        launch(teammate: "present")
        openEvent(eventName: "Shared Show")
        XCTAssertTrue(waitForCaptured(1), "the teammate's lead")
        captureLead(named: "Ada")
        XCTAssertTrue(waitForCaptured(2), "the rep's capture joins the teammate's lead")
        XCTAssertTrue(capturedNeverReads(3, within: 4), "no duplicate after the return pull settles")
        app.buttons["event.viewLeads"].tap()
        XCTAssertTrue(app.staticTexts["Grace Hopper"].waitForExistence(timeout: 10))
        app.navigationBars.buttons.firstMatch.tap()  // back to the event screen: it pulls again
        XCTAssertTrue(waitForCaptured(2))
        XCTAssertTrue(capturedNeverReads(3, within: 4), "repeat pulls stay at two leads")
        XCTAssertTrue(waitForTile("Hot: 1"), "only the teammate's lead is hot")
    }

    /// The event screen pulls again every time it reappears, not just on first open. Here the
    /// teammate deleted their lead after the first pull, so coming back from Capture without
    /// saving drops it.
    func testComingBackToTheEventScreenPullsAgain() {
        launch(teammate: "vanishes")
        openEvent(eventName: "Shared Show")
        XCTAssertTrue(waitForCaptured(1), "first pull: the teammate's lead")
        app.buttons["event.capture"].tap()
        XCTAssertTrue(app.textFields["capture.firstName"].waitForExistence(timeout: .screenTransition))
        app.navigationBars.buttons.firstMatch.tap()  // leave Capture without saving
        XCTAssertTrue(app.buttons["event.capture"].waitForExistence(timeout: .screenTransition), "back on the event screen")
        XCTAssertTrue(waitForCaptured(0, timeout: 10), "the return pull removes the lead the teammate deleted")
        XCTAssertTrue(waitForTile("Hot: 0"))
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
        XCTAssertTrue(notes.waitForExistence(timeout: .screenTransition), "lead detail opened for the teammate's lead")
        notes.tap()
        notes.typeOnceFocused(" Follow up Tuesday.")
        app.buttons["lead.save"].tap()
        // Back on the list: the fields we did not touch are still the teammate's.
        XCTAssertTrue(app.staticTexts["Grace Hopper"].waitForExistence(timeout: 10))
        XCTAssertTrue(app.staticTexts["US Navy"].exists, "company untouched by a notes edit")
        // A second pull must not undo the edit: the PATCH landed, so the server's copy carries it.
        pullToRefresh()
        XCTAssertTrue(app.staticTexts["Grace Hopper"].waitForExistence(timeout: 10))
        app.staticTexts["Grace Hopper"].tap()
        let reopened = visibleNotesField()
        XCTAssertTrue(reopened.waitForExistence(timeout: .screenTransition))
        XCTAssertTrue((reopened.value as? String)?.contains("Follow up Tuesday.") == true,
                      "the edit survives a pull after its PATCH landed")
    }

    /// Save with nothing changed sends nothing: the teammate's lead keeps its attribution (a
    /// PATCH would make this rep its last editor, and would put this phone's copy over theirs).
    func testUnchangedSaveOfATeammatesLeadSendsNothing() {
        launch(teammate: "present")
        openLeadList(eventName: "Shared Show")
        let row = app.staticTexts["Grace Hopper"]
        XCTAssertTrue(row.waitForExistence(timeout: 10))
        row.tap()
        let save = app.buttons["lead.save"]
        XCTAssertTrue(save.waitForExistence(timeout: .screenTransition), "lead detail opened for the teammate's lead")
        XCTAssertTrue(app.textFields["lead.company"].waitForExistence(timeout: .screenTransition))
        save.tap()
        XCTAssertTrue(app.staticTexts["Grace Hopper"].waitForExistence(timeout: 10), "back on the list")
        pullToRefresh()  // read the server's copy back
        let edited = app.staticTexts.matching(NSPredicate(format: "label CONTAINS[c] %@", "edited by you")).firstMatch
        XCTAssertFalse(edited.waitForExistence(timeout: 4), "an unchanged Save must not PATCH the lead")
        XCTAssertTrue(app.staticTexts["Captured by Grace Hopper"].exists)
    }

    /// Several reps capture at once: a teammate's new lead appears on the open list without a
    /// pull. The list's own first read (call 2) has only Grace; Katherine joins from call 3.
    func testTeammatesNewCaptureAppearsWithoutAPull() {
        launch(teammate: "joinsAfter:2")
        openLeadList(eventName: "Live Show")
        XCTAssertTrue(app.staticTexts["Grace Hopper"].waitForExistence(timeout: 10))
        XCTAssertFalse(app.staticTexts["Katherine Johnson"].exists, "not on the server yet")
        XCTAssertTrue(app.staticTexts["Katherine Johnson"].waitForExistence(timeout: 30),
                      "the open list reads the team's leads again by itself")
        XCTAssertTrue(app.staticTexts["Grace Hopper"].exists, "the refresh adds the row in place")
    }

    /// The event home is where the booth spends its time: At a glance counts a teammate's new
    /// capture without a pull. Opening the event is read 1 (Grace); Katherine joins from read 2.
    func testEventScreenCountsATeammatesNewCaptureWithoutAPull() {
        launch(teammate: "joinsAfter:1")
        openEvent(eventName: "Live Event")
        XCTAssertTrue(waitForCaptured(1), "read 1: the teammate's first lead")
        XCTAssertTrue(waitForCaptured(2, timeout: 30), "the open event screen reads the team's leads again by itself")
    }

    /// Pull to refresh works on the event screen too: the teammate's new capture is counted at
    /// once, well before the next 12 s loop round.
    func testPullToRefreshOnTheEventScreenReadsTheTeamAtOnce() {
        launch(teammate: "joinsAfter:1")
        openEvent(eventName: "Pull Event")
        XCTAssertTrue(waitForCaptured(1), "read 1: the teammate's first lead")
        let scroll = app.scrollViews.firstMatch
        scroll.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.2))
            .press(forDuration: 0.1, thenDragTo: scroll.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.9)))
        XCTAssertTrue(waitForCaptured(2, timeout: 5), "the pull reads the team's leads")
    }

    private func visibleNotesField() -> XCUIElement {
        // Form virtualizes rows outside the viewport. Find the actual input after scrolling;
        // do not assume a below-the-fold Notes field already exists in the accessibility tree.
        for _ in 0..<8 {
            let field = app.textViews["lead.notes"].exists ? app.textViews["lead.notes"] : app.textFields["lead.notes"]
            if field.exists, field.isHittableNow { return field }
            app.swipeUp()
        }
        return app.textViews["lead.notes"].exists ? app.textViews["lead.notes"] : app.textFields["lead.notes"]
    }

    private func pullToRefresh() {
        let list = app.collectionViews.firstMatch.exists ? app.collectionViews.firstMatch : app.tables.firstMatch
        let start = list.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.3))
        start.press(forDuration: 0.1, thenDragTo: list.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.9)))
    }

    /// Pull to refresh on the list is its own pull: the teammate's lead is there when the event
    /// opens (pull 1) and when Leads opens (pull 2), and the refresh (pull 3) removes it.
    func testLeadDeletedOnServerDisappearsOnPullToRefresh() {
        launch(teammate: "vanishesAfter:2")
        openEvent(eventName: "Shared Show")
        XCTAssertTrue(waitForCaptured(1), "pull 1: the event screen counts the teammate's lead")
        let leads = app.buttons["event.viewLeads"]
        XCTAssertTrue(leads.waitForExistence(timeout: .screenTransition))
        leads.tap()
        let row = app.staticTexts["Grace Hopper"]
        XCTAssertTrue(row.waitForExistence(timeout: 10), "pull 2: the list shows the teammate's lead")
        pullToRefresh()
        let gone = NSPredicate(format: "exists == false")
        let expectation = XCTNSPredicateExpectation(predicate: gone, object: row)
        XCTAssertEqual(XCTWaiter().wait(for: [expectation], timeout: 15), .completed, "pull 3 removes it")
    }

    func testLeadDeletedOnServerDisappearsOnTheNextPull() {
        launch(teammate: "vanishes")
        // Opening the event is the first pull, so the teammate's lead is counted there.
        openEvent(eventName: "Shared Show")
        XCTAssertTrue(waitForCaptured(1), "present on the first pull")
        // The list's pull: the fake no longer returns the lead, and a complete pull removes it.
        let leads = app.buttons["event.viewLeads"]
        XCTAssertTrue(leads.waitForExistence(timeout: .screenTransition))
        leads.tap()
        XCTAssertTrue(app.buttons["leads.empty.scan"].waitForExistence(timeout: 15), "removed after a complete pull")
        XCTAssertFalse(app.staticTexts["Grace Hopper"].exists)
        app.navigationBars.buttons.firstMatch.tap()  // back to event detail
        XCTAssertTrue(waitForCaptured(0), "At a glance drops the deleted lead")
    }
}
