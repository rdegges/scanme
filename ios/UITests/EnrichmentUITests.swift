import XCTest

/// The server's email lookup reaches an open lead screen through the lead sync, with no manual
/// refresh. FakeAPI seeds a teammate's lead without an email and runs the lookup on it.
@MainActor
final class EnrichmentUITests: XCTestCase {
    private var app: XCUIApplication!

    override func setUp() {
        continueAfterFailure = false
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        app.launchEnvironment["UITEST_TEAMMATE"] = "present"
    }

    private func launch(enrichment: String, delay: Int) {
        app.launchEnvironment["UITEST_ENRICHMENT"] = enrichment
        app.launchEnvironment["UITEST_ENRICHMENT_DELAY"] = "\(delay)"
        app.launch()
    }

    private func openGrace() {
        let create = app.buttons["events.empty.create"]
        XCTAssertTrue(create.waitForExistence(timeout: 10))
        create.tap()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: 5))
        name.tap()
        name.typeOnceFocused("Lookup Show")
        app.buttons["createEvent.submit"].tap()
        let row = app.staticTexts["Lookup Show"]
        XCTAssertTrue(row.waitForExistence(timeout: 5))
        row.tapWhenHittable()
        let viewLeads = app.buttons["event.viewLeads"]
        XCTAssertTrue(viewLeads.waitForExistence(timeout: 5))
        viewLeads.tap()
        let grace = app.staticTexts["Grace Hopper"]
        XCTAssertTrue(grace.waitForExistence(timeout: 10))
        grace.tap()
        XCTAssertTrue(app.buttons["lead.save"].waitForExistence(timeout: 5))
    }

    /// The lookup section sits below the contact fields; bring it on screen.
    private func lookupTitle() -> XCUIElement {
        let title = app.staticTexts["lead.enrichment.title"]
        var swipes = 0
        while !title.exists, swipes < 4 { app.swipeUp(); swipes += 1 }
        XCTAssertTrue(title.waitForExistence(timeout: 5), "the lookup section shows")
        return title
    }

    private func waitForLabel(_ element: XCUIElement, _ label: String, timeout: TimeInterval) -> Bool {
        let match = NSPredicate(format: "label == %@", label)
        return XCTWaiter().wait(for: [XCTNSPredicateExpectation(predicate: match, object: element)], timeout: timeout)
            == .completed
    }

    func testWrittenEmailAppearsInTheOpenLeadScreen() {
        launch(enrichment: "written", delay: 12)
        openGrace()
        let email = app.textFields["lead.email"]
        XCTAssertTrue(email.waitForExistence(timeout: 5))
        XCTAssertEqual(email.value as? String ?? "", "Add email address", "no email before the lookup lands")

        let title = lookupTitle()
        XCTAssertEqual(title.label, "Looking up a work email", "the lookup shows as running")
        XCTAssertTrue(waitForLabel(title, "Found by Sumble and Claude, 93 percent confidence", timeout: 40),
                      "the result lands with no refresh; got \(title.label)")
        XCTAssertEqual(app.staticTexts["lead.enrichment.email"].label, "grace.hopper@usnavy.example")
        XCTAssertTrue(app.staticTexts["lead.enrichment.simulated"].exists, "a simulated result is labeled")
        XCTAssertFalse(app.buttons["lead.enrichment.use"].exists, "a written email needs no Use this email")
        XCTAssertEqual(email.value as? String, "grace.hopper@usnavy.example", "the open form takes the server's email")
        XCTAssertFalse(app.buttons["lead.close"].exists, "the server's email is not an unsaved local change")
    }

    func testUseThisEmailFillsTheFormAndSaveKeepsIt() {
        launch(enrichment: "review", delay: 0)
        openGrace()
        let title = lookupTitle()
        XCTAssertTrue(waitForLabel(title, "Possible match, 86 percent confidence", timeout: 10), "got \(title.label)")
        XCTAssertEqual(app.staticTexts["lead.enrichment.detail"].label,
                       "Found by Claude. The email domain does not match the company. Check it before you use it.")
        let email = app.textFields["lead.email"]
        XCTAssertEqual(email.value as? String ?? "", "Add email address", "a review candidate is not written")

        let use = app.buttons["lead.enrichment.use"]
        XCTAssertTrue(use.waitForExistence(timeout: 5))
        use.tap()
        XCTAssertEqual(email.value as? String, "grace.hopper@usnavy.example", "Use this email fills the form")
        XCTAssertTrue(use.waitForNonExistence(timeout: 5), "the button goes once the form holds the email")
        XCTAssertTrue(app.buttons["lead.close"].waitForExistence(timeout: 5), "it is an unsaved change until Save")

        app.buttons["lead.save"].tap()
        XCTAssertTrue(app.navigationBars["Leads"].waitForExistence(timeout: 5), "Save returns to the list")
        app.staticTexts["Grace Hopper"].tapWhenHittable()
        XCTAssertTrue(email.waitForExistence(timeout: 5))
        XCTAssertEqual(email.value as? String, "grace.hopper@usnavy.example", "the saved email stays")
        _ = lookupTitle()
        XCTAssertFalse(app.buttons["lead.enrichment.use"].exists, "nothing left to use")
    }
}
