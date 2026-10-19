import UIKit
import XCTest

/// The Stats leaderboard: an empty board says who qualifies instead of rendering blank, and the
/// podium and rows lead with the board's own measure (score, note rate, or hot count).
/// `UITEST_LEADERBOARD_EMPTY=1` makes `FakeAPI` serve a board with no one on it;
/// `UITEST_LEADERBOARD_TIED=1` adds Ada Lovelace, tied with Grace Hopper for first on Best Notes.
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
        expectStanding(1, "Rank 1, Grace Hopper, 29 points")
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

    /// The server ranks ties 1, 1, 3. Both reps tied for first stand on the podium as #1, the next
    /// rep takes the third column, and the rest follow in the rows: no rep is hidden.
    func testTiedRepsAreBothShownWithTheirSharedRank() {
        launch(tiedBoard: true)
        openStats()
        select("Best Notes")
        expectStandings(1, ["Tied for rank 1, Grace Hopper, note rate 83%", "Tied for rank 1, Ada Lovelace, note rate 83%"])
        expectStanding(3, "Rank 3, QA Rep (you), note rate 60%")
        expectStanding(4, "Rank 4, Alan Turing, note rate 25%, 1 of 4 leads have notes")
    }

    /// Tied reps stand on the same podium step: the two #1 columns are the same height, side by side,
    /// and taller than the #3 column on the right.
    func testTiedRepsStandOnTheSameStep() {
        launch(tiedBoard: true)
        openStats()
        select("Best Notes")
        expectStandings(1, ["Tied for rank 1, Grace Hopper, note rate 83%", "Tied for rank 1, Ada Lovelace, note rate 83%"])
        let firsts = app.descendants(matching: .any).matching(identifier: "standing.1").allElementsBoundByIndex
            .map(\.frame).sorted { $0.minX < $1.minX }
        let third = anyElement("standing.3").frame
        XCTAssertEqual(firsts.count, 2)
        guard firsts.count == 2 else { return }
        XCTAssertEqual(firsts[0].height, firsts[1].height, accuracy: 0.5, "Tied columns differ: \(firsts)")
        XCTAssertEqual(firsts[0].maxY, firsts[1].maxY, accuracy: 0.5, "Tied columns differ: \(firsts)")
        XCTAssertLessThanOrEqual(firsts[0].maxX, firsts[1].minX, "Tied columns overlap: \(firsts)")
        XCTAssertLessThan(third.height, firsts[0].height, "#3 is not on a lower step: \(third) vs \(firsts)")
        XCTAssertGreaterThanOrEqual(third.minX, firsts[1].maxX, "#3 is not the right column: \(third)")
    }

    /// At accessibility sizes every standing is a row, so tied reps are two rows with the same rank.
    func testTiedRepsAreBothShownAtLargestTextSize() {
        launch(tiedBoard: true, largestText: true)
        openStats()
        select("Best Notes")
        expectStandings(1, ["Tied for rank 1, Grace Hopper, note rate 83%, 5 of 6 leads have notes",
                            "Tied for rank 1, Ada Lovelace, note rate 83%, 5 of 6 leads have notes"])
        expectStanding(3, "Rank 3, QA Rep (you), note rate 60%, 3 of 5 leads have notes")
        expectStanding(4, "Rank 4, Alan Turing, note rate 25%, 1 of 4 leads have notes")
    }

    /// The points rule explains the Top Score number only; the other boards show no points, so the
    /// rule must leave with them and come back when Top Score is picked again.
    func testPointsRuleShowsOnlyOnTopScore() {
        launch()
        openStats()
        let formula = app.staticTexts.matching(NSPredicate(format: "label BEGINSWITH %@", "How points work")).firstMatch
        XCTAssertTrue(formula.waitForExistence(timeout: 5), "Top Score lost its points rule.")
        XCTAssertEqual(formula.label, "How points work: 1 for each lead with an email, or a name and company, "
                       + "2 for each lead with notes, 3 for each hot lead, 2 for each lead with an answered event question.")
        for board in ["Best Notes", "Most Hot"] {
            select(board)
            expectGone(formula, "\(board) still shows the points rule.")
        }
        select("Top Score")
        XCTAssertTrue(formula.waitForExistence(timeout: 5), "The points rule did not come back on Top Score.")
    }

    /// The empty state is the whole leaderboard card on an empty board, so audit it for contrast,
    /// descriptions, and clipping in both appearances. Only issues on the empty state count: the
    /// "Your event" tile captions above it nearly fail contrast in light mode, which predates this view.
    func testEmptyBoardsPassAccessibilityAudit() throws {
        continueAfterFailure = true  // report every board and appearance, not just the first issue
        for dark in [false, true] {
            launch(emptyBoard: true, dark: dark)
            openStats()
            for board in ["Top Score", "Best Notes", "Most Hot"] {
                select(board)
                let empty = anyElement("leaderboard.empty")
                reveal(empty)
                // Hittable can still mean "under the bottom edge's fade", which the contrast audit
                // measures as a failure. Drag the empty state up into clear view first.
                let window = app.windows.firstMatch.frame
                if empty.frame.maxY > window.height * 0.8 {
                    let start = app.coordinate(withNormalizedOffset: CGVector(dx: 0.9, dy: 0.7))
                    start.press(forDuration: 0.05, thenDragTo: start.withOffset(CGVector(dx: 0, dy: -(empty.frame.maxY - window.height * 0.6))),
                                withVelocity: .slow, thenHoldForDuration: 0.3)
                }
                let area = empty.frame
                try app.performAccessibilityAudit(for: [.contrast, .sufficientElementDescription, .textClipped]) { issue in
                    guard let element = issue.element else { return false }
                    return !area.intersects(element.frame)
                }
            }
            app.terminate()
        }
    }

    private func expectGone(_ element: XCUIElement, _ message: String) {
        let gone = XCTNSPredicateExpectation(predicate: NSPredicate(format: "exists == false"), object: element)
        XCTAssertEqual(XCTWaiter().wait(for: [gone], timeout: 5), .completed, message)
    }

    private func launch(emptyBoard: Bool = false, tiedBoard: Bool = false, largestText: Bool = false,
                        dark: Bool = false) {
        app = XCUIApplication()
        app.launchEnvironment["UITEST"] = "1"
        if emptyBoard { app.launchEnvironment["UITEST_LEADERBOARD_EMPTY"] = "1" }
        if tiedBoard { app.launchEnvironment["UITEST_LEADERBOARD_TIED"] = "1" }
        if dark { app.launchEnvironment["UITEST_APPEARANCE"] = "dark" }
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
        name.typeOnceFocused("Leaderboard Booth")
        app.buttons["createEvent.submit"].tap()
        let event = app.staticTexts["Leaderboard Booth"]
        XCTAssertTrue(event.waitForExistence(timeout: 5), "New event missing from the list.")
        event.tapWhenHittable()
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

    /// Tied reps share a rank, so they share the `standing.<rank>` identifier: check every match.
    private func expectStandings(_ rank: Int, _ labels: Set<String>) {
        let query = app.descendants(matching: .any).matching(identifier: "standing.\(rank)")
        let counted = XCTNSPredicateExpectation(predicate: NSPredicate(format: "count == %d", labels.count),
                                                object: query)
        XCTAssertEqual(XCTWaiter().wait(for: [counted], timeout: 5), .completed,
                       "Expected \(labels.count) standing.\(rank) elements; got \(query.count).")
        XCTAssertEqual(Set(query.allElementsBoundByIndex.map(\.label)), labels)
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
