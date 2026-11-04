import UIKit
import XCTest

/// A team read that fails is said, not hidden: the event screen, the lead list, and the stats each
/// show the same notice above what they already have, keep it (and its Retry) while reads keep
/// failing, and drop it when one succeeds. `UITEST_LIST_FAILS=<skip>:<fail>` drives `FakeAPI`.
@MainActor
final class RefreshFailedUITests: XCTestCase {
    private var app: XCUIApplication!

    override func setUp() {
        continueAfterFailure = false
    }

    private func launch(listFails: String, largestText: Bool = false) {
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        if largestText {
            app.launchArguments += ["-UIPreferredContentSizeCategoryName",
                                    UIContentSizeCategory.accessibilityExtraExtraExtraLarge.rawValue]
        }
        app.launchEnvironment["UITEST_TEAMMATE"] = "present"
        app.launchEnvironment["UITEST_LIST_FAILS"] = listFails
        app.launch()
    }

    private func openEvent(_ eventName: String) {
        let create = app.buttons["events.empty.create"]
        XCTAssertTrue(create.waitForExistence(timeout: 10))
        create.tap()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: 5))
        name.tap()
        name.typeOnceFocused(eventName)
        app.buttons["createEvent.submit"].tap()
        let row = app.staticTexts[eventName]
        XCTAssertTrue(row.waitForExistence(timeout: .screenTransition))
        row.tapWhenHittable()
    }

    private func notice(_ id: String) -> XCUIElement {
        app.descendants(matching: .any).matching(identifier: "\(id).refreshFailed").firstMatch
    }

    private func gone(_ element: XCUIElement, timeout: TimeInterval = 10) -> Bool {
        let expectation = XCTNSPredicateExpectation(predicate: NSPredicate(format: "exists == false"), object: element)
        return XCTWaiter().wait(for: [expectation], timeout: timeout) == .completed
    }

    /// Retry while the reads still fail keeps the notice and its Retry; a later Retry recovers.
    /// The fake fails three reads in a row, so one 12 s loop round landing between the steps on a
    /// slow runner still leaves the first Retry failing; recovery then takes one or two more taps.
    private func retryThroughOneFailureToRecovery(_ id: String) {
        let retry = app.buttons["\(id).refreshRetry"]
        XCTAssertTrue(retry.waitForExistence(timeout: 5))
        retry.tap()
        sleep(2)  // the failing read lands
        XCTAssertTrue(notice(id).exists, "still failing: the notice stays")
        XCTAssertTrue(retry.exists, "and Retry is still offered")
        for _ in 0..<3 where notice(id).exists {
            if retry.isHittable, retry.isEnabled { retry.tap() }
            _ = gone(notice(id), timeout: 3)
        }
        XCTAssertTrue(gone(notice(id)), "a read that succeeds removes the notice")
    }

    /// At the largest accessibility text size the message keeps the full width and Retry sits
    /// below it, on the event screen and on the lead list.
    func testNoticePutsRetryBelowTheMessageAtAccessibilitySizes() {
        launch(listFails: "0:100", largestText: true)
        openEvent("AX Notice")
        XCTAssertTrue(notice("event").waitForExistence(timeout: 10))
        assertRetryBelowMessage("event")
        shot("refresh-failed-notice-event-ax5")

        let leads = app.buttons["event.viewLeads"]
        for _ in 0..<6 where !leads.isHittable { app.swipeUp() }
        leads.tapWhenHittable()
        XCTAssertTrue(notice("leads").waitForExistence(timeout: 10))
        assertRetryBelowMessage("leads")
        shot("refresh-failed-notice-leads-ax5")
    }

    private func assertRetryBelowMessage(_ id: String) {
        let message = notice(id).staticTexts.matching(NSPredicate(format: "label BEGINSWITH %@", "Couldn't refresh")).firstMatch
        let retry = app.buttons["\(id).refreshRetry"]
        XCTAssertTrue(message.exists && retry.exists)
        XCTAssertGreaterThanOrEqual(retry.frame.minY, message.frame.maxY - 1, "Retry is below the message")
    }

    private func shot(_ name: String) {
        let shot = XCTAttachment(screenshot: app.screenshot())
        shot.name = name
        shot.lifetime = .keepAlways
        add(shot)
    }

    func testEventScreenSaysItsRefreshFailedAndRecovers() {
        launch(listFails: "0:3")
        openEvent("Patchy Event")
        XCTAssertTrue(notice("event").waitForExistence(timeout: 10), "read 1 failed")
        let shot = XCTAttachment(screenshot: app.screenshot())
        shot.name = "event-refresh-failed-notice"
        shot.lifetime = .keepAlways
        add(shot)
        retryThroughOneFailureToRecovery("event")
        let captured = app.descendants(matching: .any).matching(identifier: "event.count").firstMatch
        XCTAssertEqual(captured.label, "Captured: 1", "the recovered read brought the teammate's lead")
    }

    func testLeadListSaysItsRefreshFailedAndRecovers() {
        launch(listFails: "1:3")
        openEvent("Patchy List")
        let leads = app.buttons["event.viewLeads"]
        XCTAssertTrue(leads.waitForExistence(timeout: 5))
        XCTAssertFalse(notice("event").exists, "read 1, the event screen's, succeeded")
        leads.tap()
        XCTAssertTrue(notice("leads").waitForExistence(timeout: 10), "read 2, the list's, failed")
        XCTAssertTrue(app.staticTexts["Grace Hopper"].exists, "the cached row stays below the notice")
        retryThroughOneFailureToRecovery("leads")
    }

    func testStatsSayTheirRefreshFailedAndRecover() {
        launch(listFails: "1:3")
        openEvent("Patchy Stats")
        let stats = app.buttons["event.stats"]
        XCTAssertTrue(stats.waitForExistence(timeout: 5))
        stats.tapWhenHittable()
        XCTAssertTrue(app.descendants(matching: .any).matching(identifier: "leaderboard.myRank").firstMatch.waitForExistence(timeout: 10), "stats read 1 loaded")
        let scroll = app.scrollViews.firstMatch
        scroll.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.2))
            .press(forDuration: 0.1, thenDragTo: scroll.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.9)))
        XCTAssertTrue(notice("stats").waitForExistence(timeout: 10), "stats read 2, the pull to refresh, failed")
        XCTAssertTrue(app.descendants(matching: .any).matching(identifier: "leaderboard.myRank").firstMatch.exists, "the last numbers stay")
        retryThroughOneFailureToRecovery("stats")
    }
}
