import UIKit
import XCTest

/// The event-demo fixes: the How scanme works tour, manual email checks and Next focus,
/// a Stats screen whose numbers agree, multi-day chart bars, the not-a-badge and merged capture
/// states, multi-photo import, full event names, and the clearer events toolbar.
/// Screenshots named `after-*` are kept for the demo review.
@MainActor
final class DemoPolishUITests: XCTestCase {
    private var app: XCUIApplication!

    override func setUp() {
        continueAfterFailure = false
    }

    // MARK: - How scanme works

    func testTourShowsOnceOnFirstRunAndCanBeSkipped() {
        launch(["UITEST_TOUR": "1"])
        let tour = anyElement("howItWorks")
        XCTAssertTrue(tour.waitForExistence(timeout: 10), "The first-run tour did not appear.")
        XCTAssertTrue(app.staticTexts["Scan a badge"].exists, "The tour starts with capture.")
        shot("after-tour-1")
        app.buttons["howItWorks.next"].tap()
        XCTAssertTrue(app.staticTexts["Your server reads it"].waitForExistence(timeout: .screenTransition), "Next moves to card 2.")
        shot("after-tour-2")
        app.buttons["howItWorks.next"].tap()
        XCTAssertTrue(app.staticTexts["Your team fills the gaps"].waitForExistence(timeout: .screenTransition))
        shot("after-tour-3")
        app.buttons["howItWorks.next"].tap()
        XCTAssertTrue(app.staticTexts["Leads reach Marketo"].waitForExistence(timeout: .screenTransition))
        XCTAssertTrue(app.buttons["Start capturing"].exists, "The last card ends the tour.")
        shot("after-tour-4")
        app.buttons["howItWorks.skip"].tap()
        XCTAssertTrue(tour.waitForNonExistence(timeout: .screenTransition), "Close did not end the tour.")
        XCTAssertTrue(app.buttons["events.empty.create"].waitForExistence(timeout: .screenTransition), "The events home is behind it.")
    }

    func testTourSkipsAtOnceAndPassesAccessibilityAudit() throws {
        for dark in [false, true] {
            launch(["UITEST_TOUR": "1"], dark: dark)
            XCTAssertTrue(anyElement("howItWorks").waitForExistence(timeout: 10))
            try app.performAccessibilityAudit(for: [.contrast, .sufficientElementDescription, .textClipped])
            if dark { shot("after-tour-1-dark") }
            app.buttons["howItWorks.skip"].tap()
            XCTAssertTrue(anyElement("howItWorks").waitForNonExistence(timeout: .screenTransition), "Skip did not close the tour.")
            app.terminate()
        }
    }

    func testTourFitsTheLargestTextSize() throws {
        launch(["UITEST_TOUR": "1"], largestText: true)
        XCTAssertTrue(anyElement("howItWorks").waitForExistence(timeout: 10))
        try app.performAccessibilityAudit(for: [.textClipped])
        shot("after-tour-1-largest-text")
        XCTAssertTrue(app.buttons["howItWorks.skip"].isHittableNow, "Skip must stay reachable at the largest size.")
    }

    func testTourReopensFromSettingsTheAccountMenuAndTheEventScreen() {
        launch()
        XCTAssertFalse(anyElement("howItWorks").waitForExistence(timeout: 2), "UI tests never get the tour unasked.")

        let menu = app.buttons["events.accountMenu"]
        XCTAssertTrue(menu.waitForExistence(timeout: 10))
        XCTAssertEqual(menu.label, "Account and settings", "The account menu says what it is.")
        menu.tap()
        app.buttons["How scanme works"].tapWhenHittable()
        expectTourThenClose()

        menu.tapWhenHittable()
        app.buttons["Settings"].tapWhenHittable()
        let settingsEntry = app.buttons["settings.howItWorks"]
        for _ in 0..<5 where !settingsEntry.isHittableNow { app.swipeUp() }
        settingsEntry.tapWhenHittable()
        expectTourThenClose()
        app.buttons["Done"].tapWhenHittable()

        openNewEvent("Help Booth")
        app.buttons["event.howItWorks"].tapWhenHittable()
        expectTourThenClose()
    }

    // MARK: - Manual entry

    func testManualEntryKeepsAnInvalidEmailOnTheForm() {
        launch()
        openNewEvent("Email Booth")
        app.buttons["event.capture"].tapWhenHittable()
        let first = app.textFields["capture.firstName"]
        XCTAssertTrue(first.waitForExistence(timeout: .screenTransition))
        first.typeOnceFocused("Alex")
        let email = app.textFields["capture.email"]
        revealInForm(email)
        email.tap()
        email.typeOnceFocused("alex@")
        app.buttons["capture.save"].tap()

        XCTAssertTrue(anyElement("capture.emailError").waitForExistence(timeout: .screenTransition), "No inline email error.")
        XCTAssertTrue(app.navigationBars["New lead"].exists, "Save closed the form with a bad email.")
        XCTAssertTrue(email.waitUntil("exists == true AND hasKeyboardFocus == true", "keep focus",
                                      file: #filePath, line: #line), "Focus is not on Email.")
        shot("after-manual-invalid-email")

        email.typeOnceFocused("example.com")
        XCTAssertTrue(anyElement("capture.emailError").waitForNonExistence(timeout: .screenTransition), "A fixed email still shows the error.")
        app.buttons["capture.save"].tap()
        XCTAssertTrue(app.buttons["event.scan"].waitForExistence(timeout: .screenTransition), "A valid email saves and closes.")
        app.buttons["event.viewLeads"].tapWhenHittable()
        XCTAssertTrue(app.staticTexts["alex@example.com"].waitForExistence(timeout: .screenTransition))
        XCTAssertFalse(anything(containing: "422").exists, "No raw status code reaches the rep.")
    }

    func testNextMovesFocusDownTheFormAndKeepsEveryValue() {
        launch()
        openNewEvent("Next Booth")
        app.buttons["event.capture"].tapWhenHittable()
        let first = app.textFields["capture.firstName"]
        XCTAssertTrue(first.waitForExistence(timeout: .screenTransition))
        first.typeOnceFocused("Ada")
        let next = app.keyboards.buttons["next"]
        let values = [("lastName", "Lovelace"), ("company", "Analytical Engines"), ("jobTitle", "Mathematician"),
                      ("email", "ada@example.com")]
        // Each Next lands focus on the next field, and the field it left keeps its text.
        var previous = (first, "Ada")
        for (key, value) in values {
            let field = app.textFields["capture." + key]
            field.typeAfterMovingFocus(with: next, value)
            if previous.0.exists { XCTAssertTrue(previous.0.waitForValue(previous.1), "\(previous.0) lost its text") }
            XCTAssertTrue(field.waitForValue(value), "\(key) did not take the typed text")
            previous = (field, value)
        }
        shot("after-manual-next-chain")
    }

    func testYesNoQuestionIsTwoButtons() {
        launch()
        openNewEvent("Question Booth")
        // Add a yes/no question through the event's question editor.
        app.buttons["event.edit"].tapWhenHittable()
        let fields = app.buttons["editEvent.fields"]
        for _ in 0..<8 where !(fields.exists && fields.isHittableNow) { app.swipeUp() }
        fields.tap()
        let label = app.textFields["fields.label"]
        XCTAssertTrue(label.waitForExistence(timeout: .screenTransition))
        label.tap()
        label.typeOnceFocused("Wants a demo")
        app.buttons["fields.type"].tapWhenHittable()
        app.buttons["Yes / no"].tapWhenHittable()
        app.buttons["fields.add"].tapWhenHittable()
        XCTAssertTrue(app.staticTexts["Wants a demo"].waitForExistence(timeout: .screenTransition))
        app.navigationBars["Custom fields"].buttons.firstMatch.tap()
        XCTAssertTrue(app.navigationBars["Edit Event"].waitForExistence(timeout: .screenTransition))
        app.navigationBars["Edit Event"].buttons["Cancel"].tap()

        app.buttons["event.capture"].tapWhenHittable()
        let yes = app.buttons["custom.answer.yes"]
        XCTAssertTrue(app.textFields["capture.firstName"].waitForExistence(timeout: .screenTransition))
        app.buttons["capture.keyboardDone"].tapWhenHittable()
        for _ in 0..<8 where !(yes.exists && yes.isHittableNow) { app.swipeUp() }
        XCTAssertTrue(yes.isHittableNow, "The Yes answer is not reachable.")
        XCTAssertTrue(app.buttons["custom.answer.no"].exists)
        XCTAssertFalse(app.buttons["Choose…"].exists, "The old picker is gone.")
        yes.tap()
        XCTAssertTrue(yes.isSelected, "Yes is selected after one tap.")
        yes.tap()
        XCTAssertFalse(yes.isSelected, "Tapping Yes again clears the answer.")
    }

    // MARK: - Stats

    func testStatsNumbersAgreeWithTheServer() {
        launch(largestText: true)  // every standing is a row, so its supporting line is readable
        openStats("Stats Booth")
        // FakeAPI: QA Rep has 5 leads (stats/me) and 19 points. The row must say 5 leads too.
        let myLeads = anyElement("stats.myLeads")
        reveal(myLeads)
        XCTAssertEqual(myLeads.label, "Leads: 5")
        expect("standing.2", "Rank 2, QA Rep (you), 19 points, 5 leads · 3 with notes")
        let rule = anyElement("leaderboard.pointsRule")
        reveal(rule)
        XCTAssertTrue(rule.label.hasPrefix("How points work: 1 for each lead with an email"), rule.label)
        XCTAssertFalse(anything(containing: "scorable").exists, "Developer words are gone.")
        XCTAssertFalse(anything(containing: "1 leads").exists)
    }

    func testStatsScreenshots() {
        for dark in [false, true] {
            launch(dark: dark)
            openStats("Stats Booth")
            XCTAssertTrue(app.buttons["Top Score"].waitForExistence(timeout: .screenTransition), "The board is named for its points.")
            shot(dark ? "after-stats-top-dark" : "after-stats-top")
            let board = anyElement("leaderboard.pointsRule")
            reveal(board)
            shot(dark ? "after-stats-board-dark" : "after-stats-board")
            let totals = anyElement("stats.totalsNote")
            reveal(totals)
            shot(dark ? "after-stats-totals-dark" : "after-stats-totals")
            app.terminate()
        }
    }

    func testTiesAreMarked() {
        launch(["UITEST_LEADERBOARD_TIED": "1"])
        openStats("Tie Booth")
        let segment = app.buttons["Best Notes"]
        reveal(segment)
        segment.tap()
        let tied = app.descendants(matching: .any).matching(identifier: "standing.1")
        let two = XCTNSPredicateExpectation(predicate: NSPredicate(format: "count == 2"), object: tied)
        XCTAssertEqual(XCTWaiter().wait(for: [two], timeout: .dataSettled), .completed)
        XCTAssertTrue(tied.allElementsBoundByIndex.allSatisfy { $0.label.hasPrefix("Tied for rank 1, ") },
                      tied.allElementsBoundByIndex.map(\.label).joined(separator: " | "))
        expect("standing.3", "Rank 3, QA Rep (you), note rate 60%")
        let note = anyElement("leaderboard.tieNote")
        reveal(note)
        shot("after-stats-ties")
    }

    func testMultiDayChartKeepsEachDaysHourApart() {
        launch(["UITEST_STATS_MULTIDAY": "1"])
        openStats("Two Day Booth")
        let header = app.staticTexts["Leads over time"]
        for _ in 0..<6 where !header.isHittableNow { app.swipeUp() }
        let chart = app.otherElements["Leads captured per hour"]
        XCTAssertTrue(chart.waitForExistence(timeout: .screenTransition))
        let bars = chart.children(matching: .any).allElementsBoundByIndex
        XCTAssertEqual(bars.map(\.label), ["May 4, 10", "May 4, 11", "May 5, 10", "May 5, 11"],
                       "The same hour on two days must be two bars, in order.")
        XCTAssertEqual(bars.map { $0.value as? String ?? "" }, ["5", "3", "4", "3"])
        shot("after-stats-multiday-chart")
    }

    // MARK: - Capture outcomes

    func testNonBadgePhotoOffersRetakeEnterOrKeep() {
        launch(["UITEST_EXTRACTION": "non_badge"])
        openNewEvent("Logo Booth")
        app.buttons["event.scan"].tapWhenHittable()
        app.buttons["capture.shutter"].tapWhenHittable()
        let chip = app.buttons["capture.recent.review"].firstMatch
        let notBadge = XCTNSPredicateExpectation(predicate: NSPredicate(format: "label CONTAINS 'Not a badge?'"), object: chip)
        XCTAssertEqual(XCTWaiter().wait(for: [notBadge], timeout: 15), .completed, "Chip says \(chip.label)")
        XCTAssertTrue(anyElement("capture.outcomeBanner").exists, "The banner explains it.")
        shot("after-non-badge-strip")
        chip.tap()
        let options = app.buttons["Delete and retake"].firstMatch
        XCTAssertTrue(options.waitForExistence(timeout: .screenTransition), "The options did not open.")
        XCTAssertTrue(anything(containing: "doesn't look like a badge").exists, "The options say what is wrong.")
        XCTAssertTrue(app.buttons["Keep it"].firstMatch.exists)
        shot("after-non-badge-options")
        app.buttons["Enter details by hand"].firstMatch.tap()
        XCTAssertTrue(app.buttons["lead.save"].waitForExistence(timeout: .screenTransition), "Enter details opens the lead with its photo.")
        app.buttons["lead.close"].tapWhenHittable()

        chip.tapWhenHittable()
        app.buttons["Delete and retake"].firstMatch.tapWhenHittable()
        XCTAssertTrue(chip.waitForNonExistence(timeout: .screenTransition), "Retake removes the capture.")
        XCTAssertFalse(anyElement("capture.count").exists, "Nothing is counted after the retake.")
        XCTAssertTrue(app.buttons["capture.shutter"].isHittableNow, "The shutter is ready for the retake.")
    }

    /// Once the rep types the details in, the capture is a normal one: no warning, normal review.
    func testNonBadgeEnteredByHandBecomesANormalCapture() {
        launch(["UITEST_EXTRACTION": "non_badge"])
        openNewEvent("Fixed Booth")
        app.buttons["event.scan"].tapWhenHittable()
        app.buttons["capture.shutter"].tapWhenHittable()
        let chip = app.buttons["capture.recent.review"].firstMatch
        let notBadge = XCTNSPredicateExpectation(predicate: NSPredicate(format: "label CONTAINS 'Not a badge?'"), object: chip)
        XCTAssertEqual(XCTWaiter().wait(for: [notBadge], timeout: 15), .completed)
        chip.tap()
        app.buttons["Enter details by hand"].firstMatch.tapWhenHittable()
        let first = app.textFields["lead.firstName"]
        XCTAssertTrue(first.waitForExistence(timeout: .screenTransition))
        first.tap()
        first.typeOnceFocused("Rosa")
        app.buttons["lead.keyboardDone"].tapWhenHittable()
        app.buttons["lead.save"].tapWhenHittable()
        let named = XCTNSPredicateExpectation(predicate: NSPredicate(format: "label CONTAINS 'Rosa'"), object: chip)
        XCTAssertEqual(XCTWaiter().wait(for: [named], timeout: 10), .completed, "Chip reads \(chip.label)")
        XCTAssertFalse(anyElement("capture.outcomeBanner").exists, "The warning is gone once the details are in.")
        chip.tap()
        XCTAssertTrue(app.buttons["lead.save"].waitForExistence(timeout: .screenTransition), "The chip opens normal review again.")
    }

    func testNonBadgeKeepLeavesTheLeadForReview() {
        launch(["UITEST_EXTRACTION": "non_badge"])
        openNewEvent("Keep Booth")
        app.buttons["event.scan"].tapWhenHittable()
        app.buttons["capture.shutter"].tapWhenHittable()
        let chip = app.buttons["capture.recent.review"].firstMatch
        let notBadge = XCTNSPredicateExpectation(predicate: NSPredicate(format: "label CONTAINS 'Not a badge?'"), object: chip)
        XCTAssertEqual(XCTWaiter().wait(for: [notBadge], timeout: 15), .completed)
        chip.tap()
        app.buttons["Keep it"].firstMatch.tapWhenHittable()
        app.buttons["capture.done"].tapWhenHittable()
        app.buttons["event.viewLeads"].tapWhenHittable()
        XCTAssertTrue(app.staticTexts["Needs review"].waitForExistence(timeout: .screenTransition), "Keep leaves the capture, flagged.")
    }

    func testDuplicateBadgeShowsMergedAndCountsOnce() {
        launch(["UITEST_DEDUP": "1"])
        openNewEvent("Dupe Booth")
        app.buttons["event.scan"].tapWhenHittable()
        let shutter = app.buttons["capture.shutter"]
        shutter.tapWhenHittable()
        let count = anyElement("capture.count")
        XCTAssertTrue(count.waitForExistence(timeout: .screenTransition))
        // Let the first capture extract before the second, so the second is the duplicate.
        let first = app.buttons["capture.recent.review"].firstMatch
        let named = XCTNSPredicateExpectation(predicate: NSPredicate(format: "label CONTAINS 'Ada Lovelace'"), object: first)
        XCTAssertEqual(XCTWaiter().wait(for: [named], timeout: 15), .completed)
        shutter.tapWhenHittable()
        let merged = anyElement("capture.recent.merged")
        XCTAssertTrue(merged.waitForExistence(timeout: 20), "The second capture of one badge says it merged.")
        let once = XCTNSPredicateExpectation(
            predicate: NSPredicate(format: "label == %@", "1 captured, 1 already captured before and merged"), object: count)
        XCTAssertEqual(XCTWaiter().wait(for: [once], timeout: .dataSettled), .completed, "Count reads \(count.label)")
        shot("after-strip-merged")
    }

    func testStripShowsSeveralCompactChips() {
        launch()
        openNewEvent("Strip Booth")
        app.buttons["event.scan"].tapWhenHittable()
        let shutter = app.buttons["capture.shutter"]
        for _ in 0..<4 {
            shutter.tapWhenHittable()
            _ = app.buttons["capture.recent.review"].firstMatch.waitForExistence(timeout: .screenTransition)
        }
        let chips = app.buttons.matching(identifier: "capture.recent.review").allElementsBoundByIndex
        let window = app.windows.firstMatch.frame
        let onScreen = chips.filter { window.contains($0.frame) }
        XCTAssertGreaterThanOrEqual(onScreen.count, 2, "At least two whole chips fit across.")
        XCTAssertLessThanOrEqual(chips.first?.frame.width ?? 999, 140, "Chips are compact.")
        shot("after-strip-compact")
    }

    func testLibraryImportTakesSeveralPhotos() {
        launch()
        openNewEvent("Import Booth")
        app.buttons["event.scan"].tapWhenHittable()
        app.buttons["capture.library"].tapWhenHittable()
        let photos = app.images.matching(NSPredicate(format: "label BEGINSWITH 'Photo,'"))
        // A cold hosted simulator took over 15 s to show the system picker.
        XCTAssertTrue(photos.firstMatch.waitForExistence(timeout: 40), "The photo picker did not open.")
        guard photos.count >= 2 else { return XCTFail("The simulator library needs two photos.") }
        // Tap two different photos by their labels: the grid can re-lay out after the first tap
        // (it did on hosted CI), and a second tap by index then landed on the same photo.
        let labels = (0..<2).map { photos.element(boundBy: $0).label }
        XCTAssertNotEqual(labels[0], labels[1], "The first two photos must be different: \(labels)")
        for label in labels {
            let photo = app.images.matching(NSPredicate(format: "label == %@", label)).firstMatch
            XCTAssertTrue(photo.waitForExistence(timeout: .screenTransition), "\(label) is gone from the picker")
            photo.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5)).tap()
        }
        let add = app.buttons["Add"]
        XCTAssertTrue(add.waitForExistence(timeout: .screenTransition), "A multi-photo picker confirms with Add.")
        add.tap()
        let count = anyElement("capture.count")
        let two = XCTNSPredicateExpectation(predicate: NSPredicate(format: "label == '2 captured'"), object: count)
        // timing: the import reads both photos from the system library, which a cold hosted simulator
        // does slowly (in one CI run the count never showed in 20 s). Reading `count.label` for the
        // message fails the test on its own when the element is missing, so check `exists` first.
        XCTAssertEqual(XCTWaiter().wait(for: [two], timeout: 45), .completed,
                       "Count reads \(count.exists ? count.label : "nothing: capture.count is missing")")
    }

    /// A library load that never returns (the system ended the picker mid-load) used to leave the
    /// screen busy for good: the shutter and the library button stayed disabled. It now ends with
    /// an error after the load limit, and the screen works again.
    func testLibraryImportThatNeverLoadsEndsWithAnError() {
        launch(["UITEST_LIBRARY_LOAD": "hang", "UITEST_LIBRARY_LOAD_LIMIT": "3"])
        openNewEvent("Stuck Import Booth")
        app.buttons["event.scan"].tapWhenHittable()
        let shutter = app.buttons["capture.shutter"]
        let library = app.buttons["capture.library"]
        XCTAssertTrue(shutter.waitForExistence(timeout: .screenTransition))
        library.tapWhenHittable()
        let photos = app.images.matching(NSPredicate(format: "label BEGINSWITH 'Photo,'"))
        // A cold hosted simulator took over 15 s to show the system picker.
        XCTAssertTrue(photos.firstMatch.waitForExistence(timeout: 40), "The photo picker did not open.")
        photos.firstMatch.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5)).tap()
        let add = app.buttons["Add"]
        XCTAssertTrue(add.waitForExistence(timeout: .screenTransition), "A multi-photo picker confirms with Add.")
        add.tap()
        let alert = app.alerts["Badge not saved"]
        XCTAssertTrue(alert.waitForExistence(timeout: 20), "A load that never returns must end with an error.")
        XCTAssertTrue(alert.staticTexts["That photo took too long to load. Choose it again, or choose another image."].exists,
                      "The error says what happened.")
        alert.buttons["Cancel"].tap()
        XCTAssertTrue(alert.waitForNonExistence(timeout: .screenTransition))
        XCTAssertTrue(shutter.isEnabled, "The shutter works again after the error.")
        XCTAssertTrue(library.isEnabled, "The library button works again after the error.")
        XCTAssertFalse(anyElement("capture.count").exists, "Nothing was captured.")
    }

    // MARK: - Event screen and events home

    func testLongEventNameIsShownInFull() throws {
        let name = "KubeCon NA 2026 Booth Review and Partner Meetups"
        launch()
        openNewEvent(name)
        let title = anyElement("event.title")
        XCTAssertTrue(title.waitForExistence(timeout: .screenTransition))
        XCTAssertEqual(title.label, name)
        XCTAssertTrue(app.windows.firstMatch.frame.contains(title.frame), "The title runs off screen: \(title.frame)")
        try app.performAccessibilityAudit(for: [.textClipped]) { issue in
            guard let element = issue.element else { return false }
            return !element.frame.intersects(title.frame)
        }
        shot("after-event-title")
    }

    func testFailedSyncWarningIsLabeledAndExplained() {
        launch(["UITEST_INGEST_FAILS": "rejected"])
        openNewEvent("Warn Booth")
        app.buttons["event.capture"].tapWhenHittable()
        let first = app.textFields["capture.firstName"]
        XCTAssertTrue(first.waitForExistence(timeout: .screenTransition))
        first.typeOnceFocused("Rita")
        app.buttons["capture.save"].tapWhenHittable()
        XCTAssertTrue(anyElement("event.unsynced").waitForExistence(timeout: 10),
                      "The event screen says a lead has not synced, so its count can differ from Stats.")
        app.buttons["event.viewLeads"].tapWhenHittable()
        let error = anyElement("lead.error")
        XCTAssertTrue(error.waitForExistence(timeout: 10))
        XCTAssertFalse(error.label.contains("422"), error.label)
        XCTAssertTrue(error.label.contains("This lead wasn't saved to the server."), error.label)
        shot("after-lead-error-plain")
        app.navigationBars.buttons.element(boundBy: 0).tapWhenHittable()
        app.navigationBars.buttons.element(boundBy: 0).tapWhenHittable()
        let warning = app.buttons["events.failed"]
        XCTAssertTrue(warning.waitForExistence(timeout: .screenTransition))
        XCTAssertTrue(warning.label.contains("1 lead not synced"), warning.label)
        warning.tap()
        XCTAssertTrue(app.alerts["1 lead didn't sync"].waitForExistence(timeout: .screenTransition), "Tapping the warning explains it.")
        shot("after-events-warning-explained")
        app.alerts.buttons["OK"].tap()
    }

    func testEventScopeIsAMenuAtTheLargestTextSize() {
        launch(largestText: true)
        let scope = app.buttons["events.scope"]
        XCTAssertTrue(scope.waitForExistence(timeout: 10), "Active/Past is a menu button at accessibility sizes.")
        XCTAssertFalse(app.segmentedControls["events.scope"].exists)
        XCTAssertGreaterThanOrEqual(scope.frame.height, 44)
    }

    // MARK: - Helpers

    private func launch(_ env: [String: String] = [:], dark: Bool = false, largestText: Bool = false) {
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        for (key, value) in env { app.launchEnvironment[key] = value }
        if dark { app.launchEnvironment["UITEST_APPEARANCE"] = "dark" }
        if largestText {
            app.launchArguments += [
                "-UIPreferredContentSizeCategoryName", UIContentSizeCategory.accessibilityExtraExtraExtraLarge.rawValue,
            ]
        }
        app.launch()
    }

    private func openNewEvent(_ name: String) {
        let create = app.buttons["events.empty.create"]
        XCTAssertTrue(create.waitForExistence(timeout: 10), "Events home did not appear.")
        create.tap()
        let field = app.textFields["createEvent.name"]
        XCTAssertTrue(field.waitForExistence(timeout: .screenTransition), "Create-event sheet did not appear.")
        field.tap()
        field.typeOnceFocused(name)
        app.buttons["createEvent.submit"].tap()
        app.openCreatedEvent(name)
        XCTAssertTrue(app.buttons["event.scan"].waitForExistence(timeout: .screenTransition), "Event screen did not appear.")
    }

    private func openStats(_ name: String) {
        openNewEvent(name)
        let stats = app.buttons["event.stats"]
        reveal(stats)
        stats.tap()
        XCTAssertTrue(app.navigationBars["Stats"].waitForExistence(timeout: .screenTransition), "Stats screen did not appear.")
    }

    private func expectTourThenClose() {
        let tour = anyElement("howItWorks")
        XCTAssertTrue(tour.waitForExistence(timeout: .screenTransition), "The tour did not open.")
        app.buttons["howItWorks.skip"].tapWhenHittable()
        XCTAssertTrue(tour.waitForNonExistence(timeout: .screenTransition), "The tour did not close.")
    }

    private func expect(_ identifier: String, _ label: String) {
        let element = anyElement(identifier)
        reveal(element)
        let match = XCTNSPredicateExpectation(predicate: NSPredicate(format: "label == %@", label), object: element)
        XCTAssertEqual(XCTWaiter().wait(for: [match], timeout: .dataSettled), .completed,
                       "Expected \(identifier) to read “\(label)”; got “\(element.label)”.")
    }

    /// Form rows are built only near the screen, so drag the form (in its right margin, above
    /// the Save bar) until the field exists and can be tapped.
    private func revealInForm(_ field: XCUIElement) {
        let save = app.buttons["capture.save"]
        for _ in 0..<8 {
            if field.exists, field.isHittableNow, field.frame.maxY < save.frame.minY - 8 { break }
            let start = app.coordinate(withNormalizedOffset: .zero)
                .withOffset(CGVector(dx: app.frame.width * 0.8, dy: save.frame.minY - 24))
            start.press(forDuration: 0.05, thenDragTo: start.withOffset(CGVector(dx: 0, dy: -100)),
                        withVelocity: .slow, thenHoldForDuration: 0.2)
        }
        XCTAssertTrue(field.isHittableNow, "\(field) is not reachable.")
    }

    private func reveal(_ element: XCUIElement) {
        XCTAssertTrue(element.waitForExistence(timeout: .screenTransition), "\(element) missing.")
        for _ in 0..<10 where !element.isHittableNow { app.swipeUp() }
        XCTAssertTrue(element.isHittableNow, "\(element) is not reachable.")
    }

    private func anyElement(_ identifier: String) -> XCUIElement {
        app.descendants(matching: .any).matching(identifier: identifier).firstMatch
    }

    private func anything(containing text: String) -> XCUIElement {
        app.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS %@", text)).firstMatch
    }

    private func shot(_ name: String) {
        attachScreenshot(of: app, named: name)
    }
}
