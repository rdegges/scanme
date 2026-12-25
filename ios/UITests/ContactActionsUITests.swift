import UIKit
import XCTest

@MainActor
final class ContactActionsUITests: XCTestCase {
    private var app: XCUIApplication!

    override func setUp() { continueAfterFailure = false }

    func testEmailFallbackAndTwoFullWidthActions() {
        openContact()
        let email = app.buttons["lead.action.email"]
        let copy = app.buttons["lead.action.copy"]
        assertTargets(email, copy)
        XCTAssertEqual(email.frame.minY, copy.frame.minY, accuracy: 1)
        XCTAssertEqual(email.frame.width, copy.frame.width, accuracy: 1)
        let cardWidth = app.textFields["lead.firstName"].frame.width
        XCTAssertGreaterThan(email.frame.width + copy.frame.width + 12, cardWidth * 0.85,
                             "two actions must not occupy only two of three columns")
        // A wrapped Copy email label is taller than the neighboring one-line Email label.
        XCTAssertLessThanOrEqual(copy.staticTexts["Copy email"].frame.height,
                                email.staticTexts["Email"].frame.height + 1)
        shot("contact-actions-two-columns")

        // Exercise the real system URL-open failure on a simulator without a mail handler.
        email.tap()
        let alert = app.alerts["Couldn't open an email app"]
        XCTAssertTrue(alert.waitForExistence(timeout: .screenTransition))
        shot("contact-actions-email-unavailable")
        alert.buttons["Cancel"].firstMatch.tap()
        XCTAssertTrue(email.isHittable)
        email.tap()
        XCTAssertTrue(alert.waitForExistence(timeout: .screenTransition))
        alert.buttons["lead.action.failure.copy"].firstMatch.tap()
        XCTAssertTrue(copy.staticTexts["Copied"].waitForExistence(timeout: .screenTransition), "copy confirms")
        XCTAssertEqual(email.frame.minY, copy.frame.minY, accuracy: 1, "confirmation must not reflow the row")
        XCTAssertEqual(email.frame.width, copy.frame.width, accuracy: 1)
        XCTAssertTrue(app.buttons["lead.save"].exists, "a failed launch must leave the lead open")
    }

    func testLargestStandardTextKeepsLabelsWhole() {
        openContact(size: .extraExtraExtraLarge)
        let email = app.buttons["lead.action.email"]
        let copy = app.buttons["lead.action.copy"]
        assertTargets(email, copy)
        XCTAssertLessThanOrEqual(copy.staticTexts["Copy email"].frame.height,
                                email.staticTexts["Email"].frame.height + 1)
        shot("contact-actions-largest-standard-text")
    }

    func testAccessibilityTextStacksActionsAndKeepsFallbackReachable() {
        openContact(size: .accessibilityExtraExtraExtraLarge)
        let email = app.buttons["lead.action.email"]
        let copy = app.buttons["lead.action.copy"]
        XCTAssertTrue(copy.exists)
        XCTAssertEqual(email.frame.minX, copy.frame.minX, accuracy: 1)
        XCTAssertEqual(email.frame.width, copy.frame.width, accuracy: 1)
        XCTAssertGreaterThanOrEqual(copy.frame.minY, email.frame.maxY)
        reveal(email)
        XCTAssertGreaterThanOrEqual(email.frame.height, 44)
        shot("contact-actions-accessibility-text")
        email.tap()
        let alert = app.alerts["Couldn't open an email app"]
        XCTAssertTrue(alert.waitForExistence(timeout: .screenTransition))
        alert.buttons["lead.action.failure.copy"].firstMatch.tap()
        reveal(copy)
        XCTAssertTrue(copy.isHittable)
        shot("contact-actions-accessibility-copy")
    }

    func testThreeActionsAndUnavailablePhone() {
        openContact()
        let phone = app.textFields["lead.phone"]
        reveal(phone)
        phone.tap()
        phone.typeOnceFocused("+14155550100")
        app.buttons["lead.keyboardDone"].tapWhenHittable()
        app.buttons["lead.save"].tap()
        XCTAssertTrue(app.staticTexts["Grace Hopper"].waitForExistence(timeout: .screenTransition))
        app.staticTexts["Grace Hopper"].tap()
        let call = app.buttons["lead.action.call"]
        XCTAssertTrue(call.waitForExistence(timeout: .screenTransition))
        let email = app.buttons["lead.action.email"]
        let copy = app.buttons["lead.action.copy"]
        assertTargets(call, email)
        XCTAssertEqual(call.frame.minY, email.frame.minY, accuracy: 1)
        XCTAssertGreaterThanOrEqual(copy.frame.minY, call.frame.maxY)
        XCTAssertEqual(copy.frame.width, call.frame.width, accuracy: 1)
        shot("contact-actions-three-buttons")
        call.tap()
        let alert = app.alerts["Couldn't start a call"]
        XCTAssertTrue(alert.waitForExistence(timeout: .screenTransition))
        XCTAssertTrue(alert.buttons["Copy number"].firstMatch.exists)
        alert.buttons["Cancel"].firstMatch.tap()
        XCTAssertTrue(call.isHittable)
    }

    private func openContact(size: UIContentSizeCategory = .large) {
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        app.launchEnvironment["UITEST_TEAMMATE"] = "present"
        app.launchEnvironment["UITEST_COPY_CONFIRM_HOLD"] = "30"
        app.launchArguments += ["-UIPreferredContentSizeCategoryName", size.rawValue]
        app.launch()
        let create = app.buttons["events.empty.create"]
        XCTAssertTrue(create.waitForExistence(timeout: 10))
        create.tap()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: .screenTransition))
        name.tap()
        name.typeOnceFocused("Contact Actions QA")
        app.buttons["createEvent.submit"].tap()
        app.openCreatedEvent("Contact Actions QA")
        let leads = app.buttons["event.viewLeads"]
        XCTAssertTrue(leads.waitForExistence(timeout: .screenTransition))
        reveal(leads)
        leads.tap()
        let grace = app.staticTexts["Grace Hopper"]
        XCTAssertTrue(grace.waitForExistence(timeout: 10))
        grace.tap()
        XCTAssertTrue(app.buttons["lead.action.email"].waitForExistence(timeout: .screenTransition))
    }

    private func assertTargets(_ first: XCUIElement, _ second: XCUIElement) {
        for button in [first, second] {
            XCTAssertTrue(button.isHittable)
            XCTAssertGreaterThanOrEqual(button.frame.width, 44)
            XCTAssertGreaterThanOrEqual(button.frame.height, 44)
            XCTAssertGreaterThanOrEqual(button.frame.minX, app.frame.minX)
            XCTAssertLessThanOrEqual(button.frame.maxX, app.frame.maxX)
        }
    }

    private func reveal(_ element: XCUIElement) {
        for _ in 0..<10 where !element.isHittable { app.swipeUp() }
        XCTAssertTrue(element.isHittable)
    }

    private func shot(_ name: String) {
        let attachment = XCTAttachment(screenshot: app.screenshot())
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
    }
}
