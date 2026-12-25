import XCTest

@MainActor
final class CaptureReliabilityUITests: XCTestCase {
    private var app: XCUIApplication!

    override func setUp() { continueAfterFailure = false }

    private func launch(_ environment: [String: String] = [:]) {
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        environment.forEach { app.launchEnvironment[$0.key] = $0.value }
        app.launch()
    }

    private func createEvent() {
        let create = app.buttons["events.empty.create"]
        XCTAssertTrue(create.waitForExistence(timeout: 10))
        create.tap()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: .screenTransition))
        name.tap()
        name.typeOnceFocused("Reliability Show")
        app.buttons["createEvent.submit"].tap()
        app.openCreatedEvent("Reliability Show")
        XCTAssertTrue(app.buttons["event.capture"].waitForExistence(timeout: .screenTransition))
    }

    func testFailedManualSaveKeepsTheFormAndDoesNotCreateALead() {
        launch(["UITEST_SAVE_FAILS": "1"])
        createEvent()
        app.buttons["event.capture"].tap()
        let name = app.textFields["capture.firstName"]
        XCTAssertTrue(name.waitForExistence(timeout: .screenTransition))
        name.tap()
        name.typeOnceFocused("Ada")
        app.buttons["capture.save"].tap()
        let alert = app.alerts["Lead not saved"]
        XCTAssertTrue(alert.waitForExistence(timeout: .screenTransition))
        alert.buttons["OK"].tap()
        XCTAssertEqual(name.value as? String, "Ada")
        app.buttons["Cancel"].tap()
        app.buttons["capture.discard"].firstMatch.tap()
        app.buttons["event.viewLeads"].tapWhenHittable()
        XCTAssertFalse(app.staticTexts["Ada"].exists)
    }

    func testDraftCancelKeepsDetailsUntilDiscardIsConfirmed() {
        launch()
        createEvent()
        app.buttons["event.capture"].tap()
        let name = app.textFields["capture.firstName"]
        XCTAssertTrue(name.waitForExistence(timeout: .screenTransition))
        XCTAssertFalse(app.buttons["capture.save"].isEnabled, "an empty form is visibly inactive")
        let empty = XCTAttachment(screenshot: app.screenshot())
        empty.name = "manual-draft-empty-disabled-save"
        empty.lifetime = .keepAlways
        add(empty)
        name.tap()
        name.typeOnceFocused("Ada")
        XCTAssertEqual(name.label, "First name", "the field keeps its accessible label after typing")
        let done = app.buttons["capture.keyboardDone"]
        XCTAssertTrue(done.waitForExistence(timeout: .screenTransition))
        done.tap()
        XCTAssertTrue(app.keyboards.firstMatch.waitForNonExistence(timeout: .screenTransition))
        let draft = XCTAttachment(screenshot: app.screenshot())
        draft.name = "manual-draft-with-labels"
        draft.lifetime = .keepAlways
        add(draft)
        app.navigationBars.buttons["Cancel"].tap()
        XCTAssertTrue(app.buttons["capture.discard"].firstMatch.waitForExistence(timeout: .screenTransition))
        app.buttons["Keep editing"].firstMatch.tap()
        XCTAssertEqual(name.value as? String, "Ada")
        XCTAssertTrue(app.buttons["capture.save"].isEnabled)
        app.navigationBars.buttons["Cancel"].tap()
        app.buttons["capture.discard"].firstMatch.tap()
        XCTAssertTrue(app.buttons["event.viewLeads"].waitForExistence(timeout: .screenTransition))
        app.buttons["event.viewLeads"].tap()
        XCTAssertTrue(app.staticTexts["No leads yet"].waitForExistence(timeout: .screenTransition))
        XCTAssertTrue(app.buttons["leads.empty.scan"].exists)
        app.buttons["leads.empty.manual"].tap()
        XCTAssertTrue(name.waitForExistence(timeout: .screenTransition))
        XCTAssertFalse(app.buttons["capture.save"].isEnabled)
        app.navigationBars.buttons["Cancel"].tap()
        XCTAssertTrue(app.navigationBars["Leads"].waitForExistence(timeout: .screenTransition), "empty drafts need no discard prompt")
    }

    func testUnavailableStorageShowsRecoveryInstructionsWithoutCrashing() {
        launch(["UITEST_STORAGE_UNAVAILABLE": "1"])
        XCTAssertTrue(app.staticTexts["Local storage unavailable"].waitForExistence(timeout: 10))
        XCTAssertFalse(app.buttons["events.empty.create"].exists)
    }

    func testEmptyLeadListCanCreateItsFirstLeadByEitherRoute() {
        for manual in [true, false] {
            launch()
            createEvent()
            app.buttons["event.viewLeads"].tap()
            XCTAssertTrue(app.staticTexts["No leads yet"].waitForExistence(timeout: .screenTransition))
            app.buttons[manual ? "leads.empty.manual" : "leads.empty.scan"].tap()
            if manual {
                let name = app.textFields["capture.firstName"]
                XCTAssertTrue(name.waitForExistence(timeout: .screenTransition))
                name.tap()
                name.typeOnceFocused("Ada Lovelace")
                app.buttons["capture.save"].tap()
            } else {
                let shutter = app.buttons["capture.shutter"]
                XCTAssertTrue(shutter.waitForExistence(timeout: .screenTransition))
                shutter.tap()
                XCTAssertTrue(app.descendants(matching: .any)["capture.count"].firstMatch.waitForExistence(timeout: .screenTransition))
                app.buttons["capture.done"].tap()
            }
            XCTAssertTrue(app.navigationBars["Leads"].waitForExistence(timeout: .screenTransition))
            XCTAssertTrue(app.staticTexts["Ada Lovelace"].waitForExistence(timeout: 10))
            XCTAssertFalse(app.staticTexts["No leads yet"].exists)
        }
    }

    func testFailedBadgeSaveDoesNotReportSuccessAndCanRetry() {
        launch(["UITEST_SAVE_FAILS": "1"])
        createEvent()
        app.buttons["event.scan"].tap()
        let shutter = app.buttons["capture.shutter"]
        XCTAssertTrue(shutter.waitForExistence(timeout: .screenTransition))
        shutter.tap()
        let alert = app.alerts["Badge not saved"]
        XCTAssertTrue(alert.waitForExistence(timeout: .screenTransition))
        // Each failed retry must bring the alert back, not only the first one.
        for attempt in 1...3 {
            alert.buttons["Try again"].tap()
            XCTAssertTrue(alert.waitForExistence(timeout: .screenTransition), "alert is shown again after failed retry \(attempt)")
            XCTAssertTrue(alert.staticTexts["This badge could not be saved on your iPhone. Free up storage, then try again."].exists,
                          "retry \(attempt) explains the storage failure")
            XCTAssertTrue(alert.buttons["Try again"].exists, "retry \(attempt) still offers another retry")
            let shot = XCTAttachment(screenshot: app.screenshot())
            shot.name = "badge-not-saved-after-retry-\(attempt)"
            shot.lifetime = .keepAlways
            add(shot)
        }
        alert.buttons["Cancel"].tap()
        XCTAssertTrue(alert.waitForNonExistence(timeout: .screenTransition))
        XCTAssertFalse(app.descendants(matching: .any)["capture.count"].exists, "no failed retry is reported as a capture")
        XCTAssertTrue(shutter.isEnabled)

        // After Cancel the loop is usable again: a new shot fails loudly with a fresh retryable alert.
        shutter.tap()
        XCTAssertTrue(alert.waitForExistence(timeout: .screenTransition), "a new failed shot after Cancel shows the alert again")
        XCTAssertTrue(alert.buttons["Try again"].exists)
        alert.buttons["Cancel"].tap()
        XCTAssertTrue(alert.waitForNonExistence(timeout: .screenTransition))
        XCTAssertFalse(app.descendants(matching: .any)["capture.count"].exists)
    }

    func testRequiredQuestionsSurviveAnOfflineRelaunch() {
        launch()
        createEvent()
        app.buttons["event.edit"].tap()
        for _ in 0..<8 {
            if app.buttons["editEvent.fields"].isHittableNow { break }
            app.swipeUp()
        }
        app.buttons["editEvent.fields"].tap()
        let label = app.textFields["fields.label"]
        XCTAssertTrue(label.waitForExistence(timeout: .screenTransition))
        label.tap()
        label.typeOnceFocused("Product interest\n")
        XCTAssertTrue(app.keyboards.firstMatch.waitForNonExistence(timeout: .screenTransition))
        let required = app.switches["fields.required"]
        XCTAssertTrue(required.waitUntilHittable())
        required.coordinate(withNormalizedOffset: CGVector(dx: 0.9, dy: 0.5)).tap()
        XCTAssertTrue(required.waitForValue("1"), "the field is required before it is created")
        app.buttons["fields.add"].tap()
        XCTAssertTrue(app.staticTexts["Product interest"].waitForExistence(timeout: .screenTransition))
        app.navigationBars["Custom fields"].buttons["Edit Event"].tap()
        XCTAssertTrue(app.navigationBars["Edit Event"].waitForExistence(timeout: .screenTransition))
        app.navigationBars["Edit Event"].buttons["Cancel"].tap()
        app.staticTexts["Event details"].tapWhenHittable()
        XCTAssertTrue(app.staticTexts["Product interest"].waitForExistence(timeout: .screenTransition))
        app.terminate()

        launch(["UITEST_EVENTS_OFFLINE": "1", "UITEST_KEEP_EVENTS_CACHE": "1"])
        let row = app.staticTexts["Reliability Show"]
        XCTAssertTrue(row.waitForExistence(timeout: 10))
        row.tap()
        app.buttons["event.capture"].tapWhenHittable()
        let name = app.textFields["capture.firstName"]
        XCTAssertTrue(name.waitForExistence(timeout: .screenTransition))
        name.tap()
        name.typeOnceFocused("Ada")
        let save = app.buttons["capture.save"]
        XCTAssertFalse(save.isEnabled, "required questions must not disappear offline")
        app.buttons["capture.keyboardDone"].tapWhenHittable()
        let answer = app.textFields["custom.product_interest"]
        var scrolls = 0
        while !answer.isHittableNow, scrolls < 5 { app.swipeUp(); scrolls += 1 }
        XCTAssertTrue(answer.waitForExistence(timeout: .screenTransition))
        answer.tap()
        answer.typeOnceFocused("Platform")
        app.buttons["capture.keyboardDone"].tapWhenHittable()
        XCTAssertTrue(app.keyboards.firstMatch.waitForNonExistence(timeout: .screenTransition), "Done also dismisses event-question keyboards")
        XCTAssertTrue(save.isEnabled)
        save.tap()
        XCTAssertTrue(app.buttons["event.capture"].waitForExistence(timeout: .screenTransition))
    }
}
