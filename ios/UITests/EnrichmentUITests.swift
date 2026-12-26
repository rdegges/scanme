import UIKit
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

    private func launch(enrichment: String, delay: Int, releaseFile: String? = nil) {
        app.launchEnvironment["UITEST_ENRICHMENT"] = enrichment
        app.launchEnvironment["UITEST_ENRICHMENT_DELAY"] = "\(delay)"
        if let releaseFile { app.launchEnvironment["UITEST_ENRICHMENT_RELEASE_FILE"] = releaseFile }
        app.launch()
    }

    private func openGrace() {
        let create = app.buttons["events.empty.create"]
        XCTAssertTrue(create.waitForExistence(timeout: 10))
        create.tap()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: .screenTransition))
        name.tap()
        name.typeOnceFocused("Lookup Show")
        app.buttons["createEvent.submit"].tap()
        app.openCreatedEvent("Lookup Show")
        let viewLeads = app.buttons["event.viewLeads"]
        XCTAssertTrue(viewLeads.waitForExistence(timeout: .screenTransition))
        viewLeads.tap()
        let grace = app.staticTexts["Grace Hopper"]
        XCTAssertTrue(grace.waitForExistence(timeout: 10))
        grace.tap()
        XCTAssertTrue(app.buttons["lead.save"].waitForExistence(timeout: .screenTransition))
    }

    /// The lookup section sits below the contact fields; bring it on screen.
    private func lookupTitle() -> XCUIElement {
        let title = app.staticTexts["lead.enrichment.title"]
        var swipes = 0
        while !title.exists, swipes < 4 { app.swipeUp(); swipes += 1 }
        XCTAssertTrue(title.waitForExistence(timeout: .screenTransition), "the lookup section shows")
        return title
    }

    private func waitForLabel(_ element: XCUIElement, _ label: String, timeout: TimeInterval) -> Bool {
        let match = NSPredicate(format: "label == %@", label)
        return XCTWaiter().wait(for: [XCTNSPredicateExpectation(predicate: match, object: element)], timeout: timeout)
            == .completed
    }

    /// Email sits above the lookup section; scroll back up the form until it can be tapped.
    private func scrollDownToHittable(_ element: XCUIElement) {
        var swipes = 0
        while !(element.exists && element.isHittableNow), swipes < 4 { app.swipeDown(); swipes += 1 }
    }

    func testWrittenEmailAppearsInTheOpenLeadScreen() {
        let releaseFile = NSTemporaryDirectory() + "enrichment-release-\(UUID().uuidString)"
        addTeardownBlock { try? FileManager.default.removeItem(atPath: releaseFile) }
        launch(enrichment: "written", delay: 0, releaseFile: releaseFile)
        openGrace()
        let email = app.textFields["lead.email"]
        XCTAssertTrue(email.waitForExistence(timeout: .screenTransition))
        XCTAssertEqual(email.value as? String ?? "", "Add email address", "no email before the lookup lands")

        let title = lookupTitle()
        XCTAssertEqual(title.label, "Looking up a work email", "the lookup shows as running")
        XCTAssertTrue(FileManager.default.createFile(atPath: releaseFile, contents: Data()), "Could not release the lookup.")
        XCTAssertTrue(waitForLabel(title, "Found by Sumble and Claude, 93 percent confidence", timeout: 40),
                      "the result lands with no refresh; got \(title.label)")
        XCTAssertEqual(app.staticTexts["lead.enrichment.email"].label, "Email grace.hopper@usnavy.example")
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
        XCTAssertTrue(use.waitForExistence(timeout: .screenTransition))
        use.tap()
        XCTAssertEqual(email.value as? String, "grace.hopper@usnavy.example", "Use this email fills the form")
        XCTAssertTrue(use.waitForNonExistence(timeout: .screenTransition), "the button goes once the form holds the email")
        XCTAssertTrue(app.buttons["lead.close"].waitForExistence(timeout: .screenTransition), "it is an unsaved change until Save")

        app.buttons["lead.save"].tap()
        XCTAssertTrue(app.navigationBars["Leads"].waitForExistence(timeout: .screenTransition), "Save returns to the list")
        app.staticTexts["Grace Hopper"].tapWhenHittable()
        XCTAssertTrue(email.waitForExistence(timeout: .screenTransition))
        XCTAssertEqual(email.value as? String, "grace.hopper@usnavy.example", "the saved email stays")
        _ = lookupTitle()
        XCTAssertFalse(app.buttons["lead.enrichment.use"].exists, "nothing left to use")
    }

    func testUseThisEmailHidesWhenTheTypedEmailMatchesIgnoringCaseAndSpaces() {
        launch(enrichment: "review", delay: 0)
        openGrace()
        let title = lookupTitle()
        XCTAssertTrue(waitForLabel(title, "Possible match, 86 percent confidence", timeout: 10), "got \(title.label)")
        let use = app.buttons["lead.enrichment.use"]
        XCTAssertTrue(use.waitForExistence(timeout: .screenTransition))

        let email = app.textFields["lead.email"]
        scrollDownToHittable(email)  // scroll: reaching the lookup section can leave Email under the nav bar
        email.tapWhenHittable()
        email.typeOnceFocused("  GRACE.Hopper@USNAVY.example ")
        XCTAssertTrue(use.waitForNonExistence(timeout: .screenTransition), "the form already holds this email, so there is nothing to use")
    }

    func testUseThisEmailClearsTheInvalidEmailError() {
        launch(enrichment: "review", delay: 0)
        openGrace()
        let title = lookupTitle()
        XCTAssertTrue(waitForLabel(title, "Possible match, 86 percent confidence", timeout: 10), "got \(title.label)")

        let email = app.textFields["lead.email"]
        scrollDownToHittable(email)  // scroll: reaching the lookup section can leave Email under the nav bar
        email.tapWhenHittable()
        email.typeOnceFocused("not-an-email")
        app.buttons["lead.save"].tap()
        let error = app.staticTexts["Enter a valid email, or clear it."]
        XCTAssertTrue(error.waitForExistence(timeout: .screenTransition), "Save refuses the invalid email")
        app.buttons["lead.keyboardDone"].tapWhenHittable()

        let use = app.buttons["lead.enrichment.use"]
        var swipes = 0
        while !use.isHittableNow, swipes < 4 { app.swipeUp(); swipes += 1 }
        use.tapWhenHittable()
        XCTAssertEqual(email.value as? String, "grace.hopper@usnavy.example", "the candidate replaces the invalid text")
        XCTAssertTrue(error.waitForNonExistence(timeout: .screenTransition), "the stale validation error goes with it")
    }
}

/// The lookup section at the sizes and appearances reps use: every part stays on screen, the
/// button stays reachable, and VoiceOver can describe it. Each step attaches a screenshot.
@MainActor
final class EnrichmentLayoutUITests: XCTestCase {
    private var app: XCUIApplication!

    override func setUp() {
        continueAfterFailure = false
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        app.launchEnvironment["UITEST_TEAMMATE"] = "present"
    }

    private func launch(enrichment: String, delay: Int, dark: Bool = false, largestText: Bool = false) {
        app.launchEnvironment["UITEST_ENRICHMENT"] = enrichment
        app.launchEnvironment["UITEST_ENRICHMENT_DELAY"] = "\(delay)"
        if dark { app.launchEnvironment["UITEST_APPEARANCE"] = "dark" }
        if largestText {
            app.launchArguments += ["-UIPreferredContentSizeCategoryName",
                                    UIContentSizeCategory.accessibilityExtraExtraExtraLarge.rawValue]
        }
        app.launch()
        let create = app.buttons["events.empty.create"]
        XCTAssertTrue(create.waitForExistence(timeout: 10))
        create.tap()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: .screenTransition))
        name.tap()
        name.typeOnceFocused("Lookup Show")
        app.buttons["createEvent.submit"].tap()
        app.openCreatedEvent("Lookup Show")
        let viewLeads = app.buttons["event.viewLeads"]
        for _ in 0..<6 where !viewLeads.isHittableNow { app.swipeUp() }
        viewLeads.tapWhenHittable()
        app.staticTexts["Grace Hopper"].tapWhenHittable(timeout: 10)
        XCTAssertTrue(app.buttons["lead.save"].waitForExistence(timeout: .screenTransition))
    }

    /// Scrolls until `element` is fully visible.
    private func reveal(_ element: XCUIElement) {
        var swipes = 0
        while !(element.exists && element.isHittableNow), swipes < 12 { app.swipeUp(); swipes += 1 }
        XCTAssertTrue(element.exists && element.isHittableNow, "\(element) can be reached by scrolling")
    }

    /// Every lookup part that shows sits inside the window horizontally: nothing clipped off the side.
    /// A part scrolled out of view stays in the tree with the frame {{inf, inf}, {0, 0}} (run
    /// 51837363117), so it does not show and is skipped, like a part that does not exist.
    private func assertInsideWindow(_ ids: [String], file: StaticString = #filePath, line: UInt = #line) {
        let window = app.windows.firstMatch.frame
        for id in ids {
            let element = app.descendants(matching: .any)[id].firstMatch
            guard element.exists else { continue }
            let f = element.frame
            guard f.minX.isFinite, f.minY.isFinite else { continue }
            XCTAssertTrue(f.minX >= window.minX - 0.5 && f.maxX <= window.maxX + 0.5 && f.width > 0,
                          "\(id) frame \(f) is outside the window \(window)", file: file, line: line)
        }
    }

    private let parts = ["lead.enrichment.title", "lead.enrichment.simulated", "lead.enrichment.email",
                         "lead.enrichment.detail", "lead.enrichment.use"]

    private func shot(_ name: String) {
        attachScreenshot(of: app, named: name)
    }

    private func audit() throws {
        try app.performAccessibilityAudit(for: [.sufficientElementDescription]) { issue in
            if issue.detailedDescription.contains("TUIPredictionViewCell") { return true }
            // Same keyboard exclusion as AccessibilityUITests: Apple's software keyboard is in another
            // process and its cells can fail the description audit on hosted runners.
            if let element = issue.element {
                let keyboard = self.app.keyboards.firstMatch
                if keyboard.exists && keyboard.frame.contains(element.frame) { return true }
            }
            return false
        }
    }

    private func waitForLabel(_ element: XCUIElement, _ label: String, timeout: TimeInterval) -> Bool {
        let match = NSPredicate(format: "label == %@", label)
        return XCTWaiter().wait(for: [XCTNSPredicateExpectation(predicate: match, object: element)], timeout: timeout)
            == .completed
    }

    func testLookingUpThenFoundAtTheLargestTextSize() throws {
        // timing: at this text size reaching the section takes 10-25 s, so the lookup must run longer
        launch(enrichment: "written", delay: 45, largestText: true)
        let title = app.staticTexts["lead.enrichment.title"]
        reveal(title)
        XCTAssertEqual(title.label, "Looking up a work email")
        reveal(app.staticTexts["lead.enrichment.detail"])
        assertInsideWindow(parts)
        shot("enrichment-ax5-looking-up")

        // timing: the longer lookup above lands later, so wait longer for it
        XCTAssertTrue(waitForLabel(title, "Found by Sumble and Claude, 93 percent confidence", timeout: 70),
                      "got \(title.label)")
        reveal(app.staticTexts["lead.enrichment.email"])
        reveal(app.descendants(matching: .any)["lead.enrichment.simulated"].firstMatch)
        assertInsideWindow(parts)
        shot("enrichment-ax5-found")
    }

    func testCandidateAtTheLargestTextSize() throws {
        launch(enrichment: "review", delay: 0, largestText: true)
        let title = app.staticTexts["lead.enrichment.title"]
        reveal(title)
        XCTAssertTrue(waitForLabel(title, "Possible match, 86 percent confidence", timeout: 10), "got \(title.label)")
        reveal(app.staticTexts["lead.enrichment.detail"])
        shot("enrichment-ax5-candidate")
        let use = app.buttons["lead.enrichment.use"]
        reveal(use)
        assertInsideWindow(parts)
        shot("enrichment-ax5-candidate-button")
        use.tap()
        XCTAssertTrue(use.waitForNonExistence(timeout: .screenTransition), "the button works at this size")
    }

    func testCandidateInDarkMode() throws {
        launch(enrichment: "review", delay: 0, dark: true)
        let title = app.staticTexts["lead.enrichment.title"]
        reveal(title)
        XCTAssertTrue(waitForLabel(title, "Possible match, 86 percent confidence", timeout: 10), "got \(title.label)")
        reveal(app.buttons["lead.enrichment.use"])
        assertInsideWindow(parts)
        shot("enrichment-dark-candidate")
    }

    /// The house a11y gate (`AccessibilityUITests`, `.sufficientElementDescription`) applied to every
    /// lookup state on the lead screen.
    func testEveryLookupStatePassesTheDescriptionAudit() throws {
        // timing: on a slow runner, reaching the section took longer than the old 12 s lookup, so it
        // had already landed in one CI run. Like the largest-text test, give the lookup longer.
        launch(enrichment: "written", delay: 30)
        let title = app.staticTexts["lead.enrichment.title"]
        reveal(title)
        XCTAssertEqual(title.label, "Looking up a work email")
        try audit()
        XCTAssertTrue(waitForLabel(title, "Found by Sumble and Claude, 93 percent confidence", timeout: 60),
                      "got \(title.label)")
        reveal(app.staticTexts["lead.enrichment.email"])
        try audit()
    }
}
