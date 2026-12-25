import UIKit
import XCTest

/// Edge cases of the manual-entry layout where Save sits below the form: the bottom
/// controls with the keyboard down, a tapped field the keyboard would cover (event questions,
/// which have no scroll anchor), and the short landscape screen.
@MainActor
final class ManualEntryEdgeUITests: XCTestCase {
    private var app: XCUIApplication!

    override func setUp() {
        continueAfterFailure = false
        XCUIDevice.shared.orientation = .portrait
    }

    override func tearDown() {
        XCUIDevice.shared.orientation = .portrait
    }

    /// With the keyboard dismissed the form reaches the bar, and the controls at its end (Notes,
    /// Hot lead, Opted in) scroll fully above Save. A tap on them toggles them; it never saves.
    func testBottomControlsStayAboveSaveWithKeyboardDown() {
        openCapture(event: "Edge Expo")
        let form = app.collectionViews.firstMatch
        let save = app.buttons["capture.save"]
        let first = app.textFields["capture.firstName"]
        first.tap()
        first.typeOnceFocused("Grace")
        app.buttons["capture.keyboardDone"].tapWhenHittable()
        XCTAssertTrue(app.keyboards.firstMatch.waitForNonExistence(timeout: .screenTransition))
        XCTAssertLessThanOrEqual(form.frame.maxY, save.frame.minY + 1, "Form runs under Save: \(form.frame) vs \(save.frame)")
        XCTAssertGreaterThan(form.frame.height, app.frame.height * 0.5, "Without the keyboard the form gets the screen")

        let optedIn = app.switches["Attendee opted in"]
        for _ in 0..<8 where !(optedIn.exists && optedIn.isHittableNow && optedIn.frame.maxY <= save.frame.minY) {
            dragForm(form, by: -form.frame.height * 0.5)
        }
        XCTAssertLessThanOrEqual(optedIn.frame.maxY, save.frame.minY, "Save covers the last control")
        optedIn.coordinate(withNormalizedOffset: CGVector(dx: 0.9, dy: 0.5)).tap()
        XCTAssertTrue(app.navigationBars["New lead"].exists, "Tapping Opted in saved the lead")
        XCTAssertTrue(optedIn.waitForValue("1"), "Opted in turns on")

        let hot = app.buttons["capture.hot"]
        XCTAssertLessThanOrEqual(hot.frame.maxY, save.frame.minY, "Save covers Hot lead")
        hot.tap()
        XCTAssertTrue(app.navigationBars["New lead"].exists, "Tapping Hot lead saved the lead")

        // Notes is the last text input; focusing it raises the keyboard over the form's end.
        let notes = app.descendants(matching: .any)["capture.notes"].firstMatch
        for _ in 0..<4 where !(notes.exists && notes.isHittableNow) { dragForm(form, by: 120) }
        notes.tap()
        XCTAssertTrue(app.keyboards.firstMatch.waitForExistence(timeout: .screenTransition))
        notes.typeOnceFocused("Wants a demo")
        XCTAssertTrue(app.navigationBars["New lead"].exists)
        XCTAssertTrue(form.frame.contains(CGPoint(x: notes.frame.midX, y: notes.frame.maxY - 4)),
                      "Focused Notes is off screen: \(notes.frame) vs \(form.frame)")
        XCTAssertLessThanOrEqual(notes.frame.maxY, save.frame.minY + 1, "Save covers Notes")
        XCTAssertLessThanOrEqual(form.frame.maxY, save.frame.minY + 1)
        shot("edge-notes-keyboard")

        save.tap()
        XCTAssertTrue(app.buttons["event.viewLeads"].waitForExistence(timeout: .screenTransition))
        app.buttons["event.viewLeads"].tap()
        XCTAssertTrue(app.staticTexts["Grace"].waitForExistence(timeout: .screenTransition))
        XCTAssertTrue(app.images["Hot lead"].waitForExistence(timeout: .screenTransition), "Saved lead lost its Hot flag")
        app.staticTexts["Grace"].tap()
        let savedNotes = app.descendants(matching: .any)["lead.notes"].firstMatch
        for _ in 0..<6 where !savedNotes.exists { app.swipeUp() }
        XCTAssertEqual(savedNotes.value as? String, "Wants a demo", "Saved lead lost its notes")
    }

    /// Event questions have no scroll anchor. A rep taps one near the bottom of the form; the
    /// keyboard then takes that space. The focused question must stay visible above Save.
    func testTappedEventQuestionStaysVisibleWhenKeyboardRises() {
        launch()
        createEvent("Question Expo")
        addTextQuestion("Budget", toEvent: "Question Expo")
        app.buttons["event.capture"].tapWhenHittable()
        let form = app.collectionViews.firstMatch
        let save = app.buttons["capture.save"]
        let first = app.textFields["capture.firstName"]
        XCTAssertTrue(first.waitForExistence(timeout: .screenTransition))
        first.tap()
        first.typeOnceFocused("Grace")
        app.buttons["capture.keyboardDone"].tapWhenHittable()
        XCTAssertTrue(app.keyboards.firstMatch.waitForNonExistence(timeout: .screenTransition))

        // Scroll until the question is the lowest visible row: it then sits where the keyboard
        // will rise, the case UIKit does not resolve on its own.
        let budget = app.textFields["custom.budget"]
        for _ in 0..<8 where !(budget.exists && budget.isHittableNow) { dragForm(form, by: -form.frame.height * 0.3) }
        XCTAssertTrue(budget.isHittableNow, "Could not reach the event question")
        for _ in 0..<8 where budget.frame.maxY < save.frame.minY - 140 { dragForm(form, by: 60) }
        XCTAssertGreaterThanOrEqual(budget.frame.maxY, save.frame.minY - 140,
                                    "Could not scroll the event question down to the keyboard's spot")
        XCTAssertLessThanOrEqual(budget.frame.maxY, save.frame.minY, "Save covers the event question before the tap")
        budget.tap()
        XCTAssertTrue(app.keyboards.firstMatch.waitForExistence(timeout: .screenTransition))
        XCTAssertTrue(app.navigationBars["New lead"].exists, "Tapping the question saved the lead")
        budget.typeOnceFocused("50000")
        XCTAssertEqual(budget.value as? String, "50000")
        // Give the keyboard and any scroll-to-focus time to settle before judging visibility.
        let visible = eventually { self.showsFirstLine(of: budget, in: form) }
        shot("edge-question-keyboard")
        XCTAssertTrue(visible, "Focused question is hidden: \(budget.frame) vs visible form \(form.frame)")
        XCTAssertLessThanOrEqual(budget.frame.maxY, save.frame.minY + 1, "Save covers the focused question")
    }

    /// Landscape iPhone with the keyboard up is the shortest the form gets. The focused field
    /// must still be visible and above Save, and Save must stay on screen.
    func testLandscapeKeyboardKeepsFocusedFieldVisible() {
        openCapture(event: "Landscape Expo")
        XCUIDevice.shared.orientation = .landscapeLeft
        let form = app.collectionViews.firstMatch
        let save = app.buttons["capture.save"]
        let first = app.textFields["capture.firstName"]
        first.tap()
        first.typeOnceFocused("Ada")
        XCTAssertTrue(app.keyboards.firstMatch.exists)
        let firstVisible = eventually { self.showsFirstLine(of: first, in: form) }
        shot("edge-landscape-first-keyboard")
        XCTAssertTrue(firstVisible, "Focused First name is hidden: \(first.frame) vs visible form \(form.frame)")
        let last = app.textFields["capture.lastName"]
        last.typeAfterMovingFocus(with: app.keyboards.buttons["next"], "Lovelace")
        XCTAssertEqual(last.value as? String, "Lovelace", "Next did not move focus to Last name")
        shot("edge-landscape-keyboard")
        XCTAssertTrue(save.isHittableNow, "Save is off screen in landscape")
        XCTAssertGreaterThanOrEqual(form.frame.height, last.frame.height, "No room for even one row: \(form.frame)")
        XCTAssertTrue(form.frame.contains(CGPoint(x: last.frame.midX, y: last.frame.midY)),
                      "Focused Last name is off screen: \(last.frame) vs \(form.frame)")
        XCTAssertFalse(save.frame.intersects(last.frame),
                       "Save covers Last name: \(save.frame) vs \(last.frame)")
    }

    // MARK: - Helpers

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

    private func addTextQuestion(_ label: String, toEvent title: String) {
        app.buttons["event.edit"].tap()
        let fields = app.buttons["editEvent.fields"]
        for _ in 0..<8 where !(fields.exists && fields.isHittableNow) { app.swipeUp() }
        fields.tap()
        let field = app.textFields["fields.label"]
        XCTAssertTrue(field.waitForExistence(timeout: .screenTransition))
        field.tap()
        field.typeOnceFocused(label)
        app.buttons["fields.add"].tap()
        XCTAssertTrue(app.staticTexts[label].waitForExistence(timeout: .screenTransition))
        app.navigationBars["Custom fields"].buttons.firstMatch.tap()
        XCTAssertTrue(app.navigationBars["Edit Event"].waitForExistence(timeout: .screenTransition))
        app.navigationBars["Edit Event"].buttons["Cancel"].tap()
        XCTAssertTrue(app.buttons["event.capture"].waitForExistence(timeout: .screenTransition))
    }

    /// Drag slowly in the form's right margin (a press on a field would select text instead).
    /// Negative `dy` scrolls the form toward its end. A downward drag starts inside the form's
    /// visible content, below the navigation bar, and never at the screen edge.
    private func dragForm(_ form: XCUIElement, by dy: CGFloat) {
        let frame = form.frame
        let y = dy < 0 ? frame.maxY - 12 : max(frame.minY, app.navigationBars.firstMatch.frame.maxY) + 24
        let start = app.coordinate(withNormalizedOffset: .zero).withOffset(CGVector(dx: frame.maxX - 6, dy: y))
        start.press(forDuration: 0.1, thenDragTo: start.withOffset(CGVector(dx: 0, dy: dy)),
                    withVelocity: .slow, thenHoldForDuration: 0.3)
    }

    /// The field's first text line lies inside the form's visible frame, so the rep can see what
    /// they type. (Bottom padding clipped by the bar is tolerated.)
    private func showsFirstLine(of field: XCUIElement, in form: XCUIElement) -> Bool {
        let f = field.frame
        let line = CGRect(x: f.minX, y: f.minY, width: f.width, height: min(f.height, 22))
        return form.frame.contains(line)
    }

    /// Polls `condition` (UI frames settle after keyboard and scroll animations).
    private func eventually(timeout: TimeInterval = 3, _ condition: () -> Bool) -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        repeat {
            if condition() { return true }
            RunLoop.current.run(until: Date().addingTimeInterval(0.25))
        } while Date() < deadline
        return condition()
    }

    private func shot(_ name: String) {
        let attachment = XCTAttachment(screenshot: app.screenshot())
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
    }
}
