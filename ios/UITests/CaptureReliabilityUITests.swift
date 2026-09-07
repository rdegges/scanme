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
        XCTAssertTrue(name.waitForExistence(timeout: 5))
        name.tap()
        name.typeText("Reliability Show")
        app.buttons["createEvent.submit"].tap()
        let row = app.staticTexts["Reliability Show"]
        XCTAssertTrue(row.waitForExistence(timeout: 5))
        row.tap()
        XCTAssertTrue(app.buttons["event.capture"].waitForExistence(timeout: 5))
    }

    func testFailedManualSaveKeepsTheFormAndDoesNotCreateALead() {
        launch(["UITEST_SAVE_FAILS": "1"])
        createEvent()
        app.buttons["event.capture"].tap()
        let name = app.textFields["capture.firstName"]
        XCTAssertTrue(name.waitForExistence(timeout: 5))
        name.tap()
        name.typeText("Ada")
        app.buttons["capture.save"].tap()
        let alert = app.alerts["Lead not saved"]
        XCTAssertTrue(alert.waitForExistence(timeout: 5))
        alert.buttons["OK"].tap()
        XCTAssertEqual(name.value as? String, "Ada")
        app.buttons["Cancel"].tap()
        app.buttons["event.viewLeads"].tap()
        XCTAssertFalse(app.staticTexts["Ada"].exists)
    }

    func testUnavailableStorageShowsRecoveryInstructionsWithoutCrashing() {
        launch(["UITEST_STORAGE_UNAVAILABLE": "1"])
        XCTAssertTrue(app.staticTexts["Local storage unavailable"].waitForExistence(timeout: 10))
        XCTAssertFalse(app.buttons["events.empty.create"].exists)
    }

    func testFailedBadgeSaveDoesNotReportSuccessAndCanRetry() {
        launch(["UITEST_SAVE_FAILS": "1"])
        createEvent()
        app.buttons["event.scan"].tap()
        let shutter = app.buttons["capture.shutter"]
        XCTAssertTrue(shutter.waitForExistence(timeout: 5))
        shutter.tap()
        let alert = app.alerts["Badge not saved"]
        XCTAssertTrue(alert.waitForExistence(timeout: 5))
        alert.buttons["Try again"].tap()
        XCTAssertTrue(alert.waitForExistence(timeout: 5))
        alert.buttons["Cancel"].tap()
        XCTAssertFalse(app.staticTexts["capture.count"].exists)
        XCTAssertTrue(shutter.isEnabled)
    }

    func testRequiredQuestionsSurviveAnOfflineRelaunch() {
        launch()
        createEvent()
        app.buttons["event.edit"].tap()
        app.buttons["editEvent.fields"].tap()
        let label = app.textFields["fields.label"]
        XCTAssertTrue(label.waitForExistence(timeout: 5))
        label.tap()
        label.typeText("Product interest")
        let required = app.switches["fields.required"]
        required.coordinate(withNormalizedOffset: CGVector(dx: 0.9, dy: 0.5)).tap()
        XCTAssertEqual(required.value as? String, "1", "the field is required before it is created")
        app.buttons["fields.add"].tap()
        XCTAssertTrue(app.staticTexts["Product interest"].waitForExistence(timeout: 5))
        app.navigationBars.buttons.firstMatch.tap()
        app.buttons["Cancel"].tap()
        app.staticTexts["Event details"].tap()
        XCTAssertTrue(app.staticTexts["Product interest"].waitForExistence(timeout: 5))
        app.terminate()

        launch(["UITEST_EVENTS_OFFLINE": "1", "UITEST_KEEP_EVENTS_CACHE": "1"])
        let row = app.staticTexts["Reliability Show"]
        XCTAssertTrue(row.waitForExistence(timeout: 10))
        row.tap()
        app.buttons["event.capture"].tap()
        let name = app.textFields["capture.firstName"]
        XCTAssertTrue(name.waitForExistence(timeout: 5))
        name.tap()
        name.typeText("Ada")
        let save = app.buttons["capture.save"]
        XCTAssertFalse(save.isEnabled, "required questions must not disappear offline")
        let answer = app.textFields["custom.product_interest"]
        var scrolls = 0
        while !answer.isHittable, scrolls < 5 { app.swipeUp(); scrolls += 1 }
        XCTAssertTrue(answer.waitForExistence(timeout: 5))
        answer.tap()
        answer.typeText("Platform")
        XCTAssertTrue(save.isEnabled)
        save.tap()
        XCTAssertTrue(app.buttons["event.capture"].waitForExistence(timeout: 5))
    }
}
