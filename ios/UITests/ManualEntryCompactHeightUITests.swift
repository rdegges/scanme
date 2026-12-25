import UIKit
import XCTest

/// iPhone landscape (compact height) moves manual-entry Save from the bottom bar to the
/// navigation bar, and moves the required-answers message into the Details section footer.
/// These pin that move: one Save at a time, in the right place, with the same rule,
/// and the draft survives the rotation that swaps them.
@MainActor
final class ManualEntryCompactHeightUITests: XCTestCase {
    private var app: XCUIApplication!
    private let requiredMessage = "Answer required event questions to save."

    override func setUp() {
        continueAfterFailure = false
        XCUIDevice.shared.orientation = .portrait
    }

    override func tearDown() {
        XCUIDevice.shared.orientation = .portrait
    }

    /// The landscape flow end to end: Save starts disabled, enables on content, and a tap on it
    /// with the keyboard still up saves what was typed (no Done first).
    func testLandscapeNavigationBarSaveSavesWithKeyboardUp() {
        openCapture(event: "Compact Expo")
        XCUIDevice.shared.orientation = .landscapeLeft
        let save = app.buttons["capture.save"]
        XCTAssertTrue(app.navigationBars["New lead"].buttons["capture.save"].waitForExistence(timeout: .screenTransition),
                      "Landscape Save belongs in the navigation bar")
        assertSingleSave()
        XCTAssertFalse(save.isEnabled, "An empty lead must not be savable in landscape")

        let first = app.textFields["capture.firstName"]
        first.tap()
        first.typeOnceFocused("Ada")
        let last = app.textFields["capture.lastName"]
        last.typeAfterMovingFocus(with: app.keyboards.buttons["next"], "Lovelace")
        XCTAssertTrue(app.keyboards.firstMatch.exists, "The keyboard must still be up for this case")
        XCTAssertTrue(save.isEnabled, "Typed content must enable landscape Save")
        XCTAssertTrue(save.isHittableNow)
        shot("compact-save-enabled-keyboard")

        save.tap()
        XCTAssertTrue(app.buttons["event.viewLeads"].waitForExistence(timeout: .screenTransition), "Landscape Save did not close the form")
        app.buttons["event.viewLeads"].tap()
        XCTAssertTrue(app.staticTexts["Ada Lovelace"].waitForExistence(timeout: .screenTransition),
                      "Landscape Save lost the field that was focused when Save was tapped")
    }

    /// Rotating swaps the two Saves. At every step exactly one exists, it sits where the size
    /// class says, it keeps the enabled rule, and the draft is untouched.
    func testRotationSwapsSavePlacementAndKeepsDraft() {
        openCapture(event: "Rotate Expo")
        let save = app.buttons["capture.save"]
        let navSave = app.navigationBars["New lead"].buttons["capture.save"]
        let first = app.textFields["capture.firstName"]
        first.tap()
        first.typeOnceFocused("Grace")

        assertSingleSave()
        XCTAssertFalse(navSave.exists, "Portrait must not show Save in the navigation bar")
        XCTAssertEqual(save.label, "Save lead")
        XCTAssertTrue(save.isEnabled)

        XCUIDevice.shared.orientation = .landscapeLeft
        XCTAssertTrue(navSave.waitForExistence(timeout: .screenTransition), "Landscape Save belongs in the navigation bar")
        assertSingleSave()
        XCTAssertTrue(save.isEnabled, "Rotation must not change the enabled rule")
        XCTAssertEqual(first.value as? String, "Grace", "Rotation lost the draft")

        XCUIDevice.shared.orientation = .portrait
        XCTAssertTrue(navSave.waitForNonExistence(timeout: .screenTransition), "Back in portrait, Save leaves the navigation bar")
        assertSingleSave()
        XCTAssertEqual(save.label, "Save lead")
        XCTAssertTrue(save.isEnabled)
        XCTAssertEqual(first.value as? String, "Grace", "Rotating back lost the draft")

        save.tap()
        XCTAssertTrue(app.buttons["event.viewLeads"].waitForExistence(timeout: .screenTransition))
        app.buttons["event.viewLeads"].tap()
        XCTAssertTrue(app.staticTexts["Grace"].waitForExistence(timeout: .screenTransition))
    }

    /// A required event question blocks Save. Portrait says why under the bar; landscape has no
    /// bar, so the Details footer says it instead. The message shows once, never twice, and goes
    /// away with Save's block once the question is answered in landscape.
    func testRequiredAnswerMessageFollowsSaveIntoCompactHeight() {
        launch()
        createEvent("Required Expo")
        addRequiredQuestion("Budget")
        app.buttons["event.capture"].tapWhenHittable()
        let save = app.buttons["capture.save"]
        let message = app.staticTexts.matching(NSPredicate(format: "label == %@", requiredMessage))
        let first = app.textFields["capture.firstName"]
        XCTAssertTrue(first.waitForExistence(timeout: .screenTransition))
        first.tap()
        first.typeOnceFocused("Ada")
        app.buttons["capture.keyboardDone"].tapWhenHittable()
        XCTAssertTrue(app.keyboards.firstMatch.waitForNonExistence(timeout: .screenTransition))

        XCTAssertFalse(save.isEnabled, "A missing required answer must block portrait Save")
        XCTAssertEqual(message.count, 1, "Portrait shows the required message once, in the Save bar")

        XCUIDevice.shared.orientation = .landscapeLeft
        XCTAssertTrue(app.navigationBars["New lead"].buttons["capture.save"].waitForExistence(timeout: .screenTransition))
        XCTAssertFalse(save.isEnabled, "A missing required answer must block landscape Save")
        let form = app.collectionViews.firstMatch
        let budget = app.textFields["custom.budget"]
        // Keyboard is down, so an element swipe scrolls the form (a coordinate drag does not
        // map reliably once the device is rotated).
        for _ in 0..<10 where !(message.firstMatch.exists && message.firstMatch.isHittableNow && budget.isHittableNow) {
            form.swipeUp(velocity: .slow)
        }
        XCTAssertEqual(message.count, 1, "Landscape shows the required message once, in the Details footer")
        XCTAssertTrue(message.firstMatch.isHittableNow, "The landscape required message is off screen")
        XCTAssertGreaterThan(message.firstMatch.frame.minY, budget.frame.minY,
                             "The message belongs under the event questions")
        shot("compact-required-footer")

        budget.tap()
        budget.typeOnceFocused("50000")
        app.buttons["capture.keyboardDone"].tapWhenHittable()
        XCTAssertTrue(app.keyboards.firstMatch.waitForNonExistence(timeout: .screenTransition))
        XCTAssertTrue(message.firstMatch.waitForNonExistence(timeout: .screenTransition), "The message must go once the question is answered")
        XCTAssertTrue(save.isEnabled, "Answering the question must enable landscape Save")

        XCUIDevice.shared.orientation = .portrait
        XCTAssertTrue(app.navigationBars["New lead"].buttons["capture.save"].waitForNonExistence(timeout: .screenTransition))
        XCTAssertEqual(message.count, 0, "Portrait must not bring back the answered message")
        XCTAssertTrue(save.isEnabled)
        save.tap()
        XCTAssertTrue(app.buttons["event.viewLeads"].waitForExistence(timeout: .screenTransition))
    }

    // MARK: - Helpers

    /// Two `capture.save` buttons would let a test (or VoiceOver user) reach the wrong one.
    private func assertSingleSave(file: StaticString = #filePath, line: UInt = #line) {
        let all = app.buttons.matching(identifier: "capture.save")
        XCTAssertEqual(all.count, 1, "Exactly one Save must exist", file: file, line: line)
    }

    private func launch() {
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        app.launch()
    }

    private func openCapture(event: String) {
        launch()
        createEvent(event)
        app.buttons["event.capture"].tapWhenHittable()
        XCTAssertTrue(app.textFields["capture.firstName"].waitForExistence(timeout: .screenTransition))
    }

    private func createEvent(_ title: String) {
        XCTAssertTrue(app.buttons["events.empty.create"].waitForExistence(timeout: 10))
        app.buttons["events.empty.create"].tap()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: .screenTransition))
        name.tap()
        name.typeOnceFocused(title)
        app.buttons["createEvent.submit"].tap()
        app.openCreatedEvent(title)
        XCTAssertTrue(app.buttons["event.capture"].waitForExistence(timeout: .screenTransition))
    }

    private func addRequiredQuestion(_ label: String) {
        app.buttons["event.edit"].tap()
        let fields = app.buttons["editEvent.fields"]
        for _ in 0..<8 where !(fields.exists && fields.isHittableNow) { app.swipeUp() }
        fields.tap()
        let field = app.textFields["fields.label"]
        XCTAssertTrue(field.waitForExistence(timeout: .screenTransition))
        field.tap()
        field.typeOnceFocused(label + "\n")
        XCTAssertTrue(app.keyboards.firstMatch.waitForNonExistence(timeout: .screenTransition))
        let required = app.switches["fields.required"]
        XCTAssertTrue(required.waitUntilHittable())
        required.coordinate(withNormalizedOffset: CGVector(dx: 0.9, dy: 0.5)).tap()
        // The switch's value follows the tap a moment later on a slow runner.
        XCTAssertTrue(required.waitUntil("exists == true AND value == '1'", "turn on", file: #filePath, line: #line))
        app.buttons["fields.add"].tap()
        XCTAssertTrue(app.staticTexts[label].waitForExistence(timeout: .screenTransition))
        app.navigationBars["Custom fields"].buttons.firstMatch.tap()
        XCTAssertTrue(app.navigationBars["Edit Event"].waitForExistence(timeout: .screenTransition))
        app.navigationBars["Edit Event"].buttons["Cancel"].tap()
        XCTAssertTrue(app.buttons["event.capture"].waitForExistence(timeout: .screenTransition))
    }

    private func shot(_ name: String) {
        let attachment = XCTAttachment(screenshot: app.screenshot())
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
    }
}
