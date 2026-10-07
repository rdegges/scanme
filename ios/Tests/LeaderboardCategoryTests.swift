import ScanmeKit
import UIKit
import XCTest
@testable import Scanme

/// The per-board text the Stats leaderboard renders: the number each board ranks by, how VoiceOver
/// speaks it, and the empty-board copy. `LeaderboardUITests` covers the canned board end to end; these
/// cover the values the canned board never produces (nil note rate, zero and one hot leads, rounding).
@MainActor
final class LeaderboardCategoryTests: XCTestCase {
    private typealias Category = EventStatsView.Category

    private func standing(score: Int = 0, notes: Int = 0, total: Int = 0, hot: Int = 0,
                          noteRate: Double? = nil) -> LeaderboardStanding {
        // ScanmeKit has no public memberwise init, so build the standing the way the app gets it:
        // from the server's snake_case JSON.
        let rate = noteRate.map { "\($0)" } ?? "null"
        let json = #"{"rank":1,"user_id":"\#(UUID().uuidString)","display_name":"Rep","total_leads":\#(total),"#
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
}
