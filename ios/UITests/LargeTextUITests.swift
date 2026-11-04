import UIKit
import XCTest

@MainActor
final class LargeTextUITests: XCTestCase {
    func testCaptureAtLargestAccessibilityTextSize() {
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        app.launchArguments += ["-UIPreferredContentSizeCategoryName", UIContentSizeCategory.accessibilityExtraExtraExtraLarge.rawValue]
        app.launch()
        XCTAssertTrue(app.buttons["events.empty.create"].waitForExistence(timeout: 10))
        shot(app, "large-text-events")
        app.buttons["events.empty.create"].tap()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: 5))
        name.tap()
        name.typeOnceFocused("Accessibility Expo")
        app.buttons["createEvent.submit"].tap()
        XCTAssertTrue(app.staticTexts["Accessibility Expo"].waitForExistence(timeout: .screenTransition))
        app.staticTexts["Accessibility Expo"].tapWhenHittable()
        XCTAssertTrue(app.buttons["event.capture"].waitForExistence(timeout: .screenTransition))
        shot(app, "large-text-event-detail")
        app.buttons["event.capture"].tap()
        let first = app.textFields["capture.firstName"]
        XCTAssertTrue(first.waitForExistence(timeout: 5))
        first.tap()
        first.typeOnceFocused("Ada Lovelace")
        XCTAssertTrue(app.buttons["capture.save"].isEnabled)
        shot(app, "large-text-manual-capture")
        app.buttons["capture.save"].tap()
        XCTAssertTrue(app.buttons["event.viewLeads"].waitForExistence(timeout: 5))
        app.buttons["event.viewLeads"].tap()
        XCTAssertTrue(app.staticTexts["Ada Lovelace"].waitForExistence(timeout: 5))
        shot(app, "large-text-leads")
        let filter = app.buttons["leads.filter"]
        XCTAssertTrue(filter.waitForExistence(timeout: 5), "large text uses a readable filter menu")
        filter.tap()
        app.buttons["Mine"].firstMatch.tap()
        XCTAssertTrue(app.staticTexts["Ada Lovelace"].waitForExistence(timeout: 5))
        app.staticTexts["Ada Lovelace"].tap()
        XCTAssertTrue(app.buttons["lead.save"].waitForExistence(timeout: 5))
        shot(app, "large-text-lead-detail")
        app.buttons["lead.save"].tap()
        app.navigationBars.buttons.firstMatch.tap()  // leads -> event
        let stats = app.buttons["event.stats"]
        for _ in 0..<8 where !stats.isHittable { app.swipeUp() }
        XCTAssertTrue(stats.isHittable)
        stats.tap()
        XCTAssertTrue(app.navigationBars["Stats"].waitForExistence(timeout: 5))
        XCTAssertTrue(app.descendants(matching: .any)["stats.myLeads"].waitForExistence(timeout: 5))
        shot(app, "large-text-stats")
        app.navigationBars.buttons.firstMatch.tap()
        app.buttons["event.scan"].tap()
        let shutter = app.buttons["capture.shutter"]
        XCTAssertTrue(shutter.waitForExistence(timeout: 5))
        XCTAssertTrue(shutter.isHittable)
        shutter.tap()
        let recent = app.buttons["capture.recent.review"].firstMatch
        XCTAssertTrue(recent.waitForExistence(timeout: 5))
        XCTAssertTrue(recent.isHittable)
        XCTAssertTrue(app.buttons["capture.done"].isHittable)
        shot(app, "large-text-scanner")
        app.buttons["capture.done"].tap()
    }

    private func shot(_ app: XCUIApplication, _ name: String) {
        let attachment = XCTAttachment(screenshot: app.screenshot())
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
    }
}
