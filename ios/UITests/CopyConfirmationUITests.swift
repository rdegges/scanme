import XCTest

/// The "Copied" confirmation and its UI-test hold seam (UITEST_COPY_CONFIRM_HOLD). Other UI
/// tests set a long hold so a slow runner can see the confirmation; these tests prove the seam
/// is honored, that the hold still ends, and that without the seam the confirmation reverts.
@MainActor
final class CopyConfirmationUITests: XCTestCase {
    private var app: XCUIApplication!

    override func setUp() {
        continueAfterFailure = false
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        app.launchEnvironment["UITEST_TEAMMATE"] = "present"
    }

    /// Opens Grace Hopper's lead (email, no phone) and returns its copy button.
    private func openCopyButton() -> XCUIElement {
        app.launch()
        let create = app.buttons["events.empty.create"]
        XCTAssertTrue(create.waitForExistence(timeout: 10))
        create.tap()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: 5))
        name.tap()
        name.typeOnceFocused("Copy Show")
        app.buttons["createEvent.submit"].tap()
        let row = app.staticTexts["Copy Show"]
        XCTAssertTrue(row.waitForExistence(timeout: .screenTransition))
        row.tapWhenHittable()
        let viewLeads = app.buttons["event.viewLeads"]
        XCTAssertTrue(viewLeads.waitForExistence(timeout: 5))
        viewLeads.tap()
        let grace = app.staticTexts["Grace Hopper"]
        XCTAssertTrue(grace.waitForExistence(timeout: 10))
        grace.tap()
        let copy = app.buttons["lead.action.copy"]
        XCTAssertTrue(copy.waitForExistence(timeout: 5), "copy action")
        // Guards the other tests' `staticTexts["Copied"]` waits against passing before any tap.
        XCTAssertFalse(copy.staticTexts["Copied"].exists, "no confirmation before a copy")
        XCTAssertTrue(copy.staticTexts["Copy email"].exists)
        return copy
    }

    func testHoldSeamKeepsCopiedPastTheReleaseDelayAndThenReverts() {
        // 10 s: well past the release 1.5 s even after a slow runner's polling lag, and short
        // enough to watch it end.
        app.launchEnvironment["UITEST_COPY_CONFIRM_HOLD"] = "10"
        let copy = openCopyButton()
        copy.tap()
        let copied = copy.staticTexts["Copied"]
        XCTAssertTrue(copied.waitForExistence(timeout: 5), "copy confirms")
        Thread.sleep(forTimeInterval: 2.5)
        XCTAssertTrue(copied.exists, "the hold seam must keep \"Copied\" up past the release 1.5 s")
        XCTAssertTrue(copied.waitForNonExistence(timeout: 30), "a held confirmation must still end")
        XCTAssertTrue(copy.staticTexts["Copy email"].exists, "the button reverts to its title")
    }

    func testWithoutTheHoldSeamCopiedReverts() {
        // No UITEST_COPY_CONFIRM_HOLD: the release delay applies. Its exact 1.5 s is not
        // asserted (a slow runner can miss it); the confirmation must not stick.
        let copy = openCopyButton()
        copy.tap()
        XCTAssertTrue(copy.staticTexts["Copied"].waitForNonExistence(timeout: 10),
                      "without the seam the confirmation reverts on the release delay")
        XCTAssertTrue(copy.staticTexts["Copy email"].exists, "the button reverts to its title")
    }

    func testUnparseableHoldFallsBackToTheReleaseDelay() {
        app.launchEnvironment["UITEST_COPY_CONFIRM_HOLD"] = "soon"
        let copy = openCopyButton()
        copy.tap()
        XCTAssertTrue(copy.staticTexts["Copied"].waitForNonExistence(timeout: 10),
                      "an unparseable hold must not keep the confirmation up")
    }
}
