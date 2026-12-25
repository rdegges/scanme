import UIKit
import XCTest

/// Exercise real OS accessibility preferences, not app-only environment overrides. Each
/// changed preference is restored in tearDown, including when an assertion stops a test.
@MainActor
final class NativeAppearanceUITests: XCTestCase {
    private let settings = XCUIApplication(bundleIdentifier: "com.apple.Preferences")
    private var originalSettings: [(page: String, name: String, enabled: Bool)] = []

    override func setUp() {
        continueAfterFailure = false
    }

    override func tearDown() async throws {
        for original in originalSettings.reversed() {
            setPreference(page: original.page, name: original.name, enabled: original.enabled, remember: false)
        }
        settings.terminate()
        try await super.tearDown()
    }

    func testFloatingControlsOverBrightCamera() throws {
        try captureTour(name: "native-bright-camera")
    }

    func testReducedTransparencyAndIncreasedContrast() throws {
        setPreference(page: "Display & Text Size", name: "Reduce Transparency", enabled: true)
        setPreference(page: "Display & Text Size", name: "Increase Contrast", enabled: true)
        XCTAssertTrue(UIAccessibility.isReduceTransparencyEnabled)
        XCTAssertTrue(UIAccessibility.isDarkerSystemColorsEnabled)
        try captureTour(name: "native-reduced-transparency-contrast")
    }

    func testReducedMotion() throws {
        setPreference(page: "Motion", name: "Reduce Motion", enabled: true)
        XCTAssertTrue(UIAccessibility.isReduceMotionEnabled)
        try captureTour(name: "native-reduced-motion")
    }

    private func captureTour(name: String) throws {
        let app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        app.launchEnvironment["UITEST_CAMERA_BACKGROUND"] = "bright"
        app.launch()
        XCTAssertTrue(app.buttons["events.empty.create"].waitForExistence(timeout: 10))
        app.buttons["events.empty.create"].tap()
        let eventName = app.textFields["createEvent.name"]
        XCTAssertTrue(eventName.waitForExistence(timeout: .screenTransition))
        eventName.tap()
        eventName.typeOnceFocused("Native Design QA")
        app.buttons["createEvent.submit"].tap()
        app.openCreatedEvent("Native Design QA")
        XCTAssertTrue(app.buttons["event.scan"].waitForExistence(timeout: .screenTransition))
        shot(app, name + "-event")
        app.buttons["event.scan"].tap()
        let shutter = app.buttons["capture.shutter"]
        XCTAssertTrue(shutter.waitForExistence(timeout: .screenTransition))
        for id in ["capture.library", "capture.manual", "capture.done", "capture.shutter"] {
            let control = app.buttons[id]
            XCTAssertTrue(control.isHittableNow, id)
            XCTAssertGreaterThanOrEqual(control.frame.height, 44, id)
            XCTAssertGreaterThanOrEqual(control.frame.width, 44, id)
        }
        shutter.tap()
        let review = app.buttons["capture.recent.review"].firstMatch
        XCTAssertTrue(review.waitForExistence(timeout: .screenTransition))
        // This screen has no software keyboard, so no keyboard-audit exclusions are needed.
        try app.performAccessibilityAudit(for: [.sufficientElementDescription])
        shot(app, name + "-camera")
        review.tap()
        let done = app.buttons["lead.close"]
        XCTAssertTrue(done.waitForExistence(timeout: .screenTransition))
        shot(app, name + "-review-sheet")
        done.tap()
        XCTAssertTrue(shutter.waitForExistence(timeout: .screenTransition))
        app.buttons["capture.manual"].tap()
        let firstName = app.textFields["capture.firstName"]
        XCTAssertTrue(firstName.waitForExistence(timeout: .screenTransition))
        XCTAssertFalse(app.buttons["capture.save"].isEnabled)
        firstName.tap()
        firstName.typeOnceFocused("Grace")
        app.buttons["capture.keyboardDone"].tapWhenHittable()
        XCTAssertTrue(app.buttons["capture.save"].isEnabled)
        shot(app, name + "-manual")
        app.buttons["capture.save"].tap()
        XCTAssertTrue(shutter.waitForExistence(timeout: .screenTransition))
        app.buttons["capture.done"].tap()
        XCTAssertTrue(app.buttons["event.viewLeads"].waitForExistence(timeout: .screenTransition))
    }

    private func setPreference(page: String, name: String, enabled: Bool, remember: Bool = true) {
        settings.activate()
        // A previous launch may have left Settings on a child screen. Return to its root
        // before navigating, without resetting the simulator or overwriting unrelated prefs.
        for _ in 0..<6 where !settings.navigationBars["Settings"].exists {
            let back = settings.navigationBars.buttons.firstMatch
            guard back.exists else { break }
            back.tap()
        }
        let accessibility = settings.staticTexts["Accessibility"].firstMatch
        reveal(accessibility)
        accessibility.tap()
        let destination = settings.staticTexts[page].firstMatch
        reveal(destination)
        destination.tap()
        let toggle = settings.switches.matching(NSPredicate(format: "label BEGINSWITH %@", name)).firstMatch
        reveal(toggle)
        let current = (toggle.value as? String) == "1"
        if remember { originalSettings.append((page, name, current)) }
        if current != enabled {
            toggle.coordinate(withNormalizedOffset: CGVector(dx: 0.9, dy: 0.5)).tap()
        }
        XCTAssertEqual(toggle.value as? String, enabled ? "1" : "0", name)
    }

    private func reveal(_ element: XCUIElement) {
        if !element.exists || !element.isHittableNow {
            // Settings preserves its scroll position across launches and back navigation.
            for _ in 0..<3 { settings.swipeDown(velocity: .fast) }
        }
        for _ in 0..<10 where !element.exists || !element.isHittableNow { settings.swipeUp() }
        XCTAssertTrue(element.exists && element.isHittableNow, settings.debugDescription)
    }

    private func shot(_ app: XCUIApplication, _ name: String) {
        let attachment = XCTAttachment(screenshot: app.screenshot())
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
    }
}
