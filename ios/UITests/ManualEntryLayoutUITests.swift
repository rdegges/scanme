import UIKit
import XCTest

/// The manual-entry form keeps its sticky Save action below the scrolling fields, so no input
/// ever sits under Save. With the keyboard up only a few rows fit; a tap meant for the next
/// field once landed on Save and closed a half-filled lead (iPhone 17 Pro / iOS 26.5, and
/// large text on iOS 27).
@MainActor
final class ManualEntryLayoutUITests: XCTestCase {
    private var app: XCUIApplication!

    override func setUp() {
        continueAfterFailure = false
    }

    func testSaveBarNeverCoversFieldsAtDefaultTextSize() {
        fillFormAboveSaveBar(textSize: nil, shotName: "manual-entry-default")
    }

    func testSaveBarNeverCoversFieldsAtLargeTextSize() {
        fillFormAboveSaveBar(textSize: .accessibilityExtraExtraExtraLarge, shotName: "manual-entry-large")
    }

    private func fillFormAboveSaveBar(textSize: UIContentSizeCategory?, shotName: String) {
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        if let textSize {
            app.launchArguments += ["-UIPreferredContentSizeCategoryName", textSize.rawValue]
        }
        app.launch()
        XCTAssertTrue(app.buttons["events.empty.create"].waitForExistence(timeout: 10))
        app.buttons["events.empty.create"].tap()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: 5))
        name.tap()
        name.typeOnceFocused("Layout Expo")
        app.buttons["createEvent.submit"].tap()
        XCTAssertTrue(app.staticTexts["Layout Expo"].waitForExistence(timeout: .screenTransition))
        app.staticTexts["Layout Expo"].tapWhenHittable()
        XCTAssertTrue(app.buttons["event.capture"].waitForExistence(timeout: .screenTransition))
        app.buttons["event.capture"].tap()

        let form = app.collectionViews.firstMatch
        let save = app.buttons["capture.save"]
        let first = app.textFields["capture.firstName"]
        XCTAssertTrue(first.waitForExistence(timeout: 5))
        first.tap()
        first.typeOnceFocused("Ada")
        app.textFields["capture.lastName"].typeAfterMovingFocus(with: app.keyboards.buttons["next"], "Lovelace")
        XCTAssertTrue(app.keyboards.element.exists)
        shot(shotName + "-keyboard")

        // Alternate taps (aimed at the field, as a rep would) with the keyboard's Next key, which
        // moves focus to a row that may not be on screen yet.
        for (key, value, byTap) in [("company", "Analytical Engines", true), ("jobTitle", "Mathematician", false),
                                    ("email", "ada@example.com", true), ("phone", "5550100", false)] {
            let field = app.textFields["capture." + key]
            if byTap {
                reveal(field, in: form)
                // XCUITest scrolls a field that the form clips into view first; it cannot tell
                // that a field is under the Save bar.
                field.tap()
                XCTAssertTrue(app.navigationBars["New lead"].exists && save.exists, "Tapping \(key) saved the lead")
                field.typeOnceFocused(value)
            } else {
                field.typeAfterMovingFocus(with: app.keyboards.buttons["next"], value)
            }
            XCTAssertTrue(field.waitForValue(value), "\(key) did not take the typed text")
            XCTAssertTrue(form.frame.contains(CGPoint(x: field.frame.midX, y: field.frame.midY)),
                          "Focused \(key) is off screen: \(field.frame) vs \(form.frame)")
            XCTAssertLessThanOrEqual(field.frame.maxY, save.frame.minY, "Save covers the focused \(key) field")
            // The scrolling form must end where Save begins, for every keyboard. Anything under
            // the bar could be a half-visible field whose tap lands on Save.
            XCTAssertLessThanOrEqual(form.frame.maxY, save.frame.minY + 1,
                                     "The form scrolls under the Save bar: \(form.frame) vs \(save.frame)")
        }
        shot(shotName + "-filled")

        save.tap()
        XCTAssertTrue(app.buttons["event.viewLeads"].waitForExistence(timeout: 5))
        app.buttons["event.viewLeads"].tap()
        XCTAssertTrue(app.staticTexts["Ada Lovelace"].waitForExistence(timeout: 5))
        app.staticTexts["Ada Lovelace"].tap()
        XCTAssertTrue(app.buttons["lead.save"].waitForExistence(timeout: 5))
        for (key, value) in [("company", "Analytical Engines"), ("jobTitle", "Mathematician"),
                             ("email", "ada@example.com")] {
            let saved = app.textFields["lead." + key]
            for _ in 0..<6 where !saved.exists { app.swipeUp() }
            XCTAssertEqual(saved.value as? String, value, "Saved lead lost \(key)")
        }
    }

    /// Scroll the form until a row it has not built yet exists. Drag slowly in the form's right
    /// margin: a press on a text field would select text instead of scrolling.
    private func reveal(_ field: XCUIElement, in form: XCUIElement) {
        for _ in 0..<8 where !field.exists {
            let visible = form.frame
            let start = app.coordinate(withNormalizedOffset: .zero)
                .withOffset(CGVector(dx: visible.maxX - 6, dy: visible.maxY - 12))
            start.press(forDuration: 0.1, thenDragTo: start.withOffset(CGVector(dx: 0, dy: -visible.height * 0.5)),
                        withVelocity: .slow, thenHoldForDuration: 0.3)
        }
        XCTAssertTrue(field.exists, "Could not scroll to \(field)")
    }

    private func shot(_ name: String) {
        let attachment = XCTAttachment(screenshot: app.screenshot())
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
    }
}
