import XCTest

/// Marketers use personal phones, so the team's data lives on the device only while the rep is
/// signed in. Sign-out says what it removes, a deactivated account wipes, a plain expiry does not,
/// a different account starts from an empty device, and the events home works offline.
@MainActor
final class LocalDataUITests: XCTestCase {
    private var app: XCUIApplication!

    override func setUp() {
        continueAfterFailure = false
    }

    private func launch(_ env: [String: String] = [:]) {
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        app.launchEnvironment["UITEST_AUTH_METHODS"] = "otp,dev"
        for (k, v) in env { app.launchEnvironment[k] = v }
        app.launch()
    }

    private func createEvent(_ name: String) {
        let create = app.buttons["events.empty.create"].exists ? app.buttons["events.empty.create"] : app.buttons["events.create"]
        XCTAssertTrue(create.waitForExistence(timeout: 10))
        create.tap()
        let field = app.textFields["createEvent.name"]
        XCTAssertTrue(field.waitForExistence(timeout: .screenTransition))
        field.tap()
        field.typeOnceFocused(name)
        app.buttons["createEvent.submit"].tap()
        app.openCreatedEvent(name)
        XCTAssertTrue(app.buttons["event.capture"].waitForExistence(timeout: .screenTransition))
    }

    /// From event detail: capture one manual lead and come back. With an auth fault armed, the
    /// first call after the ingest fails and signs out, so it never settles there. The event
    /// screen's fetch and pull on return can both reach the server before the ingest does; if no
    /// sign-in screen shows up, open Leads, whose pull comes after it.
    private func captureLead(named first: String, returnsToEvent: Bool = true) {
        app.buttons["event.capture"].tap()
        let field = app.textFields["capture.firstName"]
        XCTAssertTrue(field.waitForExistence(timeout: .screenTransition))
        field.tap()
        field.typeOnceFocused(first)
        let save = app.buttons["capture.save"]
        XCTAssertTrue(save.waitForExistence(timeout: .screenTransition))
        save.tap()
        guard returnsToEvent else {
            guard !app.staticTexts["signin.notice"].waitForExistence(timeout: 3) else { return }
            let leads = app.buttons["event.viewLeads"]
            if leads.waitForExistence(timeout: 5), leads.isHittableNow { leads.tap() }
            return
        }
        XCTAssertTrue(app.buttons["event.capture"].waitForExistence(timeout: .screenTransition), "back on event detail")
    }

    private func openSettings() {
        let events = app.navigationBars["Events"]
        if app.navigationBars.buttons.firstMatch.exists, !events.exists {
            app.navigationBars.buttons.firstMatch.tapWhenHittable()  // back to Events
        }
        // Wait for the Events screen itself, not just its menu: after the pop, the menu can be
        // in the tree before the screen has finished transitioning, and a tap then misses.
        XCTAssertTrue(events.waitForExistence(timeout: .screenTransition), "back on the Events screen")
        let menu = app.buttons["events.accountMenu"]
        XCTAssertTrue(menu.waitForExistence(timeout: .screenTransition), "account menu")
        menu.tapWhenHittable()
        let settings = app.buttons["Settings"]
        XCTAssertTrue(settings.waitForExistence(timeout: .screenTransition))
        settings.tapWhenHittable()
        XCTAssertTrue(app.navigationBars["Settings"].waitForExistence(timeout: .screenTransition))
    }

    private func deviceLeadsLabel() -> String {
        let row = app.staticTexts["settings.deviceLeads"]
        XCTAssertTrue(row.waitForExistence(timeout: .screenTransition))
        return row.label + " " + (row.value as? String ?? "")
    }

    private func devSignIn() {
        let email = app.textFields["signin.email"]
        XCTAssertTrue(email.waitForExistence(timeout: 10), "sign-in screen")
        email.tap()
        email.typeOnceFocused("rep@example.com")
        app.buttons["signin.dev"].tap()
        XCTAssertTrue(app.navigationBars["Events"].waitForExistence(timeout: 10))
    }

    func testSignOutNamesTheUnsyncedLeadsAndRemovesThem() {
        launch(["UITEST_INGEST_FAILS": "1"])
        createEvent("Wipe Show")
        captureLead(named: "Ada")
        captureLead(named: "Grace")
        openSettings()
        XCTAssertTrue(deviceLeadsLabel().contains("2 (2 unsynced)"), "two unsynced leads on the device")
        let signOut = app.buttons["settings.signOut"]
        var scrolls = 0
        while !signOut.exists, scrolls < 4 { app.swipeUp(); scrolls += 1 }
        XCTAssertTrue(signOut.waitForExistence(timeout: .screenTransition), "sign-out button (below the fold in Settings)")
        signOut.tap()
        let warning = app.staticTexts.containing(NSPredicate(format: "label CONTAINS %@", "2 unsynced leads will be lost")).firstMatch
        XCTAssertTrue(warning.waitForExistence(timeout: .screenTransition), "the confirmation names what is lost")
        // The dialog exposes its destructive action twice (sheet + accessibility mirror); tap one.
        app.buttons["settings.signOut.confirm"].firstMatch.tap()
        devSignIn()
        openSettings()
        XCTAssertTrue(deviceLeadsLabel().contains("0 (0 unsynced)"), "the device is empty after sign-out")
    }

    func testDeactivatedAccountIsWipedAndToldWhy() {
        launch(["UITEST_AUTH_FAULT": "disabled"])
        createEvent("Gone Show")
        captureLead(named: "Ada", returnsToEvent: false)  // ingest succeeds, then every call 401s with account_disabled
        let notice = app.staticTexts["signin.notice"]
        XCTAssertTrue(notice.waitForExistence(timeout: 10), "back at sign-in with an explanation")
        XCTAssertTrue(notice.label.contains("deactivated"), notice.label)
        devSignIn()
        openSettings()
        XCTAssertTrue(deviceLeadsLabel().contains("0 (0 unsynced)"), "a deactivated account's data is gone")
    }

    func testExpiredSessionKeepsTheDeviceData() {
        launch(["UITEST_AUTH_FAULT": "expired"])
        createEvent("Expiry Show")
        captureLead(named: "Ada", returnsToEvent: false)
        let notice = app.staticTexts["signin.notice"]
        XCTAssertTrue(notice.waitForExistence(timeout: 10), "back at sign-in")
        XCTAssertTrue(notice.label.contains("expired"), notice.label)
        devSignIn()
        openSettings()
        XCTAssertTrue(deviceLeadsLabel().contains("1 (0 unsynced)"), "an expiry loses nothing: \(deviceLeadsLabel())")
    }

    func testAnotherAccountSigningInStartsFromAnEmptyDevice() {
        launch(["UITEST_AUTH_FAULT": "expired", "UITEST_OTHER_USER": "1"])
        createEvent("Handover Show")
        captureLead(named: "Ada", returnsToEvent: false)
        XCTAssertTrue(app.staticTexts["signin.notice"].waitForExistence(timeout: 10))
        devSignIn()  // a different account this time
        openSettings()
        XCTAssertTrue(deviceLeadsLabel().contains("0 (0 unsynced)"), "the previous account's leads do not carry over")
    }

    func testOfflineLaunchShowsTheSavedEvents() {
        launch()
        createEvent("Cached Show")
        app.terminate()
        launch(["UITEST_EVENTS_OFFLINE": "1", "UITEST_KEEP_EVENTS_CACHE": "1"])
        XCTAssertTrue(app.staticTexts["Cached Show"].waitForExistence(timeout: 10), "the saved list renders offline")
        XCTAssertTrue(app.staticTexts["events.cached"].exists || app.otherElements["events.cached"].exists, "and says it is the saved copy")
    }
}
