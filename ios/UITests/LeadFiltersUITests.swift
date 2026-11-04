import XCTest

/// The shared lead list gets filters, search, and attribution: a rep at a busy booth finds their
/// own leads, the hot ones, or a name, and sees who captured what.
@MainActor
final class LeadFiltersUITests: XCTestCase {
    private var app: XCUIApplication!

    override func setUp() {
        continueAfterFailure = false
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        app.launchEnvironment["UITEST_TEAMMATE"] = "present"
        app.launch()
    }

    private func select(_ title: String) {
        let button = app.segmentedControls["leads.filter"].buttons[title]
        XCTAssertTrue(button.waitForExistence(timeout: 5), "filter \(title)")
        button.tapWhenHittable()
        // A tap that lands while the list below is still re-rendering from the previous filter can be
        // dropped (run 41899364030: "Needs review" stayed unselected for 5 s). Choosing the same
        // segment twice does nothing more than choosing it once, so tap once more if it did not take,
        // then assert on the filter's content only once the segment shows as chosen.
        if !button.waitForSelected(timeout: 3) { button.tapWhenHittable() }
        XCTAssertTrue(button.waitForSelected(timeout: 10), "filter \(title) did not show as selected")
    }

    func testFiltersSearchAndAttribution() {
        // One lead of mine (Ada, not hot) next to the teammate's (Grace, hot).
        let create = app.buttons["events.empty.create"]
        XCTAssertTrue(create.waitForExistence(timeout: 10))
        create.tap()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: 5))
        name.tap()
        name.typeOnceFocused("Filter Show")
        app.buttons["createEvent.submit"].tap()
        let row = app.staticTexts["Filter Show"]
        XCTAssertTrue(row.waitForExistence(timeout: .screenTransition))
        row.tapWhenHittable()
        app.buttons["event.capture"].tapWhenHittable()
        let first = app.textFields["capture.firstName"]
        XCTAssertTrue(first.waitForExistence(timeout: 8))
        first.tap()
        first.typeOnceFocused("Ada")
        let save = app.buttons["capture.save"]
        XCTAssertTrue(save.waitForExistence(timeout: 5))
        var scrolls = 0
        while !save.isHittable, scrolls < 4 { app.swipeUp(); scrolls += 1 }  // the keyboard can cover the save bar
        save.tap()
        let viewLeads = app.buttons["event.viewLeads"]
        XCTAssertTrue(viewLeads.waitForExistence(timeout: 8))
        viewLeads.tap()

        let ada = app.staticTexts["Ada"], grace = app.staticTexts["Grace Hopper"]
        XCTAssertTrue(grace.waitForExistence(timeout: 10) && ada.waitForExistence(timeout: 5), "both leads listed")
        let graceRow = app.cells.containing(.staticText, identifier: "Grace Hopper").firstMatch
        XCTAssertTrue(graceRow.staticTexts["Captured by Grace Hopper"].exists, "her row names its capturer")
        XCTAssertFalse(app.cells.containing(.staticText, identifier: "Ada").firstMatch.staticTexts["lead.attribution"].exists,
                       "my own untouched lead carries no attribution line")

        select("Mine")
        XCTAssertTrue(grace.waitForNonExistence(timeout: 5), "Mine hides the teammate's lead")
        XCTAssertTrue(ada.exists)

        select("Hot")
        XCTAssertTrue(ada.waitForNonExistence(timeout: 5), "Hot hides a lead that is not flagged")
        XCTAssertTrue(grace.exists)

        select("Needs review")
        XCTAssertTrue(app.staticTexts["Nothing needs review"].waitForExistence(timeout: .screenTransition), "a per-filter empty state")
        app.buttons["leads.reset"].tap()
        XCTAssertTrue(ada.waitForExistence(timeout: 5), "Show all leads clears the filter")

        let searchField = app.searchFields.firstMatch
        XCTAssertTrue(searchField.waitForExistence(timeout: 5), "search field")
        searchField.tap()
        searchField.typeOnceFocused("navy")
        XCTAssertTrue(ada.waitForNonExistence(timeout: 5), "search excludes the other lead")
        XCTAssertTrue(grace.exists, "search matches company")
    }
}
