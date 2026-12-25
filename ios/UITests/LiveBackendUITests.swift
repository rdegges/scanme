import XCTest

/// Opt-in acceptance test against a disposable HTTPS backend and a Dex test identity provider.
/// This deliberately does NOT enable UITEST/FakeAPI. Credentials arrive through the test
/// runner environment, never through source code. See docs/testing.md.
@MainActor
final class LiveBackendUITests: XCTestCase {
    func testRealSingleSignOnAndCapture() throws {
        let config = ProcessInfo.processInfo.environment
        guard config["SCANME_E2E_CONFIRM"] == "synthetic-data-only",
              let server = config["SCANME_E2E_URL"],
              let email = config["SCANME_E2E_EMAIL"],
              let password = config["SCANME_E2E_PASSWORD"] else {
            throw XCTSkip("Set SCANME_E2E_* and confirm synthetic-data-only for a disposable test deployment.")
        }
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launch()
        if app.buttons["events.accountMenu"].waitForExistence(timeout: 5) {
            app.buttons["events.accountMenu"].tap()
            app.buttons["Settings"].tap()
            let signOut = app.buttons["settings.signOut"]
            if !signOut.isHittableNow { app.swipeUp() }
            signOut.tap()
            app.buttons["settings.signOut.confirm"].firstMatch.tap()
        }
        XCTAssertTrue(app.buttons["signin.settings"].waitForExistence(timeout: 30), "Start signed out")
        app.buttons["signin.settings"].tap()
        let url = app.textFields["settings.serverURL"]
        XCTAssertTrue(url.waitForExistence(timeout: .screenTransition))
        if app.buttons["settings.serverURL.clear"].exists { app.buttons["settings.serverURL.clear"].tap() }
        url.tap()
        url.typeOnceFocused(server)
        XCTAssertEqual(url.value as? String, server)
        app.buttons["Save server URL"].tap()
        app.buttons["Done"].tap()
        XCTAssertTrue(app.buttons["signin.sso"].waitForExistence(timeout: 30))
        app.buttons["signin.sso"].tapWhenHittable()
        // iOS asks before the app opens the sign-in page. Springboard owns that alert. It can
        // appear late, and a tap while it still animates in is lost.
        let springboard = XCUIApplication(bundleIdentifier: "com.apple.springboard")
        springboard.alerts.buttons["Continue"].tapWhenHittable()
        XCTAssertTrue(springboard.alerts.firstMatch.waitForNonExistence(timeout: .screenTransition), "The sign-in alert is still up")
        let login = app.webViews.textFields.firstMatch
        if login.waitForExistence(timeout: 15) {
            login.tap()
            login.typeOnceFocused(email)
            let secret = app.webViews.secureTextFields.firstMatch
            XCTAssertTrue(secret.exists)
            secret.tap()
            secret.typeOnceFocused(password)
            secret.typeOnceFocused("\n")  // submit without tapping through the keyboard's accessory bar
        }
        XCTAssertTrue(app.navigationBars["Events"].waitForExistence(timeout: 40), "OIDC must return to the native app")
        let create = app.buttons["events.create"]
        if create.exists { create.tapWhenHittable() } else { app.buttons["events.empty.create"].tapWhenHittable() }
        let title = "Native QA " + String(UUID().uuidString.prefix(8))
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: .screenTransition))
        name.tap()
        name.typeOnceFocused(title)
        app.buttons["createEvent.submit"].tap()
        XCTAssertTrue(app.staticTexts[title].waitForExistence(timeout: 20))
        app.staticTexts[title].tapWhenHittable()
        app.buttons["event.capture"].tapWhenHittable()
        for (key, value) in [("firstName", "Native"), ("lastName", "Attendee"),
                             ("company", "Synthetic Team"), ("email", "native@example.com")] {
            let field = app.textFields["capture." + key]
            XCTAssertTrue(field.waitForExistence(timeout: .screenTransition))
            // A SwiftUI form may report an off-screen field as existing beneath its sticky
            // Save bar. Scroll it into the visible form before tapping (do not tap Save early).
            var scrolls = 0
            while field.frame.maxY >= app.buttons["capture.save"].frame.minY - 8, scrolls < 4 {
                app.coordinate(withNormalizedOffset: CGVector(dx: 0.8, dy: 0.43))
                    .press(forDuration: 0.05, thenDragTo: app.coordinate(withNormalizedOffset: CGVector(dx: 0.8, dy: 0.28)))
                scrolls += 1
            }
            field.tap()
            field.typeOnceFocused(value)
            // With the keyboard up, the next row can be missing from the tree. Hide it first.
            app.buttons["capture.keyboardDone"].tapWhenHittable()
            XCTAssertTrue(app.keyboards.firstMatch.waitForNonExistence(timeout: .screenTransition))
        }
        app.buttons["capture.save"].tap()
        XCTAssertTrue(app.buttons["event.scan"].waitForExistence(timeout: .screenTransition))
        app.buttons["event.scan"].tap()
        XCTAssertTrue(app.buttons["capture.shutter"].waitForExistence(timeout: 10))
        // The simulator's bundled sample still goes through REAL disk, HTTPS upload, queue,
        // Claude extraction, and polling. Only the unavailable physical camera is substituted.
        app.buttons["capture.shutter"].tap()
        // The count capsule ignores its children, so it is an Other element, not a StaticText.
        XCTAssertTrue(app.descendants(matching: .any)["capture.count"].firstMatch.waitForExistence(timeout: 10))
        app.buttons["capture.done"].tap()
        app.buttons["event.viewLeads"].tapWhenHittable()
        XCTAssertTrue(app.staticTexts["Native Attendee"].waitForExistence(timeout: 15))
        let screenshot = XCTAttachment(screenshot: app.screenshot())
        screenshot.name = "Real backend — native captures"
        screenshot.lifetime = .keepAlways
        add(screenshot)
        app.terminate()
        app.launch()
        XCTAssertTrue(app.navigationBars["Events"].waitForExistence(timeout: 30), "Session survives a real process restart")
        XCTAssertTrue(app.staticTexts[title].waitForExistence(timeout: 15), "Event persisted on the backend")
    }
}
