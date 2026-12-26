import XCTest

/// The review sheet opened before photo extraction lands. These
/// drive the real form wiring (the onChange that takes extracted values into the draft), which
/// the LeadTextDraft unit tests cannot reach: what the close button offers, rep edits made before
/// the extraction lands, and a Save sent while extraction is still running.
@MainActor
final class MidExtractionReviewUITests: XCTestCase {
    private var app: XCUIApplication!

    override func setUp() {
        continueAfterFailure = false
    }

    /// Extraction lands on a sheet the rep never touched. Nothing the rep did is at stake, so the
    /// sheet still offers Done and closes without a discard prompt.
    func testUntouchedSheetHasNothingToDiscardAfterExtractionLands() {
        let firstName = openReviewSheetMidExtraction(delaySeconds: 10, eventName: "Untouched Landing")
        XCTAssertNotEqual(firstName.value as? String, "Ada", "The sheet must open before extraction lands.")
        XCTAssertEqual(app.buttons["lead.close"].label, "Done", "An untouched sheet offers Done.")
        attachScreenshot("mid-extraction-before-landing")

        waitForExtractionToLand(on: firstName)
        attachScreenshot("mid-extraction-after-landing-untouched")
        XCTAssertTrue(app.buttons["lead.action.email"].waitForExistence(timeout: .screenTransition),
                      "The card should offer the extracted email.")
        XCTAssertEqual(app.textFields["lead.company"].value as? String, "Analytical Engines",
                       "The open form should fill the extracted company.")
        XCTAssertEqual(app.buttons["lead.close"].label, "Done",
                       "Extracted values are not the rep's edits, so there is nothing to discard.")

        app.buttons["lead.close"].tap()
        XCTAssertTrue(app.buttons["capture.done"].waitForExistence(timeout: .screenTransition), "Done should close the review sheet.")
        XCTAssertFalse(app.buttons["lead.discard"].exists, "Closing an untouched sheet must not ask to discard.")
    }

    /// The rep types a company before extraction lands. The landing fills every other field and
    /// leaves the rep's company alone; the saved lead keeps both, on the phone and on the server.
    func testRepEditBeforeExtractionLandsSurvivesTheLandingAndSave() {
        let releaseFile = extractionReleaseFile()
        let firstName = openReviewSheetMidExtraction(releaseFile: releaseFile, eventName: "Rep Types First")
        let company = app.textFields["lead.company"]
        company.tap()
        company.typeOnceFocused("Northwind")
        app.buttons["lead.keyboardDone"].tapWhenHittable()
        XCTAssertNotEqual(firstName.value as? String, "Ada",
                          "The rep's typing must finish before extraction lands, or this test proves nothing.")
        XCTAssertEqual(app.buttons["lead.close"].label, "Cancel", "A typed field is an unsaved change.")

        release(releaseFile)
        waitForExtractionToLand(on: firstName)
        attachScreenshot("mid-extraction-after-landing-rep-edited")
        XCTAssertEqual(company.value as? String, "Northwind", "Rep edits win over the late extraction.")
        XCTAssertEqual(app.textFields["lead.lastName"].value as? String, "Lovelace")

        app.buttons["lead.save"].tap()
        XCTAssertTrue(app.buttons["capture.done"].waitForExistence(timeout: .screenTransition), "Save should close the review sheet.")
        app.buttons["capture.done"].tapWhenHittable()
        openLeads()
        expectSavedLead(company: "Northwind", "after Save")
        // A synced row shows no chip; Synced is the moment the last chip goes away.
        let chip = app.staticTexts.matching(NSPredicate(format: "label BEGINSWITH %@", "Sync status: ")).firstMatch
        let gone = XCTNSPredicateExpectation(predicate: NSPredicate(format: "exists == false"), object: chip)
        XCTAssertEqual(XCTWaiter().wait(for: [gone], timeout: 10), .completed, "The edit should sync.")
        pullToRefresh()
        expectSavedLead(company: "Northwind", "in the server's copy")
    }

    /// Guards the FakeAPI and sync path, not the LeadDetailView draft fix: a PATCH sent before
    /// extraction lands must not cancel that extraction. The rep saves a company while extraction
    /// is still running; the extraction lands afterwards and fills the rest, and a pull brings it
    /// to the phone with the rep's company kept.
    func testSavingBeforeExtractionLandsStillGetsTheExtractedContact() {
        let releaseFile = extractionReleaseFile()
        let firstName = openReviewSheetMidExtraction(releaseFile: releaseFile, eventName: "Save Before Landing")
        let company = app.textFields["lead.company"]
        company.tap()
        company.typeOnceFocused("Northwind")
        app.buttons["lead.keyboardDone"].tapWhenHittable()
        XCTAssertNotEqual(firstName.value as? String, "Ada", "Save must happen before extraction lands.")
        app.buttons["lead.save"].tap()
        XCTAssertTrue(app.buttons["capture.done"].waitForExistence(timeout: .screenTransition), "Save should close the review sheet.")
        release(releaseFile)
        app.buttons["capture.done"].tapWhenHittable()
        openLeads()

        // Extraction lands once released; poll with pulls until the server's copy shows it.
        let name = app.staticTexts["Ada Lovelace"]
        let deadline = Date().addingTimeInterval(40)
        while !name.waitForExistence(timeout: 5), Date() < deadline { pullToRefresh() }
        expectSavedLead(company: "Northwind", "after extraction landed behind the rep's Save")
    }

    // MARK: - Helpers

    /// Creates an event, scans a badge, and opens its capture-strip chip at once, so the review
    /// sheet is up while the fake server is still extracting. Extraction lands `delaySeconds`
    /// after ingest, or, with a `releaseFile`, once `release(_:)` creates that file. Returns the
    /// first-name field.
    private func openReviewSheetMidExtraction(delaySeconds: Int = 0, releaseFile: String? = nil,
                                              eventName: String) -> XCUIElement {
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        app.launchEnvironment["UITEST_EXTRACTION_DELAY"] = String(delaySeconds)
        if let releaseFile { app.launchEnvironment["UITEST_EXTRACTION_RELEASE_FILE"] = releaseFile }
        app.launch()

        let createButton = app.buttons["events.empty.create"]
        XCTAssertTrue(createButton.waitForExistence(timeout: 10), "Events home did not appear.")
        createButton.tapWhenHittable()
        let nameField = app.textFields["createEvent.name"]
        XCTAssertTrue(nameField.waitForExistence(timeout: .screenTransition), "Create-event sheet did not appear.")
        nameField.tap()
        nameField.typeOnceFocused(eventName)
        app.buttons["createEvent.submit"].tap()
        app.openCreatedEvent(eventName)
        XCTAssertTrue(app.navigationBars[eventName].waitForExistence(timeout: .screenTransition), "Event detail did not appear.")

        app.buttons["event.scan"].tap()
        let shutter = app.buttons["capture.shutter"]
        XCTAssertTrue(shutter.waitForExistence(timeout: .screenTransition), "Shutter missing.")
        shutter.tapWhenHittable()
        let chip = app.buttons["capture.recent.review"].firstMatch
        XCTAssertTrue(chip.waitForExistence(timeout: .screenTransition), "Capture strip chip missing.")
        chip.tap()
        let firstName = app.textFields["lead.firstName"]
        XCTAssertTrue(firstName.waitForExistence(timeout: .screenTransition), "Review sheet did not open.")
        return firstName
    }

    /// A path for `UITEST_EXTRACTION_RELEASE_FILE`. The tests where the rep types or saves first
    /// hold extraction until the rep is done. With a fixed 15 s delay, a slow hosted runner took
    /// 18.6 s from the shutter to Save, and extraction landed first (run 51892820606). The app
    /// polls a new lead's extraction for about 18 s after ingest, so a longer delay misses that poll.
    private func extractionReleaseFile() -> String {
        let path = NSTemporaryDirectory() + "extraction-release-\(UUID().uuidString)"
        addTeardownBlock { try? FileManager.default.removeItem(atPath: path) }
        return path
    }

    private func release(_ releaseFile: String, file: StaticString = #filePath, line: UInt = #line) {
        XCTAssertTrue(FileManager.default.createFile(atPath: releaseFile, contents: Data()),
                      "Could not release the extraction.", file: file, line: line)
    }

    /// The untouched first name takes the extracted value once extraction reaches the record.
    /// (Not the card's email action: after typing, the form can scroll the card out of the tree.)
    private func waitForExtractionToLand(on firstName: XCUIElement) {
        let filled = expectation(for: NSPredicate(format: "value == 'Ada'"), evaluatedWith: firstName)
        XCTAssertEqual(XCTWaiter().wait(for: [filled], timeout: 30), .completed,
                       "The extraction should land in the open form's untouched fields.")
    }

    private func openLeads() {
        let leadsLink = app.buttons["event.viewLeads"]
        XCTAssertTrue(leadsLink.waitForExistence(timeout: .screenTransition), "View leads action missing.")
        leadsLink.tapWhenHittable()
    }

    private func expectSavedLead(company: String, _ when: String) {
        XCTAssertTrue(app.staticTexts["Ada Lovelace"].waitForExistence(timeout: 10), "Extracted name lost \(when).")
        XCTAssertTrue(app.staticTexts[company].exists, "The rep's company lost \(when).")
        XCTAssertFalse(app.staticTexts["Analytical Engines"].exists,
                       "The extracted company overwrote the rep's \(when).")
    }

    private func pullToRefresh() {
        let list = app.collectionViews.firstMatch.exists ? app.collectionViews.firstMatch : app.tables.firstMatch
        let start = list.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.3))
        start.press(forDuration: 0.1, thenDragTo: list.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.9)))
    }

    private func attachScreenshot(_ name: String) {
        attachScreenshot(of: app, named: name)
    }
}
