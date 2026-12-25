import XCTest

/// End-to-end UI coverage for the M0 capture flow. Auth is bypassed in UI-test mode
/// (`UITEST=1` → `AppEnvironment` installs a seeded session + in-memory `FakeAPI`), so this
/// drives the post-auth booth flow deterministically with no backend and no OTP. Sign-in /
/// token handling stays covered by ScanmeKit unit checks + the backend pytest suite.
///
/// `@MainActor` because XCUIApplication/XCUIElement are main-actor-isolated under Swift 6.
@MainActor
final class CaptureFlowUITests: XCTestCase {
    private var app: XCUIApplication!

    // `setUp`/`setUpWithError` overrides are nonisolated (matching XCTestCase), so they can't
    // touch the main-actor `app`. Launch from a main-actor helper invoked by each test instead.
    override func setUp() {
        continueAfterFailure = false
    }

    private func launchApp(offline: Bool = false, extraction: String? = nil, extractionDelay: Int? = nil,
                           extractionReleaseFile: String? = nil) {
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        if offline {
            app.launchEnvironment["UITEST_OFFLINE"] = "1"
        }
        if let extraction {
            app.launchEnvironment["UITEST_EXTRACTION"] = extraction
        }
        if let extractionDelay {
            app.launchEnvironment["UITEST_EXTRACTION_DELAY"] = String(extractionDelay)
        }
        if let extractionReleaseFile {
            app.launchEnvironment["UITEST_EXTRACTION_RELEASE_FILE"] = extractionReleaseFile
        }
        app.launch()
    }

    /// With auth bypassed, the app must land straight on the Events home (not sign-in / org setup).
    func testLaunchesToEventsHomeWithAuthBypassed() {
        launchApp()
        XCTAssertTrue(
            app.navigationBars["Events"].waitForExistence(timeout: 10),
            "Expected to land on the Events home with auth bypassed."
        )
        XCTAssertTrue(
            app.buttons["events.empty.create"].waitForExistence(timeout: .screenTransition),
            "Expected the empty-state Create Event button on a fresh in-memory session."
        )
    }

    /// The core booth loop: create an event, open it, capture a lead (name + company + hot flag),
    /// and confirm it lands in the lead list and reaches Synced state.
    func testCaptureLeadEndToEnd() {
        launchApp()
        let eventName = "QA Test Event"

        // 1. Create an event from the empty state.
        let createButton = app.buttons["events.empty.create"]
        XCTAssertTrue(createButton.waitForExistence(timeout: 10), "Events home did not appear.")
        createButton.tap()

        let nameField = app.textFields["createEvent.name"]
        XCTAssertTrue(nameField.waitForExistence(timeout: .screenTransition), "Create-event sheet did not appear.")
        nameField.tap()
        nameField.typeOnceFocused(eventName)
        XCTAssertTrue(nameField.waitForValue(eventName), "The event name holds \(String(describing: nameField.value)).")
        app.buttons["createEvent.submit"].tap()

        // 2. The new event appears in the list; open it.
        app.openCreatedEvent(eventName)
        expectScreen(app.navigationBars[eventName], "event detail (after tapping the event row)")

        // 3. Open the capture form.
        let captureLink = app.buttons["event.capture"]
        XCTAssertTrue(captureLink.waitForExistence(timeout: .screenTransition), "Capture lead action missing on event detail.")
        captureLink.tap()
        expectScreen(app.navigationBars["New lead"], "capture form (after tapping Capture lead)")

        // 4. Fill the lead, flag it hot, and save. We type the three default-keyboard fields only;
        // the email field is intentionally skipped here — switching to the email keyboard mid-form
        // recycles the Form's cells and makes typing flaky in XCUITest, and email is not asserted
        // below. Email/normalization stay covered by the ScanmeKit unit checks + backend pytest.
        type(into: "capture.firstName", "Ada")
        XCTAssertTrue(app.textFields["capture.firstName"].waitForValue("Ada"),
                      "capture.firstName did not keep the typed text.")
        // Tap each field instead of using the keyboard's Next key. On hosted runners the Next key
        // often did not become hittable, or did not move focus. ManualEntryEdgeUITests
        // and ManualEntryLayoutUITests still cover the Next-key focus chain.
        // A field's accessibility frame can extend behind the sticky Save bar, so do not tap an
        // occluded row using its stale coordinates. Hide the keyboard first (with it up, the next
        // row can be missing from the tree), then scroll until the field is clear of Save.
        let saveBar = app.buttons["capture.save"]
        for (key, value) in [("lastName", "Lovelace"), ("company", "Analytical Engines")] {
            app.buttons["capture.keyboardDone"].tapWhenHittable()
            XCTAssertTrue(app.keyboards.firstMatch.waitForNonExistence(timeout: .screenTransition), "Keyboard did not hide before \(key).")
            let field = app.textFields["capture." + key]
            XCTAssertTrue(field.waitForExistence(timeout: .screenTransition), "Text field capture.\(key) not found.")
            var scrolls = 0
            while field.frame.maxY >= saveBar.frame.minY - 8, scrolls < 4 {
                app.coordinate(withNormalizedOffset: CGVector(dx: 0.8, dy: 0.43))
                    .press(forDuration: 0.05, thenDragTo: app.coordinate(withNormalizedOffset: CGVector(dx: 0.8, dy: 0.28)))
                scrolls += 1
            }
            XCTAssertLessThan(field.frame.maxY, saveBar.frame.minY, "capture.\(key) is still under the Save bar.")
            field.tapWhenHittable()
            field.typeOnceFocused(value)
            // Focus alone does not prove the whole value landed in this field.
            XCTAssertTrue(field.waitForValue(value),
                          "capture.\(key) did not keep the typed text; it holds \(String(describing: field.value)).")
        }

        // Hide the keyboard before scrolling: a whole-screen swipe can otherwise land on
        // the keyboard instead of the form. Then flag the lead in the follow-up section.
        app.buttons["capture.keyboardDone"].tapWhenHittable()
        let hotToggle = app.buttons["capture.hot"]
        var scrolls = 0
        while !hotToggle.isHittableNow, scrolls < 8 {
            app.swipeUp()
            scrolls += 1
        }
        XCTAssertTrue(hotToggle.waitForExistence(timeout: .screenTransition), "Hot-lead toggle missing.")
        hotToggle.tap()

        let saveButton = app.buttons["capture.save"]
        XCTAssertTrue(saveButton.waitForExistence(timeout: .screenTransition), "Save button missing.")
        let saveEnabled = saveButton.isEnabled
        XCTAssertTrue(saveEnabled, "Save should be enabled once the lead has content.")
        saveButton.tap()

        // 5. Back on event detail, open the lead list and verify the captured lead synced.
        let leadsLink = app.buttons["event.viewLeads"]
        XCTAssertTrue(leadsLink.waitForExistence(timeout: .screenTransition), "View leads action missing after save.")
        leadsLink.tap()

        XCTAssertTrue(
            app.staticTexts["Ada Lovelace"].waitForExistence(timeout: .screenTransition),
            "Captured lead did not appear in the lead list."
        )
        XCTAssertTrue(
            app.staticTexts["Analytical Engines"].waitForExistence(timeout: .screenTransition),
            "Captured lead's company did not appear in the lead list."
        )
        XCTAssertTrue(
            app.images["Hot lead"].waitForExistence(timeout: .screenTransition),
            "Hot-lead flame should show on the captured lead."
        )
        // The status chip overrides its label via `.accessibilityLabel("Sync status: …")`. A synced
        // row shows no chip, so Synced is the moment the last chip goes away.
        let synced = expectNoSyncChip(timeout: 10)
        if !synced {
            print("=== UI HIERARCHY (lead not Synced) ===\n\(app.debugDescription)")
        }
        XCTAssertTrue(synced, "Lead should reach Synced state against the in-memory backend.")
    }

    /// The photo wedge: scan a badge (the Simulator uses the bundled sample badge), and confirm
    /// the lead is created, uploaded, and the (simulated) extraction merges its fields + reaches
    /// Synced. Exercises capture → encode → upload → ingest → poll → merge with no camera.
    func testScanBadgePhotoExtractsLead() {
        launchApp()
        let eventName = "Photo Booth"

        let createButton = app.buttons["events.empty.create"]
        XCTAssertTrue(createButton.waitForExistence(timeout: 10), "Events home did not appear.")
        createButton.tap()
        let nameField = app.textFields["createEvent.name"]
        XCTAssertTrue(nameField.waitForExistence(timeout: .screenTransition), "Create-event sheet did not appear.")
        nameField.tap()
        nameField.typeOnceFocused(eventName)
        app.buttons["createEvent.submit"].tap()
        app.openCreatedEvent(eventName)
        expectScreen(app.navigationBars[eventName], "event detail")

        let scan = app.buttons["event.scan"]
        XCTAssertTrue(scan.waitForExistence(timeout: .screenTransition), "Scan a badge action missing.")
        scan.tap()

        // The sample capture source is ready as soon as the screen appears; wait for the
        // shutter to be hittable (it's disabled until the source reports ready), then capture.
        let shutter = app.buttons["capture.shutter"]
        XCTAssertTrue(shutter.waitForExistence(timeout: .screenTransition), "Shutter missing.")
        shutter.tapWhenHittable()

        // Continuous capture stays in the scanner (a live "recent captures" chip appears); the rep
        // taps Done to leave the loop. The photo lead extracts + merges in the background.
        let done = app.buttons["capture.done"]
        XCTAssertTrue(done.waitForExistence(timeout: .screenTransition), "Done button missing in the capture loop.")
        done.tap()
        let leadsLink = app.buttons["event.viewLeads"]
        XCTAssertTrue(leadsLink.waitForExistence(timeout: .screenTransition), "View leads action missing after capture.")
        leadsLink.tap()

        // FakeAPI simulates Claude extraction filling the empty photo lead's fields.
        XCTAssertTrue(
            app.staticTexts["Ada Lovelace"].waitForExistence(timeout: 12),
            "Extracted lead name should appear after the simulated extraction merges."
        )
        XCTAssertTrue(expectNoSyncChip(timeout: 12), "Photo lead should reach Synced.")
    }

    /// A badge that extracts to the server's `needs_review` state (a required answer is missing or
    /// confidence is low) still has a name. The capture strip must show it while the rep is still
    /// scanning, not "New lead", and must still ask for review.
    func testNeedsReviewPhotoShowsExtractedNameInCaptureStrip() {
        launchApp(extraction: "needs_review")
        let eventName = "Review Booth"

        let createButton = app.buttons["events.empty.create"]
        XCTAssertTrue(createButton.waitForExistence(timeout: 10), "Events home did not appear.")
        createButton.tap()
        let nameField = app.textFields["createEvent.name"]
        XCTAssertTrue(nameField.waitForExistence(timeout: .screenTransition), "Create-event sheet did not appear.")
        nameField.tap()
        nameField.typeOnceFocused(eventName)
        app.buttons["createEvent.submit"].tap()
        app.openCreatedEvent(eventName)
        expectScreen(app.navigationBars[eventName], "event detail")

        let scan = app.buttons["event.scan"]
        XCTAssertTrue(scan.waitForExistence(timeout: .screenTransition), "Scan a badge action missing.")
        scan.tap()
        let shutter = app.buttons["capture.shutter"]
        XCTAssertTrue(shutter.waitForExistence(timeout: .screenTransition), "Shutter missing.")
        shutter.tapWhenHittable()

        let chip = app.buttons["capture.recent.review"].firstMatch
        XCTAssertTrue(chip.waitForExistence(timeout: .screenTransition), "Capture strip chip missing.")
        let named = expectation(for: NSPredicate(format: "label CONTAINS 'Ada Lovelace'"), evaluatedWith: chip)
        if XCTWaiter().wait(for: [named], timeout: 12) != .completed {
            XCTFail("Capture strip should show the extracted name; it shows \"\(chip.label)\".")
        }
        XCTAssertTrue(chip.label.contains("Tap to review"), "A needs_review lead should still ask for review: \"\(chip.label)\".")
    }

    /// After the scan loop, a needs_review photo lead must be counted as "To review" on the event
    /// and listed by its extracted name with the review marker, not as an unnamed lead.
    func testNeedsReviewPhotoIsListedByNameAndCountedForReview() {
        launchApp(extraction: "needs_review")
        let eventName = "Review List Booth"

        let createButton = app.buttons["events.empty.create"]
        XCTAssertTrue(createButton.waitForExistence(timeout: 10), "Events home did not appear.")
        createButton.tapWhenHittable()
        let nameField = app.textFields["createEvent.name"]
        XCTAssertTrue(nameField.waitForExistence(timeout: .screenTransition), "Create-event sheet did not appear.")
        nameField.tap()
        nameField.typeOnceFocused(eventName)
        app.buttons["createEvent.submit"].tap()
        app.openCreatedEvent(eventName)
        expectScreen(app.navigationBars[eventName], "event detail")

        app.buttons["event.scan"].tap()
        let shutter = app.buttons["capture.shutter"]
        XCTAssertTrue(shutter.waitForExistence(timeout: .screenTransition), "Shutter missing.")
        shutter.tapWhenHittable()
        let chip = app.buttons["capture.recent.review"].firstMatch
        XCTAssertTrue(chip.waitForExistence(timeout: .screenTransition), "Capture strip chip missing.")
        let named = expectation(for: NSPredicate(format: "label CONTAINS 'Ada Lovelace'"), evaluatedWith: chip)
        XCTAssertEqual(XCTWaiter().wait(for: [named], timeout: 12), .completed, "Strip shows \"\(chip.label)\".")
        attachScreenshot("needs-review-capture-strip")
        app.buttons["capture.done"].tap()

        let toReview = app.descendants(matching: .any)["To review: 1"]
        XCTAssertTrue(toReview.waitForExistence(timeout: 12), "The event should count one lead to review.")
        app.buttons["event.viewLeads"].tap()
        XCTAssertTrue(app.staticTexts["Ada Lovelace"].waitForExistence(timeout: 12), "The list should show the extracted name.")
        XCTAssertTrue(app.staticTexts["Needs review"].waitForExistence(timeout: .screenTransition), "The row should carry the review marker.")
        XCTAssertFalse(app.staticTexts["Lead"].exists, "No unnamed placeholder row should remain.")
        attachScreenshot("needs-review-lead-list")
    }

    /// The rep opens a badge from the capture strip while it is still extracting, extraction lands
    /// while the review sheet is open, and the rep answers the required question and saves. The
    /// extracted contact must survive on the phone and on the server: Save may write only what the
    /// rep changed, and the open form takes in the extracted values.
    func testSavingALeadOpenedMidExtractionKeepsTheExtractedContact() {
        let releaseFile = NSTemporaryDirectory() + "extraction-release-\(UUID().uuidString)"
        addTeardownBlock { try? FileManager.default.removeItem(atPath: releaseFile) }
        launchApp(extractionReleaseFile: releaseFile)
        let eventName = "Mid Extraction"

        let createButton = app.buttons["events.empty.create"]
        XCTAssertTrue(createButton.waitForExistence(timeout: 10), "Events home did not appear.")
        createButton.tapWhenHittable()
        let nameField = app.textFields["createEvent.name"]
        XCTAssertTrue(nameField.waitForExistence(timeout: .screenTransition), "Create-event sheet did not appear.")
        nameField.tap()
        nameField.typeOnceFocused(eventName)
        app.buttons["createEvent.submit"].tap()
        app.openCreatedEvent(eventName)
        expectScreen(app.navigationBars[eventName], "event detail")

        // A required question, so Save needs an answer the rep types in the review sheet.
        app.buttons["event.edit"].tapWhenHittable()
        for _ in 0..<8 {
            if app.buttons["editEvent.fields"].isHittableNow { break }
            app.swipeUp()
        }
        app.buttons["editEvent.fields"].tapWhenHittable()
        let label = app.textFields["fields.label"]
        XCTAssertTrue(label.waitForExistence(timeout: .screenTransition), "Custom fields screen did not appear.")
        label.tap()
        label.typeOnceFocused("Product interest\n")
        XCTAssertTrue(app.keyboards.firstMatch.waitForNonExistence(timeout: .screenTransition))
        let required = app.switches["fields.required"]
        XCTAssertTrue(required.waitUntilHittable())
        required.coordinate(withNormalizedOffset: CGVector(dx: 0.9, dy: 0.5)).tap()
        XCTAssertTrue(required.waitForValue("1"), "the question is required before it is created")
        app.buttons["fields.add"].tap()
        XCTAssertTrue(app.staticTexts["Product interest"].waitForExistence(timeout: .screenTransition))
        app.navigationBars["Custom fields"].buttons["Edit Event"].tapWhenHittable()
        XCTAssertTrue(app.navigationBars["Edit Event"].waitForExistence(timeout: .screenTransition))
        app.navigationBars["Edit Event"].buttons["Cancel"].tapWhenHittable()
        expectScreen(app.navigationBars[eventName], "event detail after adding the question")

        // Scan, then open the chip at once, while the badge is still extracting.
        app.buttons["event.scan"].tapWhenHittable()
        let shutter = app.buttons["capture.shutter"]
        XCTAssertTrue(shutter.waitForExistence(timeout: .screenTransition), "Shutter missing.")
        shutter.tapWhenHittable()
        let chip = app.buttons["capture.recent.review"].firstMatch
        XCTAssertTrue(chip.waitForExistence(timeout: .screenTransition), "Capture strip chip missing.")
        chip.tapWhenHittable()
        let firstName = app.textFields["lead.firstName"]
        XCTAssertTrue(firstName.waitForExistence(timeout: .screenTransition), "Review sheet did not open.")
        XCTAssertNotEqual(firstName.value as? String, "Ada", "The sheet must open before extraction lands.")

        // Extraction lands on the record while the sheet is open: the card offers the extracted email.
        XCTAssertTrue(FileManager.default.createFile(atPath: releaseFile, contents: Data()), "Could not release the extraction.")
        XCTAssertTrue(app.buttons["lead.action.email"].waitForExistence(timeout: 20),
                      "The extraction should land while the review sheet is open.")
        let filled = expectation(for: NSPredicate(format: "value == 'Ada'"), evaluatedWith: firstName)
        let formTookExtraction = XCTWaiter().wait(for: [filled], timeout: .dataSettled)
        attachScreenshot("mid-extraction-review-after-landing")

        // Answer the required question, then save.
        let answer = app.textFields["custom.product_interest"]
        var scrolls = 0
        while !answer.isHittableNow, scrolls < 6 { app.swipeUp(); scrolls += 1 }
        XCTAssertTrue(answer.waitForExistence(timeout: .screenTransition), "Required question missing in the review sheet.")
        answer.tapWhenHittable()
        answer.typeOnceFocused("Platform")
        app.buttons["lead.keyboardDone"].tapWhenHittable()
        app.buttons["lead.save"].tapWhenHittable()
        XCTAssertTrue(app.buttons["capture.done"].waitForExistence(timeout: .screenTransition), "Save should close the review sheet.")
        app.buttons["capture.done"].tapWhenHittable()

        // The phone keeps the extracted contact.
        let leadsLink = app.buttons["event.viewLeads"]
        XCTAssertTrue(leadsLink.waitForExistence(timeout: .screenTransition), "View leads action missing.")
        leadsLink.tapWhenHittable()
        XCTAssertTrue(app.staticTexts["Ada Lovelace"].waitForExistence(timeout: 10),
                      "The saved lead lost its extracted name.")
        XCTAssertTrue(expectNoSyncChip(timeout: 10), "The edit should sync.")

        // The server keeps it too: a pull after the PATCH landed shows the server's copy.
        pullToRefresh()
        XCTAssertTrue(app.staticTexts["Ada Lovelace"].waitForExistence(timeout: 10),
                      "The server's copy lost the extracted name.")
        XCTAssertTrue(app.staticTexts["Analytical Engines"].exists, "The server's copy lost the extracted company.")
        XCTAssertTrue(app.staticTexts["ada@analyticalengines.example"].exists,
                      "The server's copy lost the extracted email.")
        XCTAssertEqual(formTookExtraction, .completed,
                       "The open review form should fill untouched fields when extraction lands.")
    }

    private func pullToRefresh() {
        let list = app.collectionViews.firstMatch.exists ? app.collectionViews.firstMatch : app.tables.firstMatch
        let start = list.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.3))
        start.press(forDuration: 0.1, thenDragTo: list.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.9)))
    }

    /// True once no lead row shows a sync chip (Queued, Syncing, Failed): synced rows carry none.
    private func expectNoSyncChip(timeout: TimeInterval) -> Bool {
        let chip = app.staticTexts.matching(NSPredicate(format: "label BEGINSWITH %@", "Sync status: ")).firstMatch
        let gone = XCTNSPredicateExpectation(predicate: NSPredicate(format: "exists == false"), object: chip)
        return XCTWaiter().wait(for: [gone], timeout: timeout) == .completed
    }

    private func attachScreenshot(_ name: String) {
        let attachment = XCTAttachment(screenshot: app.screenshot())
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
    }

    /// Review + edit: open an extracted lead, correct a field, save, and confirm the lead list
    /// reflects the edit (and the local store persisted it).
    func testReviewAndEditLead() {
        launchApp()
        let eventName = "Edit Test"

        let createButton = app.buttons["events.empty.create"]
        XCTAssertTrue(createButton.waitForExistence(timeout: 10), "Events home did not appear.")
        createButton.tap()
        let nameField = app.textFields["createEvent.name"]
        XCTAssertTrue(nameField.waitForExistence(timeout: .screenTransition), "Create-event sheet did not appear.")
        nameField.tap()
        nameField.typeOnceFocused(eventName)
        app.buttons["createEvent.submit"].tap()
        app.openCreatedEvent(eventName)
        expectScreen(app.navigationBars[eventName], "event detail")

        // Scan a badge -> FakeAPI fills the lead's fields (Ada Lovelace / Analytical Engines).
        app.buttons["event.scan"].tap()
        let shutter = app.buttons["capture.shutter"]
        XCTAssertTrue(shutter.waitForExistence(timeout: .screenTransition), "Shutter missing.")
        shutter.tapWhenHittable()
        let done = app.buttons["capture.done"]
        XCTAssertTrue(done.waitForExistence(timeout: .screenTransition), "Done button missing in the capture loop.")
        done.tap()

        let leadsLink = app.buttons["event.viewLeads"]
        XCTAssertTrue(leadsLink.waitForExistence(timeout: .screenTransition), "View leads action missing.")
        leadsLink.tap()
        let row = app.staticTexts["Ada Lovelace"]
        XCTAssertTrue(row.waitForExistence(timeout: 12), "Extracted lead should appear.")
        row.tap()

        // Correct the company on the detail screen, then save.
        expectScreen(app.navigationBars["Ada Lovelace"], "lead detail")
        clearAndType(into: "lead.company", "Northwind Labs")
        app.buttons["lead.save"].tap()

        // Back on the lead list, the row reflects the edit (the @Query store updated).
        XCTAssertTrue(
            app.staticTexts["Northwind Labs"].waitForExistence(timeout: .screenTransition),
            "Edited company should show in the lead list."
        )
    }

    /// View the in-app Stats & Leaderboard: open an event's stats, confirm the personal tiles,
    /// the event totals, the leaderboard standings + "your rank" render (from the in-memory
    /// canned board), and that switching leaderboard categories keeps the board on screen.
    func testViewLeaderboardAndStats() {
        launchApp()
        let eventName = "Stats Booth"

        let createButton = app.buttons["events.empty.create"]
        XCTAssertTrue(createButton.waitForExistence(timeout: 10), "Events home did not appear.")
        createButton.tap()
        let nameField = app.textFields["createEvent.name"]
        XCTAssertTrue(nameField.waitForExistence(timeout: .screenTransition), "Create-event sheet did not appear.")
        nameField.tap()
        nameField.typeOnceFocused(eventName)
        app.buttons["createEvent.submit"].tap()
        app.openCreatedEvent(eventName)
        expectScreen(app.navigationBars[eventName], "event detail")

        let statsLink = app.buttons["event.stats"]
        XCTAssertTrue(statsLink.waitForExistence(timeout: .screenTransition), "Leaderboard & stats action missing.")
        statsLink.tap()
        expectScreen(app.navigationBars["Stats"], "stats screen")

        // Personal + event numbers rendered.
        XCTAssertTrue(anyElement("stats.myLeads").waitForExistence(timeout: .screenTransition), "Personal leads tile missing.")
        XCTAssertTrue(anyElement("stats.totalLeads").exists, "Event total leads missing.")

        // Leaderboard: top standing, the caller's rank, and the category control all render.
        XCTAssertTrue(anyElement("standing.1").waitForExistence(timeout: .screenTransition), "Top standing missing.")
        XCTAssertTrue(anyElement("leaderboard.myRank").exists, "Your-rank row missing.")

        // Switch category; the board should re-render under the new category.
        let bestNotes = app.buttons["Best Notes"]
        XCTAssertTrue(bestNotes.waitForExistence(timeout: .screenTransition), "Best Notes category missing.")
        bestNotes.tap()
        XCTAssertTrue(
            anyElement("standing.1").waitForExistence(timeout: .screenTransition),
            "Standings should still render after switching category."
        )
    }

    /// Offline mode is auto-detected (no user action): launched offline, the persistent
    /// "Offline …" banner is visible app-wide, and the app still lands on the Events home.
    func testOfflineBannerShowsWhenOffline() {
        launchApp(offline: true)
        XCTAssertTrue(
            app.navigationBars["Events"].waitForExistence(timeout: 10),
            "App should still reach the Events home while offline."
        )
        XCTAssertTrue(
            anyElement("offline.banner").waitForExistence(timeout: .screenTransition),
            "The offline banner should be visible when launched offline."
        )
    }

    /// Online (the default UI-test mode), the offline banner must NOT be present.
    func testOfflineBannerHiddenWhenOnline() {
        launchApp()
        XCTAssertTrue(app.navigationBars["Events"].waitForExistence(timeout: 10), "Events home missing.")
        XCTAssertFalse(anyElement("offline.banner").exists, "Offline banner should be hidden online.")
    }

    /// Find an element by accessibility identifier regardless of its element type — the stat
    /// tiles and standing rows use `.accessibilityElement(children: .combine)`, so they surface
    /// as combined elements rather than plain static texts.
    private func anyElement(_ identifier: String) -> XCUIElement {
        app.descendants(matching: .any).matching(identifier: identifier).firstMatch
    }

    /// Assert we reached an expected screen, dumping the live hierarchy if we didn't.
    private func expectScreen(_ element: XCUIElement, _ description: String) {
        if !element.waitForExistence(timeout: .screenTransition) {
            print("=== UI HIERARCHY (missing: \(description)) ===\n\(app.debugDescription)")
        }
        XCTAssertTrue(element.exists, "Did not reach \(description).")
    }

    /// Tap a text field by accessibility identifier and type into it. Re-resolves the element
    /// after tapping and waits for the keyboard, so typing never races the focus change /
    /// keyboard animation (which can otherwise yield a stale, empty snapshot).
    private func type(into identifier: String, _ text: String,
                      file: StaticString = #filePath, line: UInt = #line) {
        let field = app.textFields[identifier]
        XCTAssertTrue(field.waitForExistence(timeout: .screenTransition), "Text field \(identifier) not found.")
        field.tap()
        _ = app.keyboards.element.waitForExistence(timeout: .screenTransition)
        app.textFields[identifier].typeOnceFocused(text, file: file, line: line)
    }

    /// Clear a text field's current contents, then type a replacement.
    private func clearAndType(into identifier: String, _ text: String,
                              file: StaticString = #filePath, line: UInt = #line) {
        let field = app.textFields[identifier]
        XCTAssertTrue(field.waitForExistence(timeout: .screenTransition), "Text field \(identifier) not found.")
        field.tap()
        _ = app.keyboards.element.waitForExistence(timeout: .screenTransition)
        let current = (field.value as? String) ?? ""
        if !current.isEmpty {
            let deletes = String(repeating: XCUIKeyboardKey.delete.rawValue, count: current.count)
            app.textFields[identifier].typeOnceFocused(deletes, file: file, line: line)
        }
        app.textFields[identifier].typeOnceFocused(text, file: file, line: line)
    }
}
