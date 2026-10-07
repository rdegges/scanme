import UIKit
import XCTest

/// The Stats leaderboard: an empty board says who qualifies instead of rendering blank, and the
/// podium and rows lead with the board's own measure (score, note rate, or hot count).
/// `UITEST_LEADERBOARD_EMPTY=1` makes `FakeAPI` serve a board with no one on it.
@MainActor
final class LeaderboardUITests: XCTestCase {
    private var app: XCUIApplication!

    override func setUp() {
        continueAfterFailure = false
    }

    func testEmptyBoardsSayWhoQualifies() {
        launch(emptyBoard: true)
        openStats()
        expectEmpty("No leads yet", "Scan a badge or add a lead to start the board.")
        select("Best Notes")
        expectEmpty("No one qualifies yet", "Reps need a few leads, including at least one with notes.")
        select("Most Hot")
        expectEmpty("No hot leads yet", "Flag a lead as hot to put a rep on this board.")
        XCTAssertFalse(anyElement("standing.1").exists, "An empty board shows no standings.")
    }

    /// At accessibility sizes the podium is replaced by rows, so an empty board had nothing at all.
    func testEmptyBoardSaysWhoQualifiesAtLargestTextSize() {
        launch(emptyBoard: true, largestText: true)
        openStats()
        select("Best Notes")
        expectEmpty("No one qualifies yet", "Reps need a few leads, including at least one with notes.")
    }

    func testPodiumLeadsWithEachBoardsMeasure() {
        launch()
        openStats()
        expectStanding(1, "Rank 1, Grace Hopper, score 29")
        select("Best Notes")
        expectStanding(1, "Rank 1, Grace Hopper, note rate 83%")
        expectStanding(2, "Rank 2, QA Rep (you), note rate 60%")
        select("Most Hot")
        expectStanding(1, "Rank 1, Grace Hopper, 3 hot leads")
    }

    /// At accessibility sizes every standing is a row; rows lead with the same measure as the podium.
    func testRowsLeadWithEachBoardsMeasureAtLargestTextSize() {
        launch(largestText: true)
        openStats()
        select("Best Notes")
        expectStanding(1, "Rank 1, Grace Hopper, note rate 83%, 5 of 6 leads have notes")
        select("Most Hot")
        expectStanding(3, "Rank 3, Alan Turing, 1 hot lead, 1 of 4 leads are hot")
    }

    private func launch(emptyBoard: Bool = false, largestText: Bool = false) {
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        if emptyBoard { app.launchEnvironment["UITEST_LEADERBOARD_EMPTY"] = "1" }
        if largestText {
            app.launchArguments += [
                "-UIPreferredContentSizeCategoryName", UIContentSizeCategory.accessibilityExtraExtraExtraLarge.rawValue,
            ]
        }
        app.launch()
    }

    private func openStats() {
        let create = app.buttons["events.empty.create"]
        XCTAssertTrue(create.waitForExistence(timeout: 10), "Events home did not appear.")
        create.tap()
        let name = app.textFields["createEvent.name"]
        XCTAssertTrue(name.waitForExistence(timeout: 5), "Create-event sheet did not appear.")
        name.tap()
        name.typeText("Leaderboard Booth")
        app.buttons["createEvent.submit"].tap()
        let event = app.staticTexts["Leaderboard Booth"]
        XCTAssertTrue(event.waitForExistence(timeout: 5), "New event missing from the list.")
        event.tap()
        let stats = app.buttons["event.stats"]
        reveal(stats)
        stats.tap()
        XCTAssertTrue(app.navigationBars["Stats"].waitForExistence(timeout: 5), "Stats screen did not appear.")
    }

    private func select(_ category: String) {
        let segment = app.buttons[category]
        reveal(segment)
        segment.tap()
    }

    private func expectEmpty(_ title: String, _ message: String) {
        let empty = anyElement("leaderboard.empty")
        let shown = NSPredicate(format: "label CONTAINS %@ AND label CONTAINS %@", title, message)
        let match = XCTNSPredicateExpectation(predicate: shown, object: empty)
        XCTAssertEqual(XCTWaiter().wait(for: [match], timeout: 5), .completed,
                       "Expected the empty board message “\(title) \(message)”; got “\(empty.label)”.")
    }

    private func expectStanding(_ rank: Int, _ label: String) {
        let standing = anyElement("standing.\(rank)")
        let match = XCTNSPredicateExpectation(predicate: NSPredicate(format: "label == %@", label), object: standing)
        XCTAssertEqual(XCTWaiter().wait(for: [match], timeout: 5), .completed,
                       "Expected standing.\(rank) to read “\(label)”; got “\(standing.label)”.")
    }

    /// Scroll until the element can be tapped; the stats screen is long at large text sizes.
    private func reveal(_ element: XCUIElement) {
        XCTAssertTrue(element.waitForExistence(timeout: 5), "\(element) missing.")
        for _ in 0..<8 where !element.isHittable { app.swipeUp() }
        XCTAssertTrue(element.isHittable, "\(element) is not reachable.")
    }

    /// Standing rows, podium columns, and the empty state combine their children, so match by
    /// identifier regardless of element type.
    private func anyElement(_ identifier: String) -> XCUIElement {
        app.descendants(matching: .any).matching(identifier: identifier).firstMatch
    }
}
