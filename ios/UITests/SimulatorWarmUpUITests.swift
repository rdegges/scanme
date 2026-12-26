import XCTest

/// Not a test of the app. CI runs this class alone, once, on each newly booted simulator before
/// the shard's tests, and every shard skips it (ios.yml, `WARMUP_CLASS`). The first keyboard after
/// a boot is slow: the system starts its keyboard and text input services then. A shard paid that
/// cost inside its first typing test. Here it is paid before any test is timed.
@MainActor
final class SimulatorWarmUpUITests: XCTestCase {
    func testFocusAFieldAndType() {
        let app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        app.launch()
        // A new simulator is slow on its first launch, so wait longer than the usual 10 s.
        let create = app.buttons["events.empty.create"]
        XCTAssertTrue(create.waitForExistence(timeout: 60), "The events screen did not open.")
        create.tapWhenHittable(timeout: 30)
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: 30), "The create-event sheet did not open.")
        name.tapWhenHittable(timeout: 30)
        name.typeOnceFocused("Warm up")
        app.terminate()
    }
}
