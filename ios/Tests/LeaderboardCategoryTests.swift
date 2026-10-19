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
        XCTAssertEqual(Category.mostLeads.measure(s), "29 pts")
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
        XCTAssertEqual(Category.mostLeads.spokenMeasure(s), "19 points")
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

    /// The score board names its unit and counts every lead, as `/stats/me` does: a rep with 6 leads,
    /// 4 of them scorable, reads "6 leads", matching the "Your event" tile above it.
    func testScoreBoardRowCountsEveryLeadWithPlurals() {
        let six = standing(score: 11, notes: 1, total: 6)
        XCTAssertEqual(StandingRow(standing: six, category: .mostLeads, isMe: false).metric, "6 leads · 1 with notes")
        let one = standing(score: 3, notes: 0, total: 1)
        XCTAssertEqual(StandingRow(standing: one, category: .mostLeads, isMe: false).metric, "1 lead · 0 with notes")
        XCTAssertEqual(Category.mostLeads.rawValue, "Top Score", "The board ranks by points, so it says so.")
        XCTAssertEqual(Category.mostLeads.spokenMeasure(standing(score: 1)), "1 point")
    }

    /// Reduce Motion: no confetti and no bouncing trophy; otherwise the #1 moment animates.
    func testFirstPlaceCelebrationRespectsReduceMotion() {
        XCTAssertFalse(EventStatsView.celebrates(reduceMotion: true))
        XCTAssertTrue(EventStatsView.celebrates(reduceMotion: false))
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

    /// A tie for second (1, 2, 2, 4) puts both #2 reps on the podium, left and right.
    func testTieForSecondPutsBothRepsBesideTheWinner() {
        let standings = board([1, 2, 2, 4])
        let layout = PodiumLayout(standings, showsPodium: true)
        XCTAssertEqual(shown(layout).columns, ["B#2", "A#1", "C#2"])
        XCTAssertEqual(shown(layout).rows, ["D#4"])
        assertEveryRepShownOnce(standings, layout)
    }

    /// Four reps tied for first: three fill the podium and the fourth leads the rows, still as #1.
    func testFourWayTieForFirstContinuesInTheRows() {
        let standings = board([1, 1, 1, 1])
        let layout = PodiumLayout(standings, showsPodium: true)
        XCTAssertEqual(shown(layout).columns, ["B#1", "A#1", "C#1"])
        XCTAssertEqual(shown(layout).rows, ["D#1"])
        assertEveryRepShownOnce(standings, layout)
    }

    func testEmptyBoardHasNoOneOnThePodiumOrInTheRows() {
        let layout = PodiumLayout([], showsPodium: true)
        XCTAssertEqual(shown(layout).columns, ["-", "-", "-"])
        XCTAssertEqual(shown(layout).rows, [])
        XCTAssertEqual(PodiumLayout([], showsPodium: false).rows, [])
    }

    /// Every way the server's competition ranking can tie a board of up to eight reps. Reading the
    /// podium center, left, right and then the rows gives back the server's order, so no rep is lost,
    /// repeated, or moved; a podium column never shows a better rank than the column it stands
    /// beside on a lower step; and no podium rank is worse than 3, so medal and height always match
    /// a real step.
    func testEveryCompetitionRankedBoardKeepsEveryRepOnceInServerOrder() {
        var boards = 0
        for count in 0...8 {
            // Bit i set: rep i + 1 ties rep i. Competition ranking then repeats the rank and skips after.
            for ties in 0..<max(1, 1 << max(0, count - 1)) {
                var ranks: [Int] = []
                for i in 0..<count {
                    ranks.append(i > 0 && ties & (1 << (i - 1)) != 0 ? ranks[i - 1] : i + 1)
                }
                let standings = board(ranks)
                let layout = PodiumLayout(standings, showsPodium: true)
                let context = "ranks \(ranks) shown \(shown(layout))"
                XCTAssertEqual(layout.columns.count, 3, context)
                let (left, center, right) = (layout.columns[0], layout.columns[1], layout.columns[2])
                let readingOrder = [center, left, right].compactMap { $0 } + layout.rows
                XCTAssertEqual(readingOrder.map(\.userId), standings.map(\.userId), context)
                assertEveryRepShownOnce(standings, layout)
                for column in layout.columns.compactMap({ $0 }) {
                    XCTAssertLessThanOrEqual(column.rank, 3, context)
                }
                if let center, let left { XCTAssertLessThanOrEqual(center.rank, left.rank, context) }
                if let left, let right { XCTAssertLessThanOrEqual(left.rank, right.rank, context) }
                XCTAssertEqual(PodiumLayout(standings, showsPodium: false).rows, standings, context)
                boards += 1
            }
        }
        XCTAssertEqual(boards, 256, "Every tie pattern for 0 to 8 reps should have been checked.")
    }

    // MARK: - Canned boards match the server's ranking

    /// The UI tests trust `FakeAPI`'s boards, so each must be a board the server could send: in the
    /// server's sort order with competition ranks (`_competition_rank` in server/app/core/stats.py),
    /// scores that follow the weights, Best Notes limited to reps with 3+ leads and a note, Most Hot
    /// limited to reps with a hot lead, and `myRank` taken from Most Leads.
    func testCannedBoardsAreBoardsTheServerCouldSend() async throws {
        for (mode, api) in [("default", FakeAPI()), ("tied", FakeAPI(leaderboardTied: true)),
                            ("empty", FakeAPI(leaderboardEmpty: true))] {
            let event = try await newEvent(api)
            let board = try await api.leaderboard(eventId: event.id)
            let w = board.weights
            for s in board.mostLeads + board.bestNotes + board.mostHot {
                XCTAssertEqual(s.score, s.scorableLeads * w.scorable + s.leadsWithNotes * w.notes
                               + s.hotLeads * w.hot + s.leadsWithCustomFields * w.custom,
                               "\(mode): \(s.displayName)'s score does not follow the weights")
            }
            let everyone = board.mostLeads
            assertCompetitionRanked(board.mostLeads, everyone, "\(mode) Most Leads") {
                [-Double($0.score), -Double($0.leadsWithNotes)]
            }
            assertCompetitionRanked(board.bestNotes,
                                    everyone.filter { $0.totalLeads >= 3 && $0.leadsWithNotes > 0 },
                                    "\(mode) Best Notes") { [-($0.noteRate ?? 0), -Double($0.leadsWithNotes)] }
            assertCompetitionRanked(board.mostHot, everyone.filter { $0.hotLeads > 0 }, "\(mode) Most Hot") {
                [-Double($0.hotLeads), -Double($0.score)]
            }
            let me = try await api.me()
            XCTAssertEqual(board.myRank, board.mostLeads.first { $0.userId == me.id }?.rank, "\(mode) myRank")
        }
        // The tied fixture exists to put two reps on one step; make sure it still does.
        let tied = FakeAPI(leaderboardTied: true)
        let event = try await newEvent(tied)
        let notes = try await tied.leaderboard(eventId: event.id).bestNotes
        XCTAssertEqual(notes.map(\.rank), [1, 1, 3, 4])
    }

    private func newEvent(_ api: FakeAPI) async throws -> EventOut {
        var draft = EventFormDraft()
        draft.name = "Board check"
        return try await api.createEvent(draft.create)
    }

    private func assertCompetitionRanked(_ board: [LeaderboardStanding], _ eligible: [LeaderboardStanding],
                                         _ name: String, key: (LeaderboardStanding) -> [Double],
                                         file: StaticString = #filePath, line: UInt = #line) {
        XCTAssertEqual(Set(board.map(\.userId)), Set(eligible.map(\.userId)),
                       "\(name) has the wrong reps", file: file, line: line)
        for (i, s) in board.enumerated() where i > 0 {
            let (previous, current) = (key(board[i - 1]), key(s))
            XCTAssertFalse(current.lexicographicallyPrecedes(previous),
                           "\(name) is out of order at \(s.displayName)", file: file, line: line)
            let expected = previous == current ? board[i - 1].rank : i + 1
            XCTAssertEqual(s.rank, expected, "\(name) rank of \(s.displayName)", file: file, line: line)
        }
        if let first = board.first { XCTAssertEqual(first.rank, 1, "\(name) starts at 1", file: file, line: line) }
    }
}
