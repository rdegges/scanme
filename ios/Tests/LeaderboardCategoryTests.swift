import ScanmeKit
import UIKit
import XCTest
@testable import Scanme

/// The per-board text the Stats leaderboard renders: the number each board ranks by, how VoiceOver
/// speaks it, and the empty-board copy. `LeaderboardUITests` covers the canned board end to end; these
/// cover the values the canned board never produces (nil note rate, zero and one hot leads, rounding)
/// and how tied ranks split between the podium and the rows.
@MainActor
final class LeaderboardCategoryTests: XCTestCase {
    private typealias Category = EventStatsView.Category

    private func standing(rank: Int = 1, name: String = "Rep", score: Int = 0, notes: Int = 0, total: Int = 0,
                          hot: Int = 0, noteRate: Double? = nil) -> LeaderboardStanding {
        // ScanmeKit has no public memberwise init, so build the standing the way the app gets it:
        // from the server's snake_case JSON.
        let rate = noteRate.map { "\($0)" } ?? "null"
        let json = #"{"rank":\#(rank),"user_id":"\#(UUID().uuidString)","display_name":"\#(name)","#
            + #""total_leads":\#(total),"#
            + #""scorable_leads":\#(total),"leads_with_notes":\#(notes),"hot_leads":\#(hot),"#
            + #""leads_with_custom_fields":0,"score":\#(score),"note_rate":\#(rate)}"#
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        do {
            return try decoder.decode(LeaderboardStanding.self, from: Data(json.utf8))
        } catch {
            fatalError("LeaderboardStanding fixture did not decode: \(error)")
        }
    }

    func testEachBoardLeadsWithTheNumberItRanksBy() {
        let s = standing(score: 29, notes: 5, total: 6, hot: 3, noteRate: 5.0 / 6.0)
        XCTAssertEqual(Category.mostLeads.measure(s), "29")
        XCTAssertEqual(Category.bestNotes.measure(s), "83%")
        XCTAssertEqual(Category.mostHot.measure(s), "3 hot")
    }

    /// A rep with no note rate (no leads to divide by) must not show a made-up percentage.
    func testBestNotesWithoutANoteRateShowsADash() {
        XCTAssertEqual(Category.bestNotes.measure(standing(noteRate: nil)), "—")
        XCTAssertEqual(Category.bestNotes.spokenMeasure(standing(noteRate: nil)), "note rate —")
    }

    func testBestNotesRoundsToWholePercentAtTheEnds() {
        XCTAssertEqual(Category.bestNotes.measure(standing(noteRate: 0)), "0%")
        XCTAssertEqual(Category.bestNotes.measure(standing(noteRate: 1)), "100%")
        XCTAssertEqual(Category.bestNotes.measure(standing(noteRate: 0.25)), "25%")
    }

    func testSpokenMeasureCarriesTheUnit() {
        let s = standing(score: 19, notes: 3, total: 5, hot: 2, noteRate: 0.6)
        XCTAssertEqual(Category.mostLeads.spokenMeasure(s), "score 19")
        XCTAssertEqual(Category.bestNotes.spokenMeasure(s), "note rate 60%")
        XCTAssertEqual(Category.mostHot.spokenMeasure(s), "2 hot leads")
    }

    func testHotLeadCountIsPluralizedForVoiceOver() {
        XCTAssertEqual(Category.mostHot.spokenMeasure(standing(hot: 0)), "0 hot leads")
        XCTAssertEqual(Category.mostHot.spokenMeasure(standing(hot: 1)), "1 hot lead")
        XCTAssertEqual(Category.mostHot.spokenMeasure(standing(hot: 2)), "2 hot leads")
    }

    /// A rep with one lead reads "of 1 lead has notes", not "of 1 leads have notes".
    func testRowCaptionIsSingularForOneLead() {
        let one = standing(notes: 1, total: 1, hot: 1, noteRate: 1)
        XCTAssertEqual(StandingRow(standing: one, category: .bestNotes, isMe: false).metric, "1 of 1 lead has notes")
        XCTAssertEqual(StandingRow(standing: one, category: .mostHot, isMe: false).metric, "1 of 1 lead is hot")
        let two = standing(notes: 1, total: 2, hot: 1, noteRate: 0.5)
        XCTAssertEqual(StandingRow(standing: two, category: .bestNotes, isMe: false).metric, "1 of 2 leads have notes")
        XCTAssertEqual(StandingRow(standing: two, category: .mostHot, isMe: false).metric, "1 of 2 leads are hot")
    }

    /// Every board has its own empty message, and its icon is a real SF Symbol: an unknown symbol
    /// name renders nothing, with no error, so a typo would silently drop the icon.
    func testEveryBoardHasDistinctEmptyCopyWithARealIcon() {
        let empties = Category.allCases.map(\.empty)
        for (category, empty) in zip(Category.allCases, empties) {
            XCTAssertNotNil(UIImage(systemName: empty.icon), "\(category): \(empty.icon) is not an SF Symbol")
            XCTAssertFalse(empty.title.isEmpty, "\(category) empty title")
            XCTAssertFalse(empty.message.isEmpty, "\(category) empty message")
        }
        XCTAssertEqual(Set(empties.map(\.title)).count, Category.allCases.count, "Empty titles repeat.")
        XCTAssertEqual(Set(empties.map(\.message)).count, Category.allCases.count, "Empty messages repeat.")
    }

    // MARK: - Podium and rows

    /// A board in server order with the given competition ranks; the reps are named A, B, C, ...
    private func board(_ ranks: [Int]) -> [LeaderboardStanding] {
        ranks.enumerated().map { standing(rank: $0.element, name: String(UnicodeScalar(65 + $0.offset)!)) }
    }

    /// "B#1" per column (left, center, right; "-" for an empty one) and per row, so a failure shows
    /// the whole board.
    private func shown(_ layout: PodiumLayout) -> (columns: [String], rows: [String]) {
        let label = { (s: LeaderboardStanding) in "\(s.displayName)#\(s.rank)" }
        return (layout.columns.map { $0.map(label) ?? "-" }, layout.rows.map(label))
    }

    /// Every rep on the board appears exactly once, on the podium or in the rows, and no podium
    /// column is empty while there are reps to fill it.
    private func assertEveryRepShownOnce(_ standings: [LeaderboardStanding], _ layout: PodiumLayout,
                                         file: StaticString = #filePath, line: UInt = #line) {
        let ids = layout.columns.compactMap { $0?.userId } + layout.rows.map(\.userId)
        XCTAssertEqual(ids.count, standings.count, "Reps shown \(shown(layout))", file: file, line: line)
        XCTAssertEqual(Set(ids), Set(standings.map(\.userId)), "Reps shown \(shown(layout))", file: file, line: line)
        let filled = layout.columns.compactMap { $0 }.count
        XCTAssertEqual(filled, min(standings.count, layout.columns.count), "Empty podium column \(shown(layout))",
                       file: file, line: line)
    }

    func testPodiumShowsTheTopThreeAndRowsTheRest() {
        let standings = board([1, 2, 3, 4])
        let layout = PodiumLayout(standings, showsPodium: true)
        XCTAssertEqual(shown(layout).columns, ["B#2", "A#1", "C#3"])
        XCTAssertEqual(shown(layout).rows, ["D#4"])
        assertEveryRepShownOnce(standings, layout)
    }

    /// Two reps tied for first (1, 1, 3) both stand on the podium with rank 1; nobody is dropped.
    func testTieForFirstPutsBothRepsOnThePodium() {
        let standings = board([1, 1, 3])
        let layout = PodiumLayout(standings, showsPodium: true)
        XCTAssertEqual(shown(layout).columns, ["B#1", "A#1", "C#3"])
        XCTAssertEqual(shown(layout).rows, [])
        assertEveryRepShownOnce(standings, layout)
    }

    func testThreeWayTieFillsThePodiumAndTheNextRankIsARow() {
        let standings = board([1, 1, 1, 4])
        let layout = PodiumLayout(standings, showsPodium: true)
        XCTAssertEqual(shown(layout).columns, ["B#1", "A#1", "C#1"])
        XCTAssertEqual(shown(layout).rows, ["D#4"])
        assertEveryRepShownOnce(standings, layout)
    }

    /// A tie at third (1, 2, 3, 3, 5) puts one #3 on the podium and the other first in the rows.
    func testTieAtThirdContinuesInTheRows() {
        let standings = board([1, 2, 3, 3, 5])
        let layout = PodiumLayout(standings, showsPodium: true)
        XCTAssertEqual(shown(layout).columns, ["B#2", "A#1", "C#3"])
        XCTAssertEqual(shown(layout).rows, ["D#3", "E#5"])
        assertEveryRepShownOnce(standings, layout)
    }

    /// With fewer than three reps the unused columns stay empty, as before; a tie still shows both.
    func testFewerThanThreeRepsLeaveTheUnusedColumnsEmpty() {
        for (ranks, columns) in [([1], ["-", "A#1", "-"]), ([1, 2], ["B#2", "A#1", "-"]),
                                 ([1, 1], ["B#1", "A#1", "-"])] {
            let standings = board(ranks)
            let layout = PodiumLayout(standings, showsPodium: true)
            XCTAssertEqual(shown(layout).columns, columns, "ranks \(ranks)")
            XCTAssertEqual(shown(layout).rows, [], "ranks \(ranks)")
            assertEveryRepShownOnce(standings, layout)
        }
    }

    /// At accessibility text sizes there is no podium: every standing is a row, in server order.
    func testWithoutAPodiumEveryStandingIsARow() {
        for ranks in [[1], [1, 2, 3, 4], [1, 1, 3], [1, 1, 1, 4], [1, 2, 3, 3, 5]] {
            let standings = board(ranks)
            let layout = PodiumLayout(standings, showsPodium: false)
            XCTAssertEqual(shown(layout).columns, [], "ranks \(ranks)")
            XCTAssertEqual(layout.rows, standings, "ranks \(ranks)")
        }
    }
}
