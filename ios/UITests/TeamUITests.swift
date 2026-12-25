import XCTest

/// Settings > Team: the owner promotes, demotes, deactivates, and hands ownership over; a member
/// has no Team screen at all.
@MainActor
final class TeamUITests: XCTestCase {
    private var app: XCUIApplication!

    override func setUp() {
        continueAfterFailure = false
    }

    private func launch(role: String? = nil) {
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        if let role { app.launchEnvironment["UITEST_ROLE"] = role }
        app.launch()
    }

    private func openSettings() {
        let menu = app.buttons["events.accountMenu"]
        XCTAssertTrue(menu.waitForExistence(timeout: 10))
        menu.tap()
        let settings = app.buttons["Settings"]
        XCTAssertTrue(settings.waitForExistence(timeout: .screenTransition))
        settings.tap()
        XCTAssertTrue(app.navigationBars["Settings"].waitForExistence(timeout: .screenTransition))
    }

    private func role(of email: String) -> String {
        let badge = app.staticTexts["team.role.\(email)"]
        XCTAssertTrue(badge.waitForExistence(timeout: .screenTransition), "role badge for \(email)")
        return badge.label
    }

    private func act(on email: String, _ action: String, confirm: Bool = false) {
        app.buttons["team.member.\(email)"].firstMatch.tap()
        // Dialog buttons appear twice in the hierarchy (sheet + accessibility mirror); tap one.
        let button = app.buttons["team.action.\(action)"].firstMatch
        XCTAssertTrue(button.waitForExistence(timeout: .screenTransition), "action \(action) offered")
        button.tap()
        if confirm {
            // The second step is an alert whose button carries the action's title.
            let title = action == "deactivate" ? "Deactivate" : "Transfer ownership"
            let confirmButton = app.alerts.buttons[title].firstMatch
            XCTAssertTrue(confirmButton.waitForExistence(timeout: .screenTransition), "second confirmation")
            confirmButton.tap()
        }
    }

    func testOwnerPromotesDemotesDeactivatesAndTransfers() {
        launch()
        openSettings()
        let team = app.buttons["settings.team"]
        XCTAssertTrue(team.waitForExistence(timeout: .screenTransition), "owners see Team")
        team.tap()
        XCTAssertEqual(role(of: "alan@scanme.app"), "Member")

        act(on: "alan@scanme.app", "makeAdmin")
        XCTAssertTrue(app.staticTexts["team.role.alan@scanme.app"].waitForExistence(timeout: .screenTransition))
        XCTAssertEqual(role(of: "alan@scanme.app"), "Admin", "promoted")

        act(on: "alan@scanme.app", "makeMember")
        XCTAssertEqual(role(of: "alan@scanme.app"), "Member", "demoted")

        act(on: "grace@scanme.app", "deactivate", confirm: true)
        XCTAssertTrue(app.staticTexts["Deactivated"].waitForExistence(timeout: .screenTransition), "moves to the Deactivated section")
        app.buttons["team.member.grace@scanme.app"].firstMatch.tap()
        XCTAssertTrue(app.buttons["team.action.reactivate"].firstMatch.waitForExistence(timeout: .screenTransition), "only reactivate is offered")
        XCTAssertFalse(app.buttons["team.action.deactivate"].exists)
        app.buttons["team.action.reactivate"].firstMatch.tap()

        act(on: "alan@scanme.app", "transferOwnership", confirm: true)
        XCTAssertEqual(role(of: "alan@scanme.app"), "Owner", "ownership moved")
        XCTAssertEqual(role(of: "qa@scanme.app"), "Admin", "the previous owner keeps admin rights")
        // An admin cannot touch the owner: the row is plain text now, not a button.
        XCTAssertFalse(app.buttons["team.member.alan@scanme.app"].exists, "the owner's row offers no actions to an admin")
        app.navigationBars.buttons.firstMatch.tap()
        let myRole = app.staticTexts["settings.role"]
        XCTAssertTrue(myRole.waitForExistence(timeout: .screenTransition))
        XCTAssertTrue(myRole.label.contains("Admin") || (myRole.value as? String)?.contains("Admin") == true, "Settings reflects the new role")
    }

    func testMemberHasNoTeamScreen() {
        launch(role: "member")
        openSettings()
        XCTAssertFalse(app.buttons["settings.team"].exists, "members do not manage the team")
    }
}
