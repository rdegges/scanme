import XCTest

/// The sign-in screen renders from the server's auth config (`FakeAPI.authConfig`, driven by
/// `UITEST_AUTH_METHODS`), and the developer sign-in completes the flow with no backend.
@MainActor
final class SignInUITests: XCTestCase {
    private var app: XCUIApplication!

    override func setUp() {
        continueAfterFailure = false
    }

    private func launchSignedOut(methods: String) {
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        app.launchEnvironment["UITEST_SIGNED_OUT"] = "1"
        app.launchEnvironment["UITEST_AUTH_METHODS"] = methods
        app.launch()
    }

    func testAllMethodsRenderFromConfig() {
        launchSignedOut(methods: "otp,oidc,dev")
        XCTAssertTrue(app.buttons["signin.sso"].waitForExistence(timeout: 10), "SSO button from oidc config")
        XCTAssertTrue(app.buttons["signin.sendCode"].exists, "email code button from email_otp")
        XCTAssertTrue(app.buttons["signin.dev"].exists, "developer sign-in from dev_bypass")
        XCTAssertTrue(app.buttons["signin.privacy"].exists, "privacy policy link from config")
        XCTAssertEqual(app.staticTexts["signin.org"].label, "QA Org")
    }

    func testEmailOnlyConfigHidesTheOthers() {
        launchSignedOut(methods: "otp")
        XCTAssertTrue(app.buttons["signin.sendCode"].waitForExistence(timeout: 10))
        XCTAssertFalse(app.buttons["signin.sso"].exists, "no SSO button without oidc config")
        XCTAssertFalse(app.buttons["signin.dev"].exists, "no developer sign-in unless the server offers it")
    }

    func testUnreachableServerOffersRetryAndSettings() {
        launchSignedOut(methods: "")
        XCTAssertTrue(app.staticTexts["signin.unreachable"].waitForExistence(timeout: 10), "unreachable card")
        XCTAssertTrue(app.buttons["signin.retry"].exists)
        XCTAssertTrue(app.buttons["signin.settings"].exists, "settings gear stays reachable pre-auth")
        XCTAssertFalse(app.buttons["signin.sendCode"].exists, "no sign-in controls without config")
    }

    func testBuildWithoutABakedServerAsksForOne() {
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        app.launchEnvironment["UITEST_SIGNED_OUT"] = "1"
        app.launchEnvironment["UITEST_NO_SERVER"] = "1"
        app.launch()
        XCTAssertTrue(app.staticTexts["signin.needsServer"].waitForExistence(timeout: 10), "first-run server prompt")
        XCTAssertTrue(app.buttons["signin.chooseServer"].exists)
        XCTAssertFalse(app.buttons["signin.sendCode"].exists, "no sign-in controls before a server is chosen")
        app.buttons["signin.chooseServer"].tap()
        XCTAssertTrue(app.textFields["settings.serverURL"].waitForExistence(timeout: .screenTransition), "opens Settings")
    }

    func testDeveloperSignInLandsOnEvents() {
        launchSignedOut(methods: "otp,dev")
        let email = app.textFields["signin.email"]
        XCTAssertTrue(email.waitForExistence(timeout: 10))
        email.tap()
        email.typeOnceFocused("rep@example.com")
        let dev = app.buttons["signin.dev"]
        XCTAssertTrue(dev.isEnabled, "developer sign-in enables once a valid email is typed")
        dev.tap()
        let reached = app.navigationBars["Events"].waitForExistence(timeout: 10)
        if !reached {
            let texts = app.staticTexts.allElementsBoundByIndex.prefix(12).map(\.label)
            let buttons = app.buttons.allElementsBoundByIndex.prefix(12).map(\.identifier)
            XCTFail("dev sign-in did not reach Events. texts=\(texts) buttons=\(buttons)")
        }
    }
}
