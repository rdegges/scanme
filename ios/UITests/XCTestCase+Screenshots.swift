import XCTest

extension XCTestCase {
    /// The only way UI tests take a screenshot. It attaches a screenshot of `screen` (an app or
    /// `XCUIScreen.main`) to the result, named `name`, and keeps it even when the test passes.
    ///
    /// Hosted CI turns screenshots off with SCANME_UI_SCREENSHOTS=0 (passed to the test runner as
    /// TEST_RUNNER_SCANME_UI_SCREENSHOTS in ios.yml). On a slow hosted runner a screenshot request
    /// can wait 30 s and then fail the test with "Timed out while requesting screenshot" (runs
    /// 51760647997 and 51861078795). No step checks a screenshot, CI keeps a result bundle only
    /// when a shard fails, and that bundle has a screen recording of every test.
    func attachScreenshot(of screen: XCUIScreenshotProviding, named name: String) {
        guard ProcessInfo.processInfo.environment["SCANME_UI_SCREENSHOTS"] != "0" else { return }
        let attachment = XCTAttachment(screenshot: screen.screenshot())
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
    }
}
