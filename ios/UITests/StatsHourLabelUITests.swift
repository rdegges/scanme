import XCTest

/// The Stats chart labels each bucket with the event-local hour the server sent, whatever zone
/// the phone is in. The FakeAPI stats are 10:00-12:00 event-local; the app is launched with a
/// UTC+14 and a UTC-7 process zone, where reading those strings as UTC instants would label
/// the bars 0-2 or 3-5 instead.
@MainActor
final class StatsHourLabelUITests: XCTestCase {
    override func setUp() {
        continueAfterFailure = false
    }

    func testChartHoursMatchTheEventInAFarEastZone() {
        assertChartHours(deviceZone: "Pacific/Kiritimati", wrongHours: ["0", "1", "2"])
    }

    func testChartHoursMatchTheEventInAPacificZone() {
        assertChartHours(deviceZone: "America/Los_Angeles", wrongHours: ["3", "4", "5"])
    }

    private func assertChartHours(deviceZone: String, wrongHours: [String],
                                  file: StaticString = #filePath, line: UInt = #line) {
        let app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        app.launchEnvironment["TZ"] = deviceZone
        app.launch()

        let create = app.buttons["events.empty.create"]
        XCTAssertTrue(create.waitForExistence(timeout: 10), "Events home did not appear.", file: file, line: line)
        create.tap()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: .screenTransition), "Create-event sheet did not appear.", file: file, line: line)
        name.tap()
        name.typeOnceFocused("Hours Booth", file: file, line: line)
        app.buttons["createEvent.submit"].tap()
        app.openCreatedEvent("Hours Booth")

        let stats = app.buttons["event.stats"]
        XCTAssertTrue(stats.waitForExistence(timeout: .screenTransition), "Stats action missing.", file: file, line: line)
        stats.tap()
        XCTAssertTrue(app.navigationBars["Stats"].waitForExistence(timeout: .screenTransition), "Stats screen did not appear.",
                      file: file, line: line)

        let chartHeader = app.staticTexts["Leads over time"]
        for _ in 0..<6 where !chartHeader.isHittableNow { app.swipeUp() }
        XCTAssertTrue(chartHeader.waitForExistence(timeout: .screenTransition), "Leads over time card missing.", file: file, line: line)

        // Swift Charts exposes one accessibility element per bar inside the chart, labeled with
        // its x value and valued with its y value; read only those, in bar order.
        let chart = app.otherElements["Leads captured per hour"]
        XCTAssertTrue(chart.waitForExistence(timeout: .screenTransition), "Leads chart missing.", file: file, line: line)
        let bars = chart.children(matching: .any).allElementsBoundByIndex
        XCTAssertEqual(bars.map(\.label), ["10", "11", "12"],
                       "Bars must show the event-local hours on a \(deviceZone) device, not \(wrongHours).",
                       file: file, line: line)
        XCTAssertEqual(bars.map { $0.value as? String ?? "\($0.value ?? "nil")" }, ["5", "6", "4"],
                       "Each hour keeps its own lead count.", file: file, line: line)
    }
}
