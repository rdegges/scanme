import XCTest

/// A lead the app will retry on its own must not look lost. When the server cannot be reached
/// while Wi-Fi is up (no offline banner), the lead reads as queued everywhere: its chip, its
/// row, the list header, and the Events toolbar. A lead the server rejected still reads as failed.
@MainActor
final class SyncStatusUITests: XCTestCase {
    private var app: XCUIApplication!

    override func setUp() {
        continueAfterFailure = false
    }

    /// Launch with every ingest failing the given way, capture one lead, and open the lead list.
    private func captureLead(ingestFails fault: String) {
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        app.launchEnvironment["UITEST_INGEST_FAILS"] = fault
        app.launch()

        let create = app.buttons["events.empty.create"]
        XCTAssertTrue(create.waitForExistence(timeout: 10), "Events home")
        create.tap()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: .screenTransition))
        name.tap()
        name.typeOnceFocused("Retry Show")
        app.buttons["createEvent.submit"].tap()
        app.openCreatedEvent("Retry Show")

        let capture = app.buttons["event.capture"]
        XCTAssertTrue(capture.waitForExistence(timeout: .screenTransition))
        capture.tap()
        let first = app.textFields["capture.firstName"]
        XCTAssertTrue(first.waitForExistence(timeout: .screenTransition))
        first.tap()
        first.typeOnceFocused("Ada")
        let save = app.buttons["capture.save"]
        XCTAssertTrue(save.waitForExistence(timeout: .screenTransition))
        save.tap()

        let leads = app.buttons["event.viewLeads"]
        XCTAssertTrue(leads.waitForExistence(timeout: .screenTransition), "back on event detail")
        leads.tap()
        XCTAssertTrue(app.staticTexts["Ada"].waitForExistence(timeout: .screenTransition), "the lead is listed")
    }

    private func anything(labelContains text: String) -> XCUIElement {
        app.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS %@", text)).firstMatch
    }

    /// The row shows either a Failed chip or the calm note once the send has failed. Waiting for
    /// that keeps a check from passing on a lead that simply has not been sent yet.
    private func waitForTheSendToFail() {
        let failedState = app.descendants(matching: .any).matching(NSPredicate(
            format: "identifier == %@ OR label == %@", "lead.queuedNote", "Sync status: Failed"
        )).firstMatch
        XCTAssertTrue(failedState.waitForExistence(timeout: 10), "the send attempt finished")
    }

    private func anything(labelContainsIgnoringCase text: String) -> XCUIElement {
        app.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS[c] %@", text)).firstMatch
    }

    /// Open the lead and return once its detail screen is up.
    private func openLeadDetail() {
        app.staticTexts["Ada"].tap()
        XCTAssertTrue(app.textFields["lead.firstName"].waitForExistence(timeout: .screenTransition), "lead detail")
    }

    private var leadRow: XCUIElement { app.cells.containing(.staticText, identifier: "Ada").firstMatch }

    /// Swipe the row open and wait for its Retry action (a swipe action may expose only its title).
    private func swipeOpenRetry() -> Bool {
        leadRow.swipeLeft()
        return app.buttons.matching(NSPredicate(format: "identifier == %@ OR label == %@", "lead.retry", "Retry"))
            .firstMatch.waitForExistence(timeout: .screenTransition)
    }

    private func backToEvents() {
        app.navigationBars.buttons.firstMatch.tap()  // leads -> event detail
        app.navigationBars.buttons.firstMatch.tap()  // event detail -> Events
        XCTAssertTrue(app.navigationBars["Events"].waitForExistence(timeout: .screenTransition))
    }

    func testUnreachableServerShowsTheLeadAsQueued() {
        captureLead(ingestFails: "unreachable")
        waitForTheSendToFail()
        let note = app.staticTexts["lead.queuedNote"]
        XCTAssertFalse(app.staticTexts["Sync status: Failed"].exists, "the chip does not say Failed")
        XCTAssertTrue(app.staticTexts["Sync status: Queued"].exists, "the chip says Queued")
        XCTAssertTrue(note.exists, "a retryable failure gets the calm note")
        XCTAssertEqual(note.label, "Saved on this phone. Syncs automatically.")
        XCTAssertFalse(anything(labelContains: "Could not connect").exists, "no raw transport error is shown")
        XCTAssertTrue(anything(labelContains: "1 queued").exists, "the header counts it as queued")
        XCTAssertFalse(anything(labelContains: "failed").exists, "nothing reads as failed")
        XCTAssertFalse(anything(labelContainsIgnoringCase: "failed").exists, "nothing reads as Failed in any case")

        backToEvents()
        XCTAssertTrue(anything(labelContains: "1 lead to sync").waitForExistence(timeout: .screenTransition),
                      "the toolbar counts it as queued")
        XCTAssertFalse(app.descendants(matching: .any)["events.failed"].exists, "the toolbar is not red")
    }

    func testRejectedLeadStillShowsFailed() {
        captureLead(ingestFails: "rejected")
        XCTAssertTrue(app.staticTexts["Sync status: Failed"].waitForExistence(timeout: 10), "a 4xx is Failed")
        // The reason is shown in plain words, not as the raw "422: lead rejected".
        XCTAssertTrue(app.staticTexts.matching(NSPredicate(format: "label BEGINSWITH %@",
                                                           "This lead wasn't saved to the server.")).firstMatch.exists,
                      "the reason is shown in plain words")
        XCTAssertFalse(anything(labelContains: "422").exists, "no raw status code is shown")
        XCTAssertFalse(app.staticTexts["lead.queuedNote"].exists, "no calm note for a rejection")
        XCTAssertTrue(anything(labelContains: "1 failed").exists, "the header counts it as failed")

        XCTAssertTrue(swipeOpenRetry(), "Retry stays available")
        leadRow.swipeRight()  // close the swipe actions before navigating back
        backToEvents()
        XCTAssertTrue(app.descendants(matching: .any)["events.failed"].waitForExistence(timeout: .screenTransition),
                      "the toolbar shows the failure")
    }

    /// UITEST_INGEST_FAILS=1 is a 503, the most common outage; it must read the same as a dead host,
    /// and the lead detail's chip must agree with the row.
    func testServerUnavailableReadsQueuedInTheRowAndTheDetail() {
        captureLead(ingestFails: "1")
        waitForTheSendToFail()
        XCTAssertTrue(app.staticTexts["Sync status: Queued"].exists, "row chip")
        XCTAssertTrue(app.staticTexts["lead.queuedNote"].exists, "calm note")
        XCTAssertFalse(anything(labelContains: "503").exists, "no raw status code is shown")
        XCTAssertFalse(anything(labelContainsIgnoringCase: "failed").exists, "nothing reads as failed")

        openLeadDetail()
        XCTAssertTrue(app.staticTexts["Sync status: Queued"].firstMatch.waitForExistence(timeout: .screenTransition), "detail chip")
        XCTAssertFalse(app.staticTexts["Sync status: Failed"].exists, "the detail does not say Failed")
    }

    func testRejectedLeadDetailStillSaysFailed() {
        captureLead(ingestFails: "rejected")
        XCTAssertTrue(app.staticTexts["Sync status: Failed"].waitForExistence(timeout: 10), "row chip")
        openLeadDetail()
        XCTAssertTrue(app.staticTexts["Sync status: Failed"].firstMatch.waitForExistence(timeout: .screenTransition), "detail chip")
        XCTAssertFalse(app.staticTexts["Sync status: Queued"].exists)
    }

    func testRetryableFailureKeepsManualRetry() {
        captureLead(ingestFails: "unreachable")
        waitForTheSendToFail()
        XCTAssertTrue(swipeOpenRetry(), "the stored status is still failed, so the rep can force a retry")
    }
}
